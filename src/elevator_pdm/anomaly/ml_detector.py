"""Detector mở rộng tầng ML (Isolation Forest đa biến) & công cụ khảo sát A/B với Tầng 2 thống kê.

Thư viện `numpy` và `scikit-learn` được import lười (lazy import) để giữ tầng `collector/`
và cài đặt tối thiểu không bị lỗi khi chưa cài nhóm tùy chọn `--extra ml`.
"""

from __future__ import annotations

import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import DailyStats, EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.statistical import SKIP_STAT_FLAGS, StatisticalDetector, modified_z_score
from elevator_pdm.features.schema import AnomalyEvent
from elevator_pdm.store.sqlite_store import SqliteStore

FEATURE_NAMES = (
    "duration_z",
    "current_max_z",
    "current_mean_z",
    "speed_z",
    "current_speed_ratio",
    "leveling_ratio",
    "temp_z",
    "vib_a_z",
)


def _import_ml_deps():
    try:
        import numpy as np
        from sklearn.ensemble import IsolationForest
    except ImportError as exc:
        raise RuntimeError(
            "Chưa cài nhóm thư viện ML (`numpy`, `scikit-learn`). "
            "Chạy `uv sync --extra pdm --extra ml` trước khi bật detector ML."
        ) from exc
    return np, IsolationForest


def _build_feature_vector(
    trip: dict[str, Any],
    ctx: EvaluationContext,
) -> Optional[list[float]]:
    """Chuẩn hóa vector đặc trưng đa biến theo baseline tuyến tầng & mốc cảm biến."""
    car = int(trip["car"])
    direction = trip.get("direction")
    if direction not in ("up", "down"):
        return None
    ff = trip.get("floor_from")
    ft = trip.get("floor_to")
    span = trip.get("floors_traveled")

    def ctrl_z(metric: str, eps: float, val_override: Optional[float] = None) -> float:
        raw = val_override if val_override is not None else trip.get(metric)
        if raw is None:
            return 0.0
        bs = ctx.lookup_controller_baseline(car, direction, ff, ft, span, metric)
        if bs is None:
            return 0.0
        return modified_z_score(float(raw), bs.median, bs.mad, eps)

    dur = trip.get("duration_s")
    stop_unc = float(trip.get("stop_uncertainty_s") or 0.0)
    start_unc = float(trip.get("start_uncertainty_s") or 0.0)
    dur_eff = (float(dur) - stop_unc) if (dur is not None and start_unc <= 10.0) else None

    dur_z = ctrl_z("duration_s", 1.5, val_override=dur_eff)
    cmax_z = ctrl_z("current_max_abs", 15.0)
    cmean_z = ctrl_z("current_mean_abs", 12.0)
    spd_z = ctrl_z("speed_max", 60.0)
    cs_ratio = float(trip.get("current_speed_ratio") or 0.0)
    lvl_ratio = float(trip.get("leveling_ratio") or 0.0)

    temp_z = 0.0
    vib_a_z = 0.0
    epoch_id = trip.get("sensor_epoch_id")
    if epoch_id:
        ep_regime = f"epoch:{epoch_id}"
        if trip.get("temp_mean") is not None:
            bs_t = ctx.get_baseline("thermal", car, ep_regime, "temp_mean", str(epoch_id))
            if bs_t is not None:
                temp_z = modified_z_score(float(trip["temp_mean"]), bs_t.median, bs_t.mad, 1.5)
        if trip.get("vib_a_max") is not None and int(trip.get("n_vib_run") or 0) >= 2:
            bs_v = ctx.lookup_vibration_baseline(
                car, str(epoch_id), direction, ff, ft, span, "vib_a_max"
            )
            if bs_v is not None:
                vib_a_z = modified_z_score(float(trip["vib_a_max"]), bs_v.median, bs_v.mad, 0.3)

    return [dur_z, cmax_z, cmean_z, spd_z, cs_ratio, lvl_ratio, temp_z, vib_a_z]


class IsolationForestDetector:
    """Phát hiện bất thường đa biến theo từng `(car, direction)` bằng Isolation Forest."""

    name = "isolation_forest"
    channel = "multivariate"

    def __init__(
        self,
        contamination: float = 0.01,
        n_estimators: int = 150,
        min_train_samples: int = 100,
        random_state: int = 42,
    ):
        self.contamination = contamination
        self.n_estimators = n_estimators
        self.min_train_samples = min_train_samples
        self.random_state = random_state
        self._models: dict[tuple[int, str], Any] = {}
        self._train_counts: dict[tuple[int, str], int] = {}

    def fit(self, trips: Sequence[dict[str, Any]], ctx: EvaluationContext) -> int:
        """Huấn luyện 1 mô hình Isolation Forest cho mỗi `(car, direction)` đủ mẫu sạch."""
        np, IsolationForest = _import_ml_deps()
        buckets: dict[tuple[int, str], list[list[float]]] = defaultdict(list)

        for t in trips:
            if not t.get("is_baseline_eligible"):
                continue
            if int(t.get("n_ctrl_run") or 0) < 2:
                continue
            vec = _build_feature_vector(t, ctx)
            if vec is None:
                continue
            buckets[(int(t["car"]), str(t["direction"]))].append(vec)

        self._models.clear()
        self._train_counts.clear()
        for key, rows in buckets.items():
            if len(rows) < self.min_train_samples:
                continue
            x = np.asarray(rows, dtype=np.float64)
            model = IsolationForest(
                n_estimators=self.n_estimators,
                contamination=self.contamination,
                random_state=self.random_state,
                n_jobs=1,
            )
            model.fit(x)
            self._models[key] = model
            self._train_counts[key] = len(rows)
        return len(self._models)

    def _event_from_decision(
        self,
        trip: dict[str, Any],
        key: tuple[int, str],
        vec: list[float],
        decision: float,
    ) -> AnomalyEvent:
        severity = "CRITICAL" if decision <= -0.10 else "WARNING"
        score = round(abs(decision) * 100.0, 2)
        z_pairs = [
            (FEATURE_NAMES[i], round(vec[i], 2))
            for i in (0, 1, 2, 3, 6, 7)
            if abs(vec[i]) >= 1.5
        ]
        z_pairs.sort(key=lambda item: abs(item[1]), reverse=True)
        top_desc = ", ".join(f"{k}={v:+.2f}" for k, v in z_pairs[:3]) or "tổ hợp đa biến"

        return AnomalyEvent(
            session_key=str(trip["session_key"]),
            car=int(trip["car"]),
            detected_at=str(trip.get("start_local") or datetime.now(timezone.utc).isoformat()),
            detector_name=self.name,
            channel=self.channel,
            severity=severity,
            score=score,
            metric_name="multivariate_iforest",
            observed_value=round(decision, 4),
            expected_value=0.0,
            message=(
                f"Car {trip['car']} bất thường đa biến Isolation Forest "
                f"(decision={decision:.3f}; nổi bật: {top_desc})."
            ),
            context={
                "decision_function": round(decision, 4),
                "train_samples": self._train_counts.get(key, 0),
                "features": {name: round(val, 3) for name, val in zip(FEATURE_NAMES, vec)},
            },
        )

    def evaluate_trips(
        self,
        trips: Sequence[dict[str, Any]],
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        """Chấm theo lô vector hóa cho toàn bộ danh sách chuyến (nhanh gấp ~300x trên ARM)."""
        if not self._models or not trips:
            return []
        np, _ = _import_ml_deps()
        grouped: dict[tuple[int, str], list[tuple[dict[str, Any], list[float]]]] = defaultdict(list)

        for trip in trips:
            flags = int(trip.get("traffic_flags") or 0)
            if trip.get("incomplete") or (flags & SKIP_STAT_FLAGS):
                continue
            if int(trip.get("n_ctrl_run") or 0) < 2:
                continue
            direction = trip.get("direction")
            if direction not in ("up", "down"):
                continue
            key = (int(trip["car"]), str(direction))
            if key not in self._models:
                continue
            vec = _build_feature_vector(trip, ctx)
            if vec is not None:
                grouped[key].append((trip, vec))

        events: list[AnomalyEvent] = []
        for key, items in grouped.items():
            model = self._models[key]
            x = np.asarray([vec for _, vec in items], dtype=np.float64)
            decisions = model.decision_function(x)
            for (trip, vec), dec in zip(items, decisions):
                fdec = float(dec)
                if fdec < 0.0:
                    events.append(self._event_from_decision(trip, key, vec, fdec))
        return events

    def evaluate_trip(
        self,
        trip: dict[str, Any],
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        return self.evaluate_trips([trip], ctx)

    def evaluate_daily(
        self,
        day_stats: DailyStats,
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        return []


def benchmark_stats_vs_ml(
    store: SqliteStore,
    config: Optional[dict[str, Any]] = None,
    contamination: float = 0.01,
) -> dict[str, Any]:
    """Khảo sát A/B chỉ-đọc giữa `StatisticalDetector` (Tầng 2) và `IsolationForestDetector`."""
    cfg = config or {}
    base_cfg = cfg.get("baseline") or {}
    min_route = int(base_cfg.get("min_route_samples", 20))
    trips = store.list_all_trips()

    t0 = time.monotonic()
    baselines = fit_baselines(trips, min_route_samples=min_route)
    ctx = EvaluationContext(baselines=baselines, config=cfg, min_route_samples=min_route)
    stat_det = StatisticalDetector()
    stat_keys: set[str] = set()
    stat_events = 0
    for trip in trips:
        evs = stat_det.evaluate_trip(trip, ctx)
        if evs:
            stat_keys.add(str(trip["session_key"]))
            stat_events += len(evs)
    stat_elapsed = round(time.monotonic() - t0, 3)

    t1 = time.monotonic()
    ml_det = IsolationForestDetector(contamination=contamination)
    models_trained = ml_det.fit(trips, ctx)
    ml_fit_elapsed = round(time.monotonic() - t1, 3)

    t2 = time.monotonic()
    ml_events = ml_det.evaluate_trips(trips, ctx)
    ml_keys: set[str] = {str(e.session_key) for e in ml_events if e.session_key}
    ml_by_key: dict[str, AnomalyEvent] = {
        str(e.session_key): e for e in ml_events if e.session_key
    }
    ml_eval_elapsed = round(time.monotonic() - t2, 3)

    clean_total = sum(1 for t in trips if t.get("is_baseline_eligible"))
    overlap = stat_keys & ml_keys
    ml_only = sorted(
        (ml_by_key[k] for k in (ml_keys - stat_keys)),
        key=lambda e: e.score,
        reverse=True,
    )

    return {
        "trips_total": len(trips),
        "clean_trips": clean_total,
        "contamination": contamination,
        "statistical": {
            "flagged_trips": len(stat_keys),
            "flagged_events": stat_events,
            "rate_pct": round(100.0 * len(stat_keys) / max(clean_total, 1), 2),
            "elapsed_s": stat_elapsed,
        },
        "isolation_forest": {
            "models_trained": models_trained,
            "flagged_trips": len(ml_keys),
            "rate_pct": round(100.0 * len(ml_keys) / max(clean_total, 1), 2),
            "fit_elapsed_s": ml_fit_elapsed,
            "eval_elapsed_s": ml_eval_elapsed,
        },
        "comparison": {
            "both_flagged": len(overlap),
            "statistical_only": len(stat_keys - ml_keys),
            "ml_only": len(ml_keys - stat_keys),
            "jaccard": round(len(overlap) / max(len(stat_keys | ml_keys), 1), 3),
        },
        "top_ml_only_samples": [
            {
                "session_key": e.session_key,
                "car": e.car,
                "severity": e.severity,
                "score": e.score,
                "message": e.message,
                "features": e.context.get("features"),
            }
            for e in ml_only[:10]
        ],
    }
