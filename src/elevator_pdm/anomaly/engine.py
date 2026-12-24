"""Điều phối baseline đóng băng, xác nhận ứng viên và các detector PdM."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timezone
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import BaseDetector, DailyStats, EvaluationContext
from elevator_pdm.anomaly.baseline import compute_robust_stats, fit_baselines
from elevator_pdm.anomaly.drift import _median, compute_daily_health_and_drift
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector, modified_z_score
from elevator_pdm.features.schema import AnomalyEvent, DailyHealth, SensorMountEpoch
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
    def _baseline_group(stat: Any) -> tuple[str, int, str, str | None, str]:
        return (stat.channel, int(stat.car), stat.regime_key, stat.sensor_epoch_id, stat.metric_name)

    @staticmethod
    def _is_weekday(day_local: str) -> bool:
        try:
            return date.fromisoformat(day_local).weekday() < 5
        except ValueError:
            return False

    @classmethod
    def _clean_weekday_cutoffs(
        cls,
        day_counts: Sequence[tuple[int, str, int]],
        config: dict[str, Any],
    ) -> dict[int, Optional[str]]:
        """Xác định ngày thường (T2–T6) sạch thứ `k` để đóng băng baseline từng xe (v0.3a #15)."""
        base = config.get("baseline") or {}
        min_days = int(base.get("freeze_min_clean_weekdays", 3))
        min_trips = int(base.get("freeze_min_weekday_clean_trips", 1))
        by_car: dict[int, list[str]] = {}
        for car, day, cnt in day_counts:
            by_car.setdefault(int(car), [])
            if cls._is_weekday(day) and int(cnt) >= min_trips:
                by_car[int(car)].append(day)
        cutoffs: dict[int, Optional[str]] = {}
        for car, weekdays in by_car.items():
            if min_days <= 0:
                cutoffs[car] = weekdays[0] if weekdays else ""
            elif len(weekdays) >= min_days:
                cutoffs[car] = weekdays[min_days - 1]
            else:
                cutoffs[car] = None
        return cutoffs

    @classmethod
    def _merge_frozen_groups(
        cls,
        existing: dict[str, Any],
        learned: dict[str, Any],
        frozen_cars: Optional[set[int]] = None,
    ) -> dict[str, Any]:
        """Giữ nguyên group đã đóng băng khi xe đủ ≥3 ngày thường; xe đang học được cập nhật."""
        frozen_groups = {
            cls._baseline_group(stat)
            for stat in existing.values()
            if (frozen_cars is None or int(stat.car) in frozen_cars)
            and not (stat.channel == "controller" and stat.regime_key.startswith("span:"))
        }
        merged: dict[str, Any] = {}
        for key, stat in existing.items():
            if cls._baseline_group(stat) in frozen_groups:
                merged[key] = stat
        for key, stat in learned.items():
            if cls._baseline_group(stat) not in frozen_groups:
                merged[key] = stat
        return merged

    @classmethod
    def _fit_with_weekday_freeze(
        cls,
        store: SqliteStore,
        trips: list[dict[str, Any]],
        cutoffs: dict[int, Optional[str]],
        config: dict[str, Any],
        extra_exclusions: set[str] | None = None,
    ) -> dict[str, Any]:
        """Học baseline bảo toàn AC-REP-01: chốt tại ngày thường sạch thứ 3 hoặc ngày đủ mẫu đầu tiên."""
        by_car: dict[int, list[dict[str, Any]]] = {}
        for trip in trips:
            by_car.setdefault(int(trip["car"]), []).append(trip)

        out: dict[str, Any] = {}
        for car, car_trips in sorted(by_car.items()):
            cutoff = cutoffs.get(car)
            if not cutoff:
                out.update(
                    cls._fit_frozen_baseline(store, car_trips, config, extra_exclusions)
                )
                continue

            initial_trips = [
                t for t in car_trips if str(t.get("day_local") or "") <= cutoff
            ]
            car_bs = cls._fit_frozen_baseline(
                store, initial_trips, config, extra_exclusions
            )
            frozen_groups = {
                cls._baseline_group(s)
                for s in car_bs.values()
                if not (s.channel == "controller" and s.regime_key.startswith("span:"))
            }

            later_trips = [
                t for t in car_trips if str(t.get("day_local") or "") > cutoff
            ]
            if later_trips:
                base = config.get("baseline") or {}
                min_route = int(base.get("min_route_samples", 20))
                min_span = int(base.get("min_span_samples", 5))
                min_sensor = int(base.get("min_sensor_samples", 10))
                min_vib_route = int(base.get("min_vibration_route_samples", min_sensor))
                min_vib_span = int(base.get("min_vibration_span_samples", min_sensor))

                # Theo dõi ngày mỗi group 4-tuple chưa đủ mẫu đạt ngưỡng `req`;
                # chỉ chốt cứng theo từng 5-tuple (gồm `metric_name`) khi group thực sự có mặt trong `sub_bs`.
                counts: dict[tuple[str, int, str, Optional[str]], int] = {}
                day_candidates: dict[str, set[tuple[str, int, str, Optional[str]]]] = {}
                frozen_regimes = {gk[:4] for gk in frozen_groups}
                for t in car_trips:
                    if not t.get("is_baseline_eligible"):
                        continue
                    day = str(t.get("day_local") or "")
                    direction = t.get("direction")
                    ff, ft, span = t.get("floor_from"), t.get("floor_to"), t.get("floors_traveled")
                    groups_in_trip: list[tuple[tuple[str, int, str, Optional[str]], int]] = []
                    if direction in ("up", "down"):
                        if ff is not None and ft is not None:
                            groups_in_trip.append((("controller", car, f"route:{direction}:{ff}->{ft}", None), min_route))
                        if span is not None and int(span) >= 1:
                            groups_in_trip.append((("controller", car, f"span:{direction}:{span}", None), min_span))
                    ep = t.get("sensor_epoch_id")
                    if ep:
                        ep_s = str(ep)
                        groups_in_trip.append((("thermal", car, f"epoch:{ep_s}", ep_s), min_sensor))
                        if int(t.get("n_vib_run") or 0) >= 2 and direction in ("up", "down"):
                            if ff is not None and ft is not None:
                                groups_in_trip.append((("vibration", car, f"vib_route:{direction}:{ff}->{ft}", ep_s), min_vib_route))
                            if span is not None and int(span) >= 1:
                                groups_in_trip.append((("vibration", car, f"vib_span:{direction}:{span}", ep_s), min_vib_span))
                            groups_in_trip.append((("vibration", car, f"vib_epoch:{ep_s}", ep_s), min_sensor))
                    for gk4, req in groups_in_trip:
                        if gk4 in frozen_regimes:
                            continue
                        counts[gk4] = counts.get(gk4, 0) + 1
                        if counts[gk4] >= req and day > cutoff:
                            day_candidates.setdefault(day, set()).add(gk4)

                for mday in sorted(day_candidates):
                    if not (day_candidates[mday] - frozen_regimes):
                        continue
                    sub_trips = [
                        t for t in car_trips if str(t.get("day_local") or "") <= mday
                    ]
                    sub_bs = cls._fit_frozen_baseline(
                        store, sub_trips, config, extra_exclusions
                    )
                    for k, s in sub_bs.items():
                        gk = cls._baseline_group(s)
                        if gk not in frozen_groups and not (
                            s.channel == "controller" and s.regime_key.startswith("span:")
                        ):
                            car_bs[k] = s
                            frozen_groups.add(gk)
                            frozen_regimes.add(gk[:4])
                # Bổ sung các span groups hoặc group vừa mới vượt ngưỡng ở cuối
                final_bs = cls._fit_frozen_baseline(
                    store, car_trips, config, extra_exclusions
                )
                for k, s in final_bs.items():
                    gk = cls._baseline_group(s)
                    if (s.channel == "controller" and s.regime_key.startswith("span:")) or gk not in frozen_groups:
                        car_bs[k] = s
            out.update(car_bs)
        return out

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

    def _update_baselines_incremental(
        self,
        store: SqliteStore,
        targets: list[dict[str, Any]],
        existing: dict[str, Any],
        cutoffs: dict[int, Optional[str]],
        cfg: dict[str, Any],
        preflight_exclusions: set[str],
    ) -> dict[str, Any]:
        """Chỉ tải dữ liệu cần thiết cho xe/group chưa đóng băng khi chạy incremental (AC-PERF-01)."""
        frozen_cars = {car for car, cday in cutoffs.items() if cday is not None}
        learning_cars = {car for car, cday in cutoffs.items() if cday is None}
        for t in targets:
            car = int(t["car"])
            if car not in frozen_cars:
                learning_cars.add(car)

        existing_groups = {self._baseline_group(stat)[:4] for stat in existing.values()}
        unfrozen_routes: set[tuple[int, str, int, int]] = set()
        unfrozen_epochs: set[tuple[int, str]] = set()
        for t in targets:
            if not t.get("is_baseline_eligible"):
                continue
            car = int(t["car"])
            if car in learning_cars:
                continue
            direction = t.get("direction")
            ff, ft = t.get("floor_from"), t.get("floor_to")
            if direction in ("up", "down") and ff is not None and ft is not None:
                if ("controller", car, f"route:{direction}:{ff}->{ft}", None) not in existing_groups:
                    unfrozen_routes.add((car, str(direction), int(ff), int(ft)))
            ep = t.get("sensor_epoch_id")
            if ep:
                ep_s = str(ep)
                if ("thermal", car, f"epoch:{ep_s}", ep_s) not in existing_groups:
                    unfrozen_epochs.add((car, ep_s))
                elif (
                    int(t.get("n_vib_run") or 0) >= 2
                    and direction in ("up", "down")
                    and ff is not None
                    and ft is not None
                    and ("vibration", car, f"vib_route:{direction}:{ff}->{ft}", ep_s) not in existing_groups
                ):
                    unfrozen_epochs.add((car, ep_s))

        if not learning_cars and not unfrozen_routes and not unfrozen_epochs:
            return existing

        subset_by_key: dict[str, dict[str, Any]] = {}
        for car in sorted(learning_cars):
            for t in store.list_trips_for_car(car):
                subset_by_key[str(t["session_key"])] = t
        for car, direction, ff, ft in sorted(unfrozen_routes):
            for t in store.list_trips_for_route(car, direction, ff, ft):
                subset_by_key[str(t["session_key"])] = t
        for car, ep_s in sorted(unfrozen_epochs):
            for t in store.list_trips_for_epoch(car, ep_s):
                subset_by_key[str(t["session_key"])] = t

        subset_trips = sorted(
            subset_by_key.values(),
            key=lambda r: (int(r.get("start_ms") or 0), str(r["session_key"])),
        )
        learned = self._fit_with_weekday_freeze(
            store, subset_trips, cutoffs, cfg, preflight_exclusions
        )
        return self._merge_frozen_groups(existing, learned, frozen_cars=frozen_cars)

    @staticmethod
    def _affected_min_day_for_baselines(
        store: SqliteStore,
        existing: dict[str, Any],
        baselines: dict[str, Any],
        config: dict[str, Any],
    ) -> Optional[str]:
        """Tìm `day_local` sớm nhất bị ảnh hưởng nếu có baseline hữu hiệu vừa đổi/trưởng thành."""
        allow_span = bool((config.get("baseline") or {}).get("allow_span_statistical_alerts", False))
        old_dicts = {k: v.to_dict() for k, v in existing.items()}
        changed = [
            stat
            for k, stat in baselines.items()
            if stat.to_dict() != old_dicts.get(k)
            and (
                allow_span
                or not (
                    stat.channel in ("controller", "vibration")
                    and (stat.regime_key.startswith("span:") or stat.regime_key.startswith("vib_span:"))
                )
            )
        ]
        if not changed:
            return None
        earliest: Optional[str] = None
        seen_filters: set[tuple[Any, ...]] = set()
        for stat in changed:
            car = int(stat.car)
            reg = str(stat.regime_key)
            if reg.startswith("route:") or reg.startswith("vib_route:"):
                _, direction, pair = reg.split(":", 2)
                ff_s, ft_s = pair.split("->", 1)
                flt: tuple[Any, ...] = ("route", car, direction, int(ff_s), int(ft_s))
                if flt in seen_filters:
                    continue
                seen_filters.add(flt)
                row = store.conn.execute(
                    "SELECT MIN(day_local) FROM trip_features WHERE car = ? AND direction = ? AND floor_from = ? AND floor_to = ?",
                    (car, direction, int(ff_s), int(ft_s)),
                ).fetchone()
            elif stat.sensor_epoch_id:
                flt = ("epoch", car, str(stat.sensor_epoch_id))
                if flt in seen_filters:
                    continue
                seen_filters.add(flt)
                row = store.conn.execute(
                    "SELECT MIN(day_local) FROM trip_features WHERE car = ? AND sensor_epoch_id = ?",
                    (car, str(stat.sensor_epoch_id)),
                ).fetchone()
            else:
                flt = ("car", car)
                if flt in seen_filters:
                    continue
                seen_filters.add(flt)
                row = store.conn.execute(
                    "SELECT MIN(day_local) FROM trip_features WHERE car = ?",
                    (car,),
                ).fetchone()
            mday = str(row[0]) if row and row[0] else None
            if mday and (earliest is None or mday < earliest):
                earliest = mday
        return earliest

    def _run_incremental_daily(
        self,
        store: SqliteStore,
        targets: list[dict[str, Any]],
        ctx: EvaluationContext,
        force_full: bool = False,
        override_min_day: Optional[str] = None,
    ) -> tuple[int, int]:
        """Chỉ tính lại `daily_health` & `drift` từ ngày nhỏ nhất có chuyến mới (AC-PERF-01)."""
        daily_rows = store.load_daily_health_rows()
        if not force_full and override_min_day is None and not targets and daily_rows:
            return len(daily_rows), store.count_daily_anomalies()

        target_days = [str(t["day_local"]) for t in targets if t.get("day_local")]
        if force_full or not daily_rows or (not target_days and override_min_day is None):
            trips = store.list_all_trips()
            all_trip_events = store.load_trip_anomaly_events()
            daily_health, daily_events = compute_daily_health_and_drift(trips, all_trip_events, ctx)
            store.clear_anomalies(only_daily=True)
            store.insert_anomalies(daily_events)
            store.replace_daily_health(daily_health)
            return len(daily_health), len(daily_events)

        candidates_min = list(target_days)
        if override_min_day:
            candidates_min.append(override_min_day)
        min_day = min(candidates_min)
        prior_rows = [r for r in daily_rows if str(r["day_local"]) < min_day]
        initial_ewma: dict[int, dict[str, Optional[float]]] = {}
        hist_peer_curr: dict[str, dict[int, float]] = {}
        hist_peer_dur: dict[str, dict[int, float]] = {}
        hist_records: dict[tuple[int, str], DailyHealth] = {}
        needs_peer_backfill = False

        for r in prior_rows:
            car = int(r["car"])
            day = str(r["day_local"])
            summary = r.get("summary") or {}
            initial_ewma[car] = {
                "current": summary.get("ewma_current_z"),
                "duration": summary.get("ewma_duration_z"),
                "vibration": summary.get("ewma_vibration_z"),
            }
            mc = summary.get("peer_clean_curr_med")
            md = summary.get("peer_clean_dur_med")
            if int(r["clean_trips"]) >= 20:
                if mc is not None and float(mc) > 0:
                    hist_peer_curr.setdefault(day, {})[car] = float(mc)
                else:
                    needs_peer_backfill = True
                if md is not None:
                    hist_peer_dur.setdefault(day, {})[car] = float(md)
            hist_records[(car, day)] = DailyHealth(
                day_car_key=str(r["day_car_key"]),
                day_local=day,
                car=car,
                total_trips=int(r["total_trips"]),
                clean_trips=int(r["clean_trips"]),
                maintenance_trips=int(r["maintenance_trips"]),
                fault_trips=int(r["fault_trips"]),
                anomaly_warn_count=int(r["anomaly_warn_count"]),
                anomaly_crit_count=int(r["anomaly_crit_count"]),
                health_score=r["health_score"],
                temp_mean=r["temp_mean"],
                current_drift_z=r["current_drift_z"],
                duration_drift_z=r["duration_drift_z"],
                vib_drift_z=r["vib_drift_z"],
                summary=dict(summary),
            )

        if needs_peer_backfill:
            peer_samples = store.list_clean_peer_samples_before(min_day)
            for (car, day), (currs, durs) in peer_samples.items():
                if len(currs) >= 20:
                    mc = _median(currs)
                    if mc is not None and mc > 0:
                        hist_peer_curr.setdefault(day, {})[car] = mc
                    md = _median(durs)
                    if md is not None:
                        hist_peer_dur.setdefault(day, {})[car] = md

        recent_trips = store.list_trips_from_day(min_day)
        recent_events = store.load_trip_anomaly_events(min_day=min_day)
        daily_health, daily_events = compute_daily_health_and_drift(
            recent_trips,
            recent_events,
            ctx,
            initial_ewma_by_car=initial_ewma,
            historical_peer_curr=hist_peer_curr,
            historical_peer_dur=hist_peer_dur,
            historical_daily_records=hist_records,
        )
        to_insert = [
            ev
            for ev in daily_events
            if ev.detector_name == "peer_comparison" or str(ev.detected_at or "")[:10] >= min_day
        ]
        store.clear_daily_anomalies_from(min_day)
        store.insert_anomalies(to_insert)
        updated_hist = [
            rec for (_, day), rec in sorted(hist_records.items()) if day < min_day
        ]
        store.upsert_daily_health(updated_hist + daily_health, min_day=min_day)
        total_days = len(prior_rows) + len(daily_health)
        return total_days, store.count_daily_anomalies()

    def run(self, store: SqliteStore, config: Optional[dict[str, Any]] = None, rebuild: bool = False) -> AnalysisResult:
        """Chấm bất thường; baseline đóng băng sau ≥3 ngày thường (T2–T6) sạch và tái lập AC-REP-01."""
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
        store.reconcile_mount_epochs(config_epochs)
        meta = store.get_meta()
        last_analyze = meta.get("last_analyze_utc")
        full_rebuild = rebuild or not last_analyze

        has_custom_fit = any(callable(getattr(d, "fit", None)) for d in self.detectors)
        has_custom_daily = any(
            type(d).evaluate_daily not in (RuleBasedDetector.evaluate_daily, StatisticalDetector.evaluate_daily)
            and getattr(d, "name", None) != "isolation_forest"
            for d in self.detectors
        )

        day_counts = store.list_clean_day_counts()
        cutoffs = self._clean_weekday_cutoffs(day_counts, cfg)
        frozen_cars = {car for car, cday in cutoffs.items() if cday is not None}
        existing = store.load_baselines()

        if not full_rebuild and not has_custom_fit and not has_custom_daily and existing:
            mode = "incremental"
            targets = store.list_trips_since(str(last_analyze))
            preflight_ctx = self._make_context(existing, cfg)
            preflight_events = [
                event
                for trip in targets
                for event in StatisticalDetector().evaluate_trip(trip, preflight_ctx)
            ]
            preflight_exclusions = {
                str(event.session_key) for event in preflight_events if event.session_key
            }
            baselines = self._update_baselines_incremental(
                store, targets, existing, cutoffs, cfg, preflight_exclusions
            )
            baselines_changed = {key: value.to_dict() for key, value in baselines.items()} != {
                key: value.to_dict() for key, value in existing.items()
            }
            if baselines_changed:
                store.replace_baselines(list(baselines.values()))
            store.set_meta("baseline_frozen_at", "per_group")
            store.set_meta(
                "baseline_freeze_status",
                "frozen" if (cutoffs and len(frozen_cars) == len(cutoffs)) else "learning",
            )
            store.set_meta("baseline_freeze_weekdays", json.dumps(cutoffs, sort_keys=True))
            ctx = self._make_context(baselines, cfg)

            raw_events: list[AnomalyEvent] = []
            for detector in self.detectors:
                batch = getattr(detector, "evaluate_trips", None)
                if callable(batch):
                    raw_events.extend(batch(targets, ctx))
                else:
                    for trip in targets:
                        raw_events.extend(detector.evaluate_trip(trip, ctx))
            trip_events = self._confirm_candidates(store, raw_events, cfg)
            if targets:
                store.delete_anomalies_for_sessions({str(trip["session_key"]) for trip in targets})
                store.insert_anomalies(trip_events)

            affected_min_day = (
                self._affected_min_day_for_baselines(store, existing, baselines, cfg)
                if baselines_changed
                else None
            )
            days_computed, daily_anomalies_count = self._run_incremental_daily(
                store, targets, ctx, force_full=False, override_min_day=affected_min_day
            )
            store.set_meta("last_analyze_utc", datetime.now(timezone.utc).isoformat(timespec="microseconds"))
            trips_total = int(store.conn.execute("SELECT COUNT(*) FROM trip_features").fetchone()[0])
            trip_anomalies_count = int(
                store.conn.execute("SELECT COUNT(*) FROM anomalies WHERE session_key IS NOT NULL").fetchone()[0]
            )
            counts = store.get_anomaly_summary()
            return AnalysisResult(
                mode=mode,
                trips_total=trips_total,
                trips_evaluated=len(targets),
                baselines_count=len(baselines),
                trip_anomalies=trip_anomalies_count,
                daily_anomalies=daily_anomalies_count,
                days_computed=days_computed,
                info_count=counts["INFO"],
                warn_count=counts["WARNING"],
                crit_count=counts["CRITICAL"],
                elapsed_s=round(time.monotonic() - started, 3),
            )

        trips = store.list_all_trips()
        if full_rebuild:
            targets = trips
            mode = "rebuild"
            store.backfill_feedback_metadata()
            store.clear_anomalies(only_daily=False)
            store.clear_candidates()
            existing = {}
        else:
            targets = [trip for trip in trips if str(trip.get("ingested_at") or "") > str(last_analyze)]
            mode = "incremental"

        preflight_ctx = self._make_context(existing, cfg)
        preflight_events = [
            event
            for trip in targets
            for event in StatisticalDetector().evaluate_trip(trip, preflight_ctx)
        ]
        preflight_exclusions = {
            str(event.session_key) for event in preflight_events if event.session_key
        }
        learned = self._fit_with_weekday_freeze(
            store, trips, cutoffs, cfg, preflight_exclusions
        )
        baselines = self._merge_frozen_groups(existing, learned, frozen_cars=frozen_cars)
        if {key: value.to_dict() for key, value in baselines.items()} != {
            key: value.to_dict() for key, value in existing.items()
        }:
            store.replace_baselines(list(baselines.values()))
        store.set_meta("baseline_frozen_at", "per_group")
        store.set_meta(
            "baseline_freeze_status",
            "frozen" if (cutoffs and len(frozen_cars) == len(cutoffs)) else "learning",
        )
        store.set_meta("baseline_freeze_weekdays", json.dumps(cutoffs, sort_keys=True))
        ctx = self._make_context(baselines, cfg)

        for detector in self.detectors:
            fit = getattr(detector, "fit", None)
            if callable(fit):
                fit(trips, ctx)

        raw_events = []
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
        if full_rebuild:
            store.relink_feedback()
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
