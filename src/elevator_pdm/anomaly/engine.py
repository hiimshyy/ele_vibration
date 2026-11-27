"""Bộ điều phối AnomalyEngine: học baseline, chấm điểm chuyến, tính xu hướng ngày & lưu SQLite."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import BaseDetector, DailyStats, EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.drift import compute_daily_health_and_drift
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import AnomalyEvent
from elevator_pdm.store.sqlite_store import SqliteStore


@dataclass
class AnalysisResult:
    """Kết quả một lượt chạy `AnomalyEngine.run()`."""

    mode: str  # "rebuild" | "incremental"
    trips_total: int
    trips_evaluated: int
    baselines_count: int
    trip_anomalies: int
    daily_anomalies: int
    days_computed: int
    info_count: int
    warn_count: int
    crit_count: int
    elapsed_s: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class AnomalyEngine:
    """Điều phối pipeline phát hiện bất thường 3 tầng với interface detector mở."""

    def __init__(self, detectors: Optional[Sequence[BaseDetector]] = None):
        if detectors is None:
            self.detectors: list[BaseDetector] = [
                RuleBasedDetector(),
                StatisticalDetector(),
            ]
        else:
            self.detectors = list(detectors)

    def run(
        self,
        store: SqliteStore,
        config: Optional[dict[str, Any]] = None,
        rebuild: bool = False,
    ) -> AnalysisResult:
        """Chạy học baseline, phát hiện bất thường và tổng hợp `daily_health`.

        - `rebuild=True`: tính lại toàn bộ `baselines`, xóa và chấm lại toàn bộ `anomalies`
          và `daily_health` (phù hợp cho backtest hoặc sau khi đổi ngưỡng/mốc cảm biến).
        - `rebuild=False`: chế độ tăng dần — chỉ chấm các phiên mới nạp sau lần phân tích
          gần nhất, rồi cập nhật lại `daily_health` và cảnh báo xu hướng ngày.
        """
        started = time.monotonic()
        cfg = config or {}
        base_cfg = cfg.get("baseline") or {}
        min_route_samples = int(base_cfg.get("min_route_samples", 20))
        min_span_samples = int(base_cfg.get("min_span_samples", 5))
        min_sensor_samples = int(base_cfg.get("min_sensor_samples", 10))

        all_trips = store.list_all_trips()
        meta = store.get_meta()
        last_analyze_utc = meta.get("last_analyze_utc")

        # 1. Luôn đồng bộ baseline (nhanh ~50 ms cho ~10k phiên, đảm bảo phản ánh mốc cảm biến mới)
        baselines = fit_baselines(
            all_trips,
            min_route_samples=min_route_samples,
            min_span_samples=min_span_samples,
            min_sensor_samples=min_sensor_samples,
        )
        store.replace_baselines(list(baselines.values()))

        ctx = EvaluationContext(
            baselines=baselines,
            config=cfg,
            min_route_samples=min_route_samples,
            min_span_samples=min_span_samples,
        )

        # Huấn luyện các detector có trạng thái (vd. IsolationForestDetector) nếu có phương thức fit()
        for detector in self.detectors:
            fit_fn = getattr(detector, "fit", None)
            if callable(fit_fn):
                fit_fn(all_trips, ctx)

        # 2. Xác định tập phiên cần chấm điểm
        full_rebuild = rebuild or not last_analyze_utc
        if full_rebuild:
            target_trips = all_trips
            mode = "rebuild"
        else:
            target_trips = [
                t for t in all_trips if str(t.get("ingested_at") or "") > last_analyze_utc
            ]
            mode = "incremental"

        new_trip_anomalies: list[AnomalyEvent] = []
        for detector in self.detectors:
            batch_fn = getattr(detector, "evaluate_trips", None)
            if callable(batch_fn):
                new_trip_anomalies.extend(batch_fn(target_trips, ctx))
            else:
                for trip in target_trips:
                    new_trip_anomalies.extend(detector.evaluate_trip(trip, ctx))

        if full_rebuild:
            store.clear_anomalies(only_daily=False)
            store.insert_anomalies(new_trip_anomalies)
            all_trip_anomalies = new_trip_anomalies
        else:
            if new_trip_anomalies:
                # Xóa cảnh báo cũ (nếu có) của các session_key vừa chấm lại để giữ idempotent
                store.delete_anomalies_for_sessions(
                    {str(t["session_key"]) for t in target_trips}
                )
                store.insert_anomalies(new_trip_anomalies)
            all_trip_anomalies = store.load_trip_anomaly_events()

        # 3. Tầng 3: Tính DailyHealth + cảnh báo xu hướng ngày (EWMA + so sánh chéo)
        #    và chạy evaluate_daily() của các custom detector nếu có
        daily_health, daily_anomalies = compute_daily_health_and_drift(
            trips=all_trips,
            trip_anomalies=all_trip_anomalies,
            ctx=ctx,
        )

        # Cho phép các detector mở rộng (vd. ML detector) chạy evaluate_daily
        trips_by_car_day: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for t in all_trips:
            day = str(t.get("day_local") or "")
            if day:
                trips_by_car_day.setdefault((int(t["car"]), day), []).append(t)
        anom_by_car_day: dict[tuple[int, str], list[AnomalyEvent]] = {}
        for a in all_trip_anomalies:
            day = str(a.detected_at or "")[:10]
            if day:
                anom_by_car_day.setdefault((int(a.car), day), []).append(a)
        for (car, day), d_trips in sorted(trips_by_car_day.items()):
            ds = DailyStats(
                day_local=day,
                car=car,
                trips=d_trips,
                trip_anomalies=anom_by_car_day.get((car, day), []),
            )
            for detector in self.detectors:
                daily_anomalies.extend(detector.evaluate_daily(ds, ctx))

        store.clear_anomalies(only_daily=True)
        store.insert_anomalies(daily_anomalies)
        store.replace_daily_health(daily_health)

        now_utc = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        store.set_meta("last_analyze_utc", now_utc)

        all_events = list(all_trip_anomalies) + list(daily_anomalies)
        info_c = sum(1 for e in all_events if e.severity == "INFO")
        warn_c = sum(1 for e in all_events if e.severity == "WARNING")
        crit_c = sum(1 for e in all_events if e.severity == "CRITICAL")

        return AnalysisResult(
            mode=mode,
            trips_total=len(all_trips),
            trips_evaluated=len(target_trips),
            baselines_count=len(baselines),
            trip_anomalies=len(all_trip_anomalies),
            daily_anomalies=len(daily_anomalies),
            days_computed=len(daily_health),
            info_count=info_c,
            warn_count=warn_c,
            crit_count=crit_c,
            elapsed_s=round(time.monotonic() - started, 3),
        )
