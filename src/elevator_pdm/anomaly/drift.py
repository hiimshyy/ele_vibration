"""Detector tầng 3: Theo dõi trôi xu hướng theo ngày (EWMA), so sánh chéo cabin và tính Health Score."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import EvaluationContext
from elevator_pdm.anomaly.baseline import compute_robust_stats
from elevator_pdm.anomaly.statistical import modified_z_score
from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import AnomalyEvent, DailyHealth


def _median(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return round(ordered[mid], 4)
    return round((ordered[mid - 1] + ordered[mid]) / 2.0, 4)


def compute_daily_health_and_drift(
    trips: Sequence[dict[str, Any]],
    trip_anomalies: Sequence[AnomalyEvent],
    ctx: EvaluationContext,
    ewma_alpha: float = 0.35,
    min_day_clean_trips: int = 10,
    drift_warn_z: float = 2.0,
    drift_crit_z: float = 3.5,
    initial_ewma_by_car: Optional[dict[int, dict[str, Optional[float]]]] = None,
    historical_peer_curr: Optional[dict[str, dict[int, float]]] = None,
    historical_peer_dur: Optional[dict[str, dict[int, float]]] = None,
    historical_daily_records: Optional[dict[tuple[int, str], DailyHealth]] = None,
) -> tuple[list[DailyHealth], list[AnomalyEvent]]:
    """Tổng hợp `DailyHealth` cho từng `(car, day_local)` và phát hiện trôi xu hướng (EWMA + peer)."""
    trips_by_car_day: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for t in trips:
        day = str(t.get("day_local") or "")
        if not day:
            continue
        trips_by_car_day[(int(t["car"]), day)].append(t)

    anom_by_car_day: dict[tuple[int, str], list[AnomalyEvent]] = defaultdict(list)
    for a in trip_anomalies:
        day = str(a.detected_at or "")[:10]
        if day:
            anom_by_car_day[(int(a.car), day)].append(a)

    cars = sorted({car for car, _ in trips_by_car_day})
    daily_records: dict[tuple[int, str], DailyHealth] = {}
    daily_anomalies: list[AnomalyEvent] = []

    # Dữ liệu phụ cho so sánh chéo Car 1 vs Car 2 (kết hợp ngày lịch sử nếu chạy incremental)
    peer_day_curr: dict[str, dict[int, float]] = defaultdict(dict)
    if historical_peer_curr:
        for d, cmap in historical_peer_curr.items():
            peer_day_curr[d].update(cmap)
    peer_day_dur: dict[str, dict[int, float]] = defaultdict(dict)
    if historical_peer_dur:
        for d, cmap in historical_peer_dur.items():
            peer_day_dur[d].update(cmap)

    for car in cars:
        days = sorted(day for c, day in trips_by_car_day if c == car)
        prior = (initial_ewma_by_car or {}).get(car) or {}
        ewma_state: dict[str, Optional[float]] = {
            "current": prior.get("current"),
            "duration": prior.get("duration"),
            "vibration": prior.get("vibration"),
        }

        for day in days:
            day_trips = trips_by_car_day[(car, day)]
            day_anoms = anom_by_car_day.get((car, day), [])

            total_trips = len(day_trips)
            clean_trips_list = [t for t in day_trips if t.get("is_baseline_eligible")]
            clean_trips = len(clean_trips_list)
            maint_trips = sum(
                1 for t in day_trips if int(t.get("traffic_flags") or 0) & TrafficFlag.MAINTENANCE
            )
            fault_trips = sum(
                1 for t in day_trips if int(t.get("traffic_flags") or 0) & TrafficFlag.FAULT
            )

            warn_count = sum(1 for a in day_anoms if a.severity == "WARNING")
            crit_count = sum(1 for a in day_anoms if a.severity == "CRITICAL")

            curr_z_list: list[float] = []
            dur_z_list: list[float] = []
            vib_z_list: list[float] = []
            clean_currs: list[float] = []
            clean_durs: list[float] = []

            for t in clean_trips_list:
                direction = t.get("direction")
                ff = t.get("floor_from")
                ft = t.get("floor_to")
                span = t.get("floors_traveled")

                c_val = t.get("current_max_abs")
                if c_val is not None:
                    fc = float(c_val)
                    clean_currs.append(fc)
                    bs = ctx.lookup_controller_baseline(car, direction, ff, ft, span, "current_max_abs")
                    if bs is not None:
                        curr_z_list.append(modified_z_score(fc, bs.median, bs.mad, 15.0))

                d_val = t.get("duration_s")
                if d_val is not None:
                    fd = float(d_val)
                    clean_durs.append(fd)
                    bs = ctx.lookup_controller_baseline(car, direction, ff, ft, span, "duration_s")
                    if bs is not None:
                        dur_z_list.append(modified_z_score(fd, bs.median, bs.mad, 1.5))

                epoch_id = t.get("sensor_epoch_id")
                va_val = t.get("vib_a_max")
                if epoch_id and va_val is not None and int(t.get("n_vib_run") or 0) >= 2:
                    bs = ctx.lookup_vibration_baseline(
                        car, str(epoch_id), direction, ff, ft, span, "vib_a_max"
                    )
                    if bs is not None:
                        vib_z_list.append(modified_z_score(float(va_val), bs.median, bs.mad, 0.3))

            curr_drift_z = _median(curr_z_list)
            dur_drift_z = _median(dur_z_list)
            vib_drift_z = _median(vib_z_list)

            temps = [float(t["temp_mean"]) for t in day_trips if t.get("temp_mean") is not None]
            temp_mean = round(sum(temps) / len(temps), 2) if temps else None

            # Ước lượng mật độ chuyến/giờ trong khung thời gian hoạt động của ngày
            start_ms_list = [int(t["start_ms"]) for t in day_trips if t.get("start_ms")]
            if len(start_ms_list) >= 2:
                span_hours = max((max(start_ms_list) - min(start_ms_list)) / 3_600_000.0, 0.25)
                trips_per_hour = round(total_trips / span_hours, 2)
            else:
                trips_per_hour = float(total_trips)

            day_peer_curr: Optional[float] = None
            day_peer_dur: Optional[float] = None
            if clean_trips >= 20:
                mc = _median(clean_currs)
                md = _median(clean_durs)
                if mc is not None and mc > 0:
                    peer_day_curr[day][car] = mc
                    day_peer_curr = mc
                if md is not None:
                    peer_day_dur[day][car] = md
                    day_peer_dur = md

            # Cập nhật EWMA theo ngày khi đủ số chuyến sạch tối thiểu
            ewma_snapshot: dict[str, Optional[float]] = {}
            for key, raw_z, channel, label in (
                ("current", curr_drift_z, "controller", "dòng điện"),
                ("duration", dur_drift_z, "controller", "thời gian chuyến"),
                ("vibration", vib_drift_z, "vibration", "gia tốc rung"),
            ):
                if raw_z is not None and clean_trips >= min_day_clean_trips:
                    prev = ewma_state[key]
                    cur_ewma = raw_z if prev is None else (ewma_alpha * raw_z + (1.0 - ewma_alpha) * prev)
                    cur_ewma = round(cur_ewma, 3)
                    ewma_state[key] = cur_ewma
                    ewma_snapshot[key] = cur_ewma

                    if cur_ewma >= drift_warn_z:
                        sev = "CRITICAL" if cur_ewma >= drift_crit_z else "WARNING"
                        ev = AnomalyEvent(
                            session_key=None,
                            car=car,
                            detected_at=f"{day}T23:59:59",
                            detector_name="drift_ewma",
                            channel=channel,
                            severity=sev,
                            score=cur_ewma,
                            metric_name=f"{key}_drift_ewma",
                            observed_value=cur_ewma,
                            expected_value=0.0,
                            message=(
                                f"Car {car} ngày {day} có xu hướng trôi tăng {label} "
                                f"(EWMA z={cur_ewma:.2f}, ngày z={raw_z:.2f}, n_sạch={clean_trips})."
                            ),
                            context={
                                "day_local": day,
                                "day_median_z": raw_z,
                                "ewma_z": cur_ewma,
                                "clean_trips": clean_trips,
                            },
                        )
                        daily_anomalies.append(ev)
                        if sev == "CRITICAL":
                            crit_count += 1
                        else:
                            warn_count += 1
                else:
                    ewma_snapshot[key] = ewma_state[key]

            # Tính Health Score (0..100) dễ giải thích
            denom = max(clean_trips, 1)
            fault_pen = min(30.0, fault_trips * 15.0)
            crit_pen = min(35.0, (crit_count / denom) * 400.0)
            warn_pen = min(20.0, (warn_count / denom) * 150.0)
            drift_pen = min(
                20.0,
                sum(
                    max(0.0, float(v) - 1.0) * 5.0
                    for v in ewma_snapshot.values()
                    if v is not None
                ),
            )
            health_score = round(max(0.0, min(100.0, 100.0 - fault_pen - crit_pen - warn_pen - drift_pen)), 1)

            daily_records[(car, day)] = DailyHealth(
                day_car_key=f"{day}|car{car}",
                day_local=day,
                car=car,
                total_trips=total_trips,
                clean_trips=clean_trips,
                maintenance_trips=maint_trips,
                fault_trips=fault_trips,
                anomaly_warn_count=warn_count,
                anomaly_crit_count=crit_count,
                health_score=health_score,
                temp_mean=temp_mean,
                current_drift_z=curr_drift_z,
                duration_drift_z=dur_drift_z,
                vib_drift_z=vib_drift_z,
                summary={
                    "trips_per_active_hour": trips_per_hour,
                    "ewma_current_z": ewma_snapshot.get("current"),
                    "ewma_duration_z": ewma_snapshot.get("duration"),
                    "ewma_vibration_z": ewma_snapshot.get("vibration"),
                    "peer_clean_curr_med": day_peer_curr,
                    "peer_clean_dur_med": day_peer_dur,
                },
            )

    # ---- So sánh chéo Car 1 vs Car 2 theo ngày ----
    common_days = sorted(
        d for d, cmap in peer_day_curr.items() if 1 in cmap and 2 in cmap and cmap[2] > 0
    )
    if common_days:
        ratios = {d: round(peer_day_curr[d][1] / peer_day_curr[d][2], 3) for d in common_days}
        dur_diffs = {
            d: round(peer_day_dur[d][2] - peer_day_dur[d][1], 2)
            for d in common_days
            if 1 in peer_day_dur.get(d, {}) and 2 in peer_day_dur.get(d, {})
        }
        med_ratio, mad_ratio, _, _ = compute_robust_stats(list(ratios.values()))

        for d in common_days:
            r_val = ratios[d]
            for c in (1, 2):
                rec = daily_records.get((c, d))
                if rec is None and historical_daily_records is not None:
                    rec = historical_daily_records.get((c, d))
                if rec is not None:
                    rec.summary["peer_curr_ratio_c1_c2"] = r_val
                    rec.summary["peer_curr_ratio_median"] = med_ratio
                    if d in dur_diffs:
                        rec.summary["peer_dur_diff_c2_minus_c1_s"] = dur_diffs[d]

            if len(common_days) >= 5:
                z_ratio = modified_z_score(r_val, med_ratio, mad_ratio, eps=0.10)
                rel_shift = abs(r_val - med_ratio) / max(med_ratio, 0.1)
                if abs(z_ratio) >= 3.5 and rel_shift >= 0.15:
                    affected_car = 1 if r_val > med_ratio else 2
                    ev = AnomalyEvent(
                        session_key=None,
                        car=affected_car,
                        detected_at=f"{d}T23:59:59",
                        detector_name="peer_comparison",
                        channel="controller",
                        severity="WARNING",
                        score=abs(z_ratio),
                        metric_name="peer_current_ratio_c1_c2",
                        observed_value=r_val,
                        expected_value=med_ratio,
                        message=(
                            f"Tỷ số dòng điện Car 1/Car 2 ngày {d} lệch mạnh "
                            f"({r_val:.2f} vs nền {med_ratio:.2f}, z={z_ratio:.2f})."
                        ),
                        context={"day_local": d, "ratio": r_val, "median_ratio": med_ratio},
                    )
                    daily_anomalies.append(ev)
                    rec = daily_records.get((affected_car, d))
                    if rec is not None:
                        rec.anomaly_warn_count += 1

    ordered_daily = sorted(daily_records.values(), key=lambda r: (r.day_local, r.car))
    return ordered_daily, daily_anomalies
