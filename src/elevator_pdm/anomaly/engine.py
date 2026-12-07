"""Điều phối baseline đóng băng, xác nhận ứng viên và các detector PdM."""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import BaseDetector, DailyStats, EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.drift import compute_daily_health_and_drift
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector, modified_z_score
from elevator_pdm.features.schema import AnomalyEvent, SensorMountEpoch
from elevator_pdm.store.sqlite_store import SqliteStore


@dataclass
class AnalysisResult:
    """Kết quả một lượt chạy `AnomalyEngine.run()`."""

    mode: str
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
    """Điều phối pipeline 3 tầng với baseline frozen và candidate confirmation."""

    def __init__(self, detectors: Optional[Sequence[BaseDetector]] = None):
        self.detectors: list[BaseDetector] = list(detectors) if detectors is not None else [
            RuleBasedDetector(), StatisticalDetector()
        ]

    @staticmethod
    def _make_context(baselines: dict[str, Any], config: dict[str, Any]) -> EvaluationContext:
        base = config.get("baseline") or {}
        return EvaluationContext(
            baselines=baselines,
            config=config,
            min_route_samples=int(base.get("min_route_samples", 20)),
            min_span_samples=int(base.get("min_span_samples", 5)),
            min_sensor_samples=int(base.get("min_sensor_samples", 10)),
            min_vibration_route_samples=int(base.get("min_vibration_route_samples", base.get("min_sensor_samples", 10))),
            min_vibration_span_samples=int(base.get("min_vibration_span_samples", base.get("min_sensor_samples", 10))),
        )

    @staticmethod
    def _bootstrap_outlier_keys(
        trips: list[dict[str, Any]], ctx: EvaluationContext, config: dict[str, Any]
    ) -> set[str]:
        """Loại outlier controller rõ rệt khỏi lượt fit cuối khi tuyến đã đủ mẫu."""
        limit = float((config.get("baseline") or {}).get("bootstrap_exclusion_z", 3.5))
        out: set[str] = set()
        for trip in trips:
            if not trip.get("is_baseline_eligible"):
                continue
            for metric, default_eps in (("current_max_abs", 8.0), ("current_mean_abs", 6.0), ("speed_max", 40.0)):
                value = trip.get(metric)
                if value is None:
                    continue
                baseline = ctx.lookup_controller_baseline(
                    int(trip["car"]), trip.get("direction"), trip.get("floor_from"),
                    trip.get("floor_to"), trip.get("floors_traveled"), metric,
                )
                if baseline is None or not baseline.regime_key.startswith("route:"):
                    continue
                metric_cfg = ctx.metric_thresholds(metric)
                z = modified_z_score(float(value), baseline.median, baseline.mad, float(metric_cfg.get("eps", default_eps)))
                if abs(z) >= limit:
                    out.add(str(trip["session_key"]))
                    break
        return out

    @staticmethod
    def _fit_frozen_baseline(
        store: SqliteStore,
        trips: list[dict[str, Any]],
        config: dict[str, Any],
        extra_exclusions: set[str] | None = None,
    ) -> dict[str, Any]:
        """Fit hai lượt để outlier đã thấy không làm nhiễm baseline demo."""
        base = config.get("baseline") or {}
        kwargs = {
            "min_route_samples": int(base.get("min_route_samples", 20)),
            "min_span_samples": int(base.get("min_span_samples", 5)),
            "min_sensor_samples": int(base.get("min_sensor_samples", 10)),
            "min_vibration_route_samples": int(base.get("min_vibration_route_samples", base.get("min_sensor_samples", 10))),
            "min_vibration_span_samples": int(base.get("min_vibration_span_samples", base.get("min_sensor_samples", 10))),
        }
        known_exclusions = (
            store.list_anomaly_session_keys()
            | store.list_candidate_session_keys()
            | set(extra_exclusions or ())
        )
        provisional = fit_baselines(trips, excluded_session_keys=known_exclusions, **kwargs)
        provisional_ctx = AnomalyEngine._make_context(provisional, config)
        statistical = StatisticalDetector()
        detected = {
            str(event.session_key)
            for trip in trips
            for event in statistical.evaluate_trip(trip, provisional_ctx)
            if event.session_key and event.severity in ("WARNING", "CRITICAL")
        }
        robust_outliers = AnomalyEngine._bootstrap_outlier_keys(trips, provisional_ctx, config)
        excluded = known_exclusions | detected | robust_outliers
        final = fit_baselines(trips, excluded_session_keys=excluded, **kwargs)
        return final

    @staticmethod
    def _baseline_group(stat: Any) -> tuple[str, int, str, str | None]:
        return (stat.channel, int(stat.car), stat.regime_key, stat.sensor_epoch_id)

    @classmethod
    def _merge_frozen_groups(cls, existing: dict[str, Any], learned: dict[str, Any]) -> dict[str, Any]:
        """Giữ nguyên group đã đủ mẫu; bổ sung group mới đủ mẫu ở lượt hiện tại."""
        frozen_groups = {
            cls._baseline_group(stat)
            for stat in existing.values()
            if not (stat.channel == "controller" and stat.regime_key.startswith("span:"))
        }
        merged = dict(existing)
        for key, stat in learned.items():
            if cls._baseline_group(stat) not in frozen_groups:
                merged[key] = stat
        return merged

    @staticmethod
    def _needs_confirmation(event: AnomalyEvent, config: dict[str, Any]) -> bool:
        """CRITICAL chỉ phát ngay khi dựa trên baseline tuyến chính xác đủ mẫu."""
        thresholds = config.get("thresholds") or {}
        candidate = thresholds.get("candidate") or {}
        minimum = int(candidate.get("critical_direct_min_samples", 20))
        context = event.context or {}
        regime = str(context.get("regime_key") or "")
        exact_route = regime.startswith("route:") or regime.startswith("vib_route:")
        if event.severity == "CRITICAL" and exact_route and int(context.get("baseline_n") or 0) >= minimum:
            return False
        return event.detector_name == "statistical_mad" or event.metric_name == "vibration_data_missing"

    def _confirm_candidates(
        self, store: SqliteStore, events: list[AnomalyEvent], config: dict[str, Any]
    ) -> list[AnomalyEvent]:
        thresholds = config.get("thresholds") or {}
        candidate = thresholds.get("candidate") or {}
        required = max(1, int(candidate.get("confirm_distinct_trips", 3)))
        window_hours = float(candidate.get("window_hours", 24.0))
        min_gap_minutes = float(candidate.get("min_gap_minutes", 60.0))
        confirmed: list[AnomalyEvent] = []
        for event in events:
            if not self._needs_confirmation(event, config):
                confirmed.append(event)
                continue
            if store.record_candidate(event, required, window_hours, min_gap_minutes):
                event.context = dict(event.context)
                event.context["confirmation_required"] = required
                event.context["confirmation_status"] = "CONFIRMED"
                event.message = f"{event.message} Đã xác nhận sau {required} chuyến độc lập."
                confirmed.append(event)
        return confirmed

    def run(self, store: SqliteStore, config: Optional[dict[str, Any]] = None, rebuild: bool = False) -> AnalysisResult:
        """Chấm bất thường; baseline chỉ cập nhật khi DB mới hoặc `rebuild=True`.

        Lượt tăng dần luôn dùng baseline đã đóng băng. `rebuild=True` chủ động tạo
        baseline demo mới bằng two-pass fit và chấm lại tất cả candidate/anomaly.
        """
        started = time.monotonic()
        cfg = config or {}
        config_epochs = [
            SensorMountEpoch(
                epoch_id=str(item["epoch_id"]), car=int(item["car"]),
                sensor_sn=str(item["sensor_sn"]), valid_from_local=str(item["valid_from_local"]),
                location=str(item.get("location", "")), axis_orientation=str(item.get("axis_orientation", "")),
                notes=str(item.get("notes", "")),
            )
            for item in (cfg.get("sensor_mount_epochs") or [])
        ]
        store.sync_mount_epochs(config_epochs)
        store.reconcile_sensor_epochs(cfg.get("sensor_mount_epochs") or [])
        trips = store.list_all_trips()
        meta = store.get_meta()
        last_analyze = meta.get("last_analyze_utc")
        full_rebuild = rebuild or not last_analyze
        if full_rebuild:
            targets = trips
            mode = "rebuild"
        else:
            targets = [trip for trip in trips if str(trip.get("ingested_at") or "") > str(last_analyze)]
            mode = "incremental"

        # Candidate của chuyến mới được chấm trên baseline group đã frozen trước khi
        # fit group mới, nên candidate chưa xác nhận không bị baseline hấp thụ.
        existing = store.load_baselines()
        preflight_ctx = self._make_context(existing, cfg)
        preflight_events = [
            event
            for trip in targets
            for event in StatisticalDetector().evaluate_trip(trip, preflight_ctx)
        ]
        preflight_exclusions = {
            str(event.session_key) for event in preflight_events if event.session_key
        }
        # Baseline được đóng băng theo từng group khi group đó đủ mẫu; các group
        # chưa đủ tiếp tục học và được bổ sung ở lượt sau, kể cả `--rebuild`.
        learned = self._fit_frozen_baseline(store, trips, cfg, preflight_exclusions)
        baselines = self._merge_frozen_groups(existing, learned)
        if {key: value.to_dict() for key, value in baselines.items()} != {
            key: value.to_dict() for key, value in existing.items()
        }:
            store.replace_baselines(list(baselines.values()))
        store.set_meta("baseline_frozen_at", "per_group")
        ctx = self._make_context(baselines, cfg)

        for detector in self.detectors:
            fit = getattr(detector, "fit", None)
            if callable(fit):
                fit(trips, ctx)

        if full_rebuild:
            store.clear_anomalies(only_daily=False)
            store.clear_candidates()

        raw_events: list[AnomalyEvent] = []
        for detector in self.detectors:
            batch = getattr(detector, "evaluate_trips", None)
            if callable(batch):
                raw_events.extend(batch(targets, ctx))
            else:
                for trip in targets:
                    raw_events.extend(detector.evaluate_trip(trip, ctx))
        trip_events = self._confirm_candidates(store, raw_events, cfg)

        if full_rebuild:
            store.insert_anomalies(trip_events)
            all_trip_events = trip_events
        else:
            if targets:
                store.delete_anomalies_for_sessions({str(trip["session_key"]) for trip in targets})
                store.insert_anomalies(trip_events)
            all_trip_events = store.load_trip_anomaly_events()

        daily_health, daily_events = compute_daily_health_and_drift(trips, all_trip_events, ctx)
        by_car_day: dict[tuple[int, str], list[dict[str, Any]]] = {}
        for trip in trips:
            day = str(trip.get("day_local") or "")
            if day:
                by_car_day.setdefault((int(trip["car"]), day), []).append(trip)
        by_anomaly_day: dict[tuple[int, str], list[AnomalyEvent]] = {}
        for event in all_trip_events:
            day = str(event.detected_at or "")[:10]
            if day:
                by_anomaly_day.setdefault((int(event.car), day), []).append(event)
        for (car, day), day_trips in sorted(by_car_day.items()):
            stats = DailyStats(day_local=day, car=car, trips=day_trips, trip_anomalies=by_anomaly_day.get((car, day), []))
            for detector in self.detectors:
                daily_events.extend(detector.evaluate_daily(stats, ctx))

        store.clear_anomalies(only_daily=True)
        store.insert_anomalies(daily_events)
        store.replace_daily_health(daily_health)
        store.set_meta("last_analyze_utc", datetime.now(timezone.utc).isoformat(timespec="microseconds"))

        all_events = all_trip_events + daily_events
        return AnalysisResult(
            mode=mode, trips_total=len(trips), trips_evaluated=len(targets), baselines_count=len(baselines),
            trip_anomalies=len(all_trip_events), daily_anomalies=len(daily_events), days_computed=len(daily_health),
            info_count=sum(event.severity == "INFO" for event in all_events),
            warn_count=sum(event.severity == "WARNING" for event in all_events),
            crit_count=sum(event.severity == "CRITICAL" for event in all_events),
            elapsed_s=round(time.monotonic() - started, 3),
        )
