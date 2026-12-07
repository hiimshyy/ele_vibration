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
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import AnomalyEvent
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
    def _fit_frozen_baseline(
        store: SqliteStore, trips: list[dict[str, Any]], config: dict[str, Any]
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
        known_exclusions = store.list_anomaly_session_keys()
        provisional = fit_baselines(trips, excluded_session_keys=known_exclusions, **kwargs)
        provisional_ctx = AnomalyEngine._make_context(provisional, config)
        statistical = StatisticalDetector()
        detected = {
            str(event.session_key)
            for trip in trips
            for event in statistical.evaluate_trip(trip, provisional_ctx)
            if event.session_key and event.severity in ("WARNING", "CRITICAL")
        }
        final = fit_baselines(trips, excluded_session_keys=known_exclusions | detected, **kwargs)
        store.replace_baselines(list(final.values()))
        return final

    @staticmethod
    def _needs_confirmation(event: AnomalyEvent) -> bool:
        """Chỉ xác nhận lặp cho candidate không nguy cấp; CRITICAL phát ngay."""
        if event.severity == "CRITICAL":
            return False
        return event.detector_name == "statistical_mad" or event.metric_name == "vibration_data_missing"

    def _confirm_candidates(
        self, store: SqliteStore, events: list[AnomalyEvent], config: dict[str, Any]
    ) -> list[AnomalyEvent]:
        thresholds = config.get("thresholds") or {}
        candidate = thresholds.get("candidate") or {}
        required = max(1, int(candidate.get("confirm_distinct_trips", 3)))
        window_hours = float(candidate.get("window_hours", 24.0))
        confirmed: list[AnomalyEvent] = []
        for event in events:
            if not self._needs_confirmation(event):
                confirmed.append(event)
                continue
            if store.record_candidate(event, required, window_hours):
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
        trips = store.list_all_trips()
        meta = store.get_meta()
        last_analyze = meta.get("last_analyze_utc")
        full_rebuild = rebuild or not last_analyze

        base_cfg = cfg.get("baseline") or {}
        freeze_enabled = bool(base_cfg.get("frozen_after_fit", False))
        freeze_min_controller = max(1, int(base_cfg.get("freeze_min_controller_baselines", 5)))
        frozen = meta.get("baseline_frozen_at", "") not in ("", "0", "false", "False")
        # Khi đã frozen, cả `--rebuild` chỉ rescore cùng baseline để tái lập.
        # Trước đó baseline được học lại mỗi lượt cho đến khi đủ controller group.
        needs_fit = (not freeze_enabled) or (not frozen) or store.count_baselines() == 0
        if needs_fit:
            baselines = self._fit_frozen_baseline(store, trips, cfg)
            controller_count = store.count_controller_baselines()
            if freeze_enabled and controller_count >= freeze_min_controller:
                store.set_meta("baseline_frozen_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
                store.set_meta("baseline_excluded_sessions", str(len(store.list_anomaly_session_keys())))
            else:
                store.set_meta("baseline_frozen_at", "0")
        else:
            baselines = store.load_baselines()
        ctx = self._make_context(baselines, cfg)

        for detector in self.detectors:
            fit = getattr(detector, "fit", None)
            if callable(fit):
                fit(trips, ctx)

        if full_rebuild:
            targets = trips
            mode = "rebuild"
            store.clear_anomalies(only_daily=False)
            store.clear_candidates()
        else:
            targets = [trip for trip in trips if str(trip.get("ingested_at") or "") > str(last_analyze)]
            mode = "incremental"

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
