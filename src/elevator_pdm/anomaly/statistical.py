"""Detector tầng 2: Thống kê bền vững (Modified Z-score theo chế độ chạy & mount_epoch)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from elevator_pdm.anomaly.base import BaselineStat, DailyStats, EvaluationContext
from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import AnomalyEvent

SKIP_STAT_FLAGS = (
    TrafficFlag.MAINTENANCE
    | TrafficFlag.FAULT
    | TrafficFlag.FIRE
    | TrafficFlag.OVERLOAD
    | TrafficFlag.REGISTER_GAP
)


def modified_z_score(value: float, median: float, mad: float, eps: float) -> float:
    """Modified Z-score với sàn nhiễu vật lý `eps` chống chia 0 khi lượng tử hóa thô."""
    scale = max(float(mad), float(eps))
    return round(0.6745 * (float(value) - float(median)) / scale, 3)


class StatisticalDetector:
    """Phát hiện lệch bất thường từng chuyến so với baseline tuyến tầng & mốc cảm biến."""

    name = "statistical_mad"
    channel = "controller"

    @staticmethod
    def _metric_config(
        ctx: EvaluationContext, metric: str, defaults: dict[str, Any]
    ) -> dict[str, Any]:
        """Đọc ngưỡng statistical theo metric, với mặc định tương thích cấu hình cũ."""
        configured = ctx.metric_thresholds(metric)
        return {key: configured.get(key, value) for key, value in defaults.items()}

    def evaluate_trip(
        self,
        trip: dict[str, Any],
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        flags = int(trip.get("traffic_flags") or 0)
        if trip.get("incomplete") or (flags & SKIP_STAT_FLAGS):
            return []
        direction = trip.get("direction")
        if direction not in ("up", "down"):
            return []
        if int(trip.get("n_ctrl_run") or 0) < 2:
            return []

        events: list[AnomalyEvent] = []
        car = int(trip["car"])
        session_key = str(trip["session_key"])
        detected_at = str(trip.get("start_local") or datetime.now(timezone.utc).isoformat())
        floor_from = trip.get("floor_from")
        floor_to = trip.get("floor_to")
        floors_traveled = trip.get("floors_traveled")

        def emit(
            channel: str,
            severity: str,
            score: float,
            metric_name: str,
            observed: float,
            bs: BaselineStat,
            message: str,
            extra: dict[str, Any] | None = None,
        ) -> None:
            ctx_payload = {
                "regime_key": bs.regime_key,
                "baseline_median": bs.median,
                "baseline_mad": bs.mad,
                "baseline_p95": bs.p95,
                "baseline_p99": bs.p99,
                "baseline_n": bs.sample_count,
                "sensor_epoch_id": bs.sensor_epoch_id,
            }
            if extra:
                ctx_payload.update(extra)
            events.append(
                AnomalyEvent(
                    session_key=session_key,
                    car=car,
                    detected_at=detected_at,
                    detector_name=self.name,
                    channel=channel,
                    severity=severity,
                    score=score,
                    metric_name=metric_name,
                    observed_value=round(observed, 4),
                    expected_value=bs.median,
                    message=f"Ứng viên bất thường: {message}",
                    context=ctx_payload,
                )
            )

        # ---- 1. Kênh Controller: Dòng điện đỉnh & trung bình (một phía dương) ----
        # Đọc ngưỡng từ `thresholds.statistical.<metric>` (hỗ trợ `by_car` cho đặc tính
        # tái sinh / đối trọng riêng của Car 1 vs Car 2). Nếu cấu hình cũ chỉ đặt ngưỡng
        # phẳng `current_max_warn_raw` / `current_mean_warn_raw` mà chưa khai báo mục
        # `thresholds.statistical.<metric>`, giữ đường tương thích ngược để không phá
        # bộ test legacy.
        thresholds = ctx.config.get("thresholds") or {}
        rules_thresholds = (
            thresholds.get("rules")
            if isinstance(thresholds.get("rules"), dict)
            else thresholds
        )
        load_unnormalized = trip.get("passenger_count_ext") is None
        for metric, legacy_defaults, warn_key, crit_key, label in (
            (
                "current_max_abs",
                {
                    "eps": 15.0,
                    "min_delta": 60.0,
                    "p99_margin": 25.0,
                    "warn_margin": 80.0,
                    "crit_margin": 130.0,
                    "warn_z": 4.0,
                    "critical_z": 8.0,
                },
                "current_max_warn_raw",
                "current_max_crit_raw",
                "Dòng điện đỉnh (8481 raw)",
            ),
            (
                "current_mean_abs",
                {
                    "eps": 12.0,
                    "min_delta": 50.0,
                    "p99_margin": 20.0,
                    "warn_margin": 65.0,
                    "crit_margin": 110.0,
                    "warn_z": 4.0,
                    "critical_z": 8.0,
                },
                "current_mean_warn_raw",
                "current_mean_crit_raw",
                "Dòng điện trung bình (8481 raw)",
            ),
        ):
            raw_v = trip.get(metric)
            if raw_v is None:
                continue
            val = float(raw_v)
            bs = ctx.lookup_controller_baseline(
                car, direction, floor_from, floor_to, floors_traveled, metric
            )
            if bs is None:
                continue

            stat_cfg = ctx.metric_thresholds(metric, car=car)
            has_legacy_floor = warn_key in rules_thresholds or crit_key in rules_thresholds
            if not stat_cfg and has_legacy_floor:
                eps = float(legacy_defaults["eps"])
                min_delta = float(legacy_defaults["min_delta"])
                p99_m = float(legacy_defaults["p99_margin"])
                warn_m = float(legacy_defaults["warn_margin"])
                crit_m = float(legacy_defaults["crit_margin"])
                z = modified_z_score(val, bs.median, bs.mad, eps)
                p99_gate = bs.p99 if bs.p99 is not None else bs.median
                info_gate = p99_gate + max(p99_m, 0.12 * p99_gate)
                if val - bs.median >= min_delta and val >= info_gate and z >= 4.0:
                    warn_gate = p99_gate + max(warn_m, 0.30 * p99_gate)
                    crit_gate = p99_gate + max(crit_m, 0.50 * p99_gate)
                    warn_floor = float(rules_thresholds.get(warn_key, 0.0))
                    crit_floor = float(rules_thresholds.get(crit_key, 0.0))
                    if val >= crit_gate and z >= 8.0 and val >= crit_floor:
                        sev = "CRITICAL"
                    elif val >= warn_gate and z >= 5.5 and val >= warn_floor:
                        sev = "WARNING"
                    else:
                        sev = "INFO" if load_unnormalized else "WARNING"
                    load_note = (
                        " (tải cao đơn lẻ, chưa chuẩn hóa số khách)"
                        if sev == "INFO"
                        else ""
                    )
                    emit(
                        "controller",
                        sev,
                        z,
                        metric,
                        val,
                        bs,
                        f"Car {car} {label} tăng bất thường ({val:.1f} vs nền {bs.median:.1f}, "
                        f"p99={p99_gate:.1f}, z={z:.2f}) ở {bs.regime_key}{load_note}.",
                        {"load_unnormalized": load_unnormalized},
                    )
                continue

            eps = float(stat_cfg.get("eps", 8.0 if metric == "current_max_abs" else 6.0))
            min_delta = float(
                stat_cfg.get("min_delta", 35.0 if metric == "current_max_abs" else 25.0)
            )
            warn_z = float(stat_cfg.get("warn_z", 3.0))
            critical_z = float(stat_cfg.get("critical_z", 1000.0))
            use_p99 = bool(stat_cfg.get("p99_gate", False))
            p95_mult = float(stat_cfg.get("p95_mult", 0.0))
            med_mult = float(stat_cfg.get("med_mult", 0.0))
            warn_floor = float(stat_cfg.get("warn_floor", 0.0))
            crit_floor = float(stat_cfg.get("crit_floor", 0.0))

            p95_val = bs.p95 if bs.p95 is not None else bs.median
            p99_val = bs.p99 if bs.p99 is not None else bs.median
            z = modified_z_score(val, bs.median, bs.mad, eps)
            if val - bs.median < min_delta or z < warn_z or val < warn_floor:
                continue
            if use_p99 and val <= p99_val:
                continue
            if p95_mult > 0.0 and val <= p95_val * p95_mult:
                continue
            if med_mult > 0.0 and val < bs.median * med_mult:
                continue

            if z >= critical_z and val > p99_val and val >= crit_floor:
                sev = "CRITICAL"
            else:
                sev = "WARNING"
            emit(
                "controller",
                sev,
                z,
                metric,
                val,
                bs,
                f"Car {car} {label} tăng bất thường ({val:.1f} vs nền {bs.median:.1f}, "
                f"p95={p95_val:.1f}, p99={p99_val:.1f}, z={z:.2f}) ở {bs.regime_key}.",
                {"load_unnormalized": load_unnormalized},
            )

        duration_cfg = ctx.metric_thresholds("duration_s")
        duration_eps = float(duration_cfg.get("eps", 1.5))
        duration_delta = float(duration_cfg.get("min_delta", 4.5))
        duration_warn_z = float(duration_cfg.get("warn_z", 4.0))
        duration_critical_z = float(duration_cfg.get("critical_z", 6.5))
        duration_start_unc_max = float(duration_cfg.get("start_uncertainty_max_s", 10.0))
        duration_p99_gate = bool(duration_cfg.get("p99_gate", True))
        dur = trip.get("duration_s")
        start_unc = float(trip.get("start_uncertainty_s") or 0.0)
        stop_unc = float(trip.get("stop_uncertainty_s") or 0.0)
        if dur is not None and start_unc <= duration_start_unc_max:
            dur_val = float(dur)
            bs = ctx.lookup_controller_baseline(
                car, direction, floor_from, floor_to, floors_traveled, "duration_s"
            )
            if bs is not None:
                effective_dur = dur_val - stop_unc
                z = modified_z_score(effective_dur, bs.median, bs.mad, eps=duration_eps)
                p99_gate = bs.p99 if bs.p99 is not None else bs.median
                above_p99 = not duration_p99_gate or effective_dur > p99_gate
                if effective_dur - bs.median >= duration_delta and above_p99 and z >= duration_warn_z:
                    sev = "CRITICAL" if z >= duration_critical_z else "WARNING"
                    emit(
                        "controller", sev, z, "duration_s", effective_dur, bs,
                        f"Car {car} thời lượng hiệu dụng kéo dài ({effective_dur:.1f}s, raw={dur_val:.1f}s, "
                        f"nền hiệu dụng {bs.median:.1f}s, stop_unc={stop_unc:.1f}s, z={z:.2f}) ở {bs.regime_key}.",
                        {"duration_raw_s": dur_val, "stop_uncertainty_s": stop_unc, "start_uncertainty_s": start_unc},
                    )

        # ---- 3. Kênh Controller: Tốc độ đỉnh tụt bất thường (chuyến >= 2 tầng) ----
        speed_cfg = ctx.metric_thresholds("speed_max")
        speed_eps = float(speed_cfg.get("eps", 60.0))
        speed_delta = float(speed_cfg.get("min_delta", 250.0))
        speed_warn_z = float(speed_cfg.get("warn_z", 4.5))
        speed_critical_z = float(speed_cfg.get("critical_z", 7.0))
        speed_min_floors = int(speed_cfg.get("min_floors", 2))
        spd = trip.get("speed_max")
        if spd is not None and floors_traveled is not None and int(floors_traveled) >= speed_min_floors:
            spd_val = float(spd)
            bs = ctx.lookup_controller_baseline(
                car, direction, floor_from, floor_to, floors_traveled, "speed_max"
            )
            if bs is not None:
                z = modified_z_score(spd_val, bs.median, bs.mad, eps=speed_eps)
                if bs.median - spd_val >= speed_delta and z <= -speed_warn_z:
                    sev = "CRITICAL" if z <= -speed_critical_z else "WARNING"
                    emit(
                        "controller",
                        sev,
                        abs(z),
                        "speed_max",
                        spd_val,
                        bs,
                        f"Car {car} tốc độ đỉnh thấp bất thường ({spd_val:.0f} vs nền {bs.median:.0f} mm/s, "
                        f"z={z:.2f}) ở {bs.regime_key}.",
                    )

        # ---- 4. Kênh Nhiệt độ & Rung tổng (tách theo sensor_epoch_id) ----
        epoch_id = trip.get("sensor_epoch_id")
        if epoch_id:
            ep_regime = f"epoch:{epoch_id}"

            temp_mean = trip.get("temp_mean")
            temp_cfg = self._metric_config(
                ctx,
                "temp_mean",
                {"eps": 1.5, "min_delta": 5.0, "warn_z": 4.0, "critical_z": 6.5},
            )
            if temp_mean is not None:
                t_val = float(temp_mean)
                bs = ctx.get_baseline("thermal", car, ep_regime, "temp_mean", str(epoch_id))
                if bs is not None:
                    z = modified_z_score(t_val, bs.median, bs.mad, eps=float(temp_cfg["eps"]))
                    if (
                        t_val - bs.median >= float(temp_cfg["min_delta"])
                        and z >= float(temp_cfg["warn_z"])
                    ):
                        sev = "CRITICAL" if z >= float(temp_cfg["critical_z"]) else "WARNING"
                        emit(
                            "thermal",
                            sev,
                            z,
                            "temp_mean",
                            t_val,
                            bs,
                            f"Car {car} nhiệt độ trung bình tăng bất thường ({t_val:.1f}°C vs nền "
                            f"{bs.median:.1f}°C, z={z:.2f}, epoch={epoch_id}).",
                        )

            if int(trip.get("n_vib_run") or 0) >= 2:
                for metric, unit in (
                    ("vib_a_max", "m/s²"),
                    ("vib_v_max", "mm/s"),
                ):
                    raw_v = trip.get(metric)
                    if raw_v is None:
                        continue
                    vib_cfg = self._metric_config(
                        ctx,
                        metric,
                        {
                            "eps": 0.3,
                            "min_delta": 1.0,
                            "warn_z": 4.0,
                            "critical_z": 6.5,
                            "p99_gate": True,
                        },
                    )
                    v_val = float(raw_v)
                    bs = ctx.lookup_vibration_baseline(
                        car, str(epoch_id), direction, floor_from, floor_to, floors_traveled, metric
                    )
                    if bs is None:
                        continue
                    z = modified_z_score(v_val, bs.median, bs.mad, eps=float(vib_cfg["eps"]))
                    p99_gate = bs.p99 if bs.p99 is not None else bs.median
                    above_p99 = not bool(vib_cfg["p99_gate"]) or v_val > p99_gate
                    if (
                        v_val - bs.median >= float(vib_cfg["min_delta"])
                        and above_p99
                        and z >= float(vib_cfg["warn_z"])
                    ):
                        sev = "CRITICAL" if z >= float(vib_cfg["critical_z"]) else "WARNING"
                        emit(
                            "vibration",
                            sev,
                            z,
                            metric,
                            v_val,
                            bs,
                            f"Car {car} {metric} vượt nền bất thường ({v_val:.2f} vs nền "
                            f"{bs.median:.2f} {unit}, z={z:.2f}, epoch={epoch_id}).",
                        )

        return events

    def evaluate_daily(
        self,
        day_stats: DailyStats,
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        return []
