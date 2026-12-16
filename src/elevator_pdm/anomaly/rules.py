"""Detector tầng 1: Quy tắc vật lý, ngưỡng cứng an toàn và cờ board điều khiển."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from elevator_pdm.anomaly.base import DailyStats, EvaluationContext
from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import AnomalyEvent


class RuleBasedDetector:
    """Phát hiện ngay các sự kiện board điều khiển và vi phạm ngưỡng cứng vật lý."""

    name = "rule_based"
    channel = "controller"

    def evaluate_trip(
        self,
        trip: dict[str, Any],
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        events: list[AnomalyEvent] = []
        car = int(trip["car"])
        session_key = str(trip["session_key"])
        detected_at = str(trip.get("start_local") or datetime.now(timezone.utc).isoformat())
        flags = int(trip.get("traffic_flags") or 0)
        incomplete = bool(trip.get("incomplete"))
        is_maint = bool(flags & TrafficFlag.MAINTENANCE)
        th = {
            "temp_warn_c": ctx.threshold("rules", "temp_warn_c", 65.0),
            "temp_crit_c": ctx.threshold("rules", "temp_crit_c", 75.0),
            "vib_v_warn_mm_s": ctx.threshold("rules", "vib_v_warn_mm_s", 4.5),
            "vib_v_crit_mm_s": ctx.threshold("rules", "vib_v_crit_mm_s", 7.1),
            "missing_vibration_min_ctrl_samples": ctx.threshold("rules", "missing_vibration_min_ctrl_samples", 2.0),
            "missing_vibration_min_run_samples": ctx.threshold("rules", "missing_vibration_min_run_samples", 2.0),
        }

        def emit(
            channel: str,
            severity: str,
            score: float,
            metric_name: str,
            observed: float | None,
            expected: float | None,
            message: str,
            extra: dict[str, Any] | None = None,
        ) -> None:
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
                    observed_value=observed,
                    expected_value=expected,
                    message=message,
                    context=extra or {},
                )
            )

        # 1. Cờ sự kiện nghiêm trọng từ board điều khiển
        if flags & TrafficFlag.FAULT:
            emit(
                "controller",
                "CRITICAL",
                10.0,
                "board_fault",
                float(flags),
                0.0,
                f"Car {car} bật cờ FAULT (bit 5 của 8480) trong chuyến {trip.get('session_id')}.",
                {"traffic_flags": flags, "run_number": trip.get("run_number")},
            )

        if flags & TrafficFlag.OVERLOAD:
            emit(
                "controller",
                "CRITICAL",
                9.0,
                "board_overload",
                float(flags),
                0.0,
                f"Car {car} kích hoạt cờ quá tải OVERLOAD (8471 bit 2).",
                {"traffic_flags": flags},
            )

        if flags & TrafficFlag.FIRE:
            emit(
                "controller",
                "WARNING",
                6.0,
                "board_fire_mode",
                float(flags),
                0.0,
                f"Car {car} chạy ở chế độ báo cháy FIRE (8480 bit 7).",
                {
                    "traffic_flags": flags,
                    "floor_from": trip.get("floor_from"),
                    "floor_to": trip.get("floor_to"),
                },
            )

        # 2. Mất đồng bộ số chuyến (chỉ mức INFO để theo dõi gián đoạn thu thập)
        rn_delta = trip.get("run_counter_delta")
        if rn_delta is not None and int(rn_delta) > 1:
            missing = int(rn_delta) - 1
            emit(
                "controller",
                "INFO",
                float(min(missing, 5)),
                "run_counter_gap",
                float(rn_delta),
                1.0,
                f"Car {car} nhảy bộ đếm chuyến +{rn_delta} (thiếu {missing} chuyến giữa hai phiên).",
                {"run_number": trip.get("run_number"), "missing_trips": missing},
            )

        # 3. Kiểm tra nhất quán động học vật lý (chỉ áp dụng khi không bảo trì & phiên đủ)
        if not is_maint and not incomplete:
            floors_traveled = trip.get("floors_traveled")
            duration_s = trip.get("duration_s")
            if (
                floors_traveled is not None
                and int(floors_traveled) == 0
                and duration_s is not None
                and float(duration_s) >= 10.0
            ):
                emit(
                    "controller",
                    "WARNING",
                    5.0,
                    "zero_floor_long_run",
                    float(duration_s),
                    0.0,
                    f"Car {car} chạy {float(duration_s):.1f}s nhưng không đổi tầng "
                    f"(tầng {trip.get('floor_from')} -> {trip.get('floor_to')}).",
                    {"floor_from": trip.get("floor_from"), "floor_to": trip.get("floor_to")},
                )

            direction = trip.get("direction")
            height_delta = trip.get("height_delta_cm")
            if direction == "up" and height_delta is not None and int(height_delta) < -50:
                emit(
                    "controller",
                    "WARNING",
                    6.0,
                    "height_direction_mismatch",
                    float(height_delta),
                    0.0,
                    f"Car {car} báo chiều LÊN nhưng chiều cao giảm {abs(int(height_delta))} cm.",
                    {"direction": direction, "height_delta_cm": int(height_delta)},
                )
            elif direction == "down" and height_delta is not None and int(height_delta) > 50:
                emit(
                    "controller",
                    "WARNING",
                    6.0,
                    "height_direction_mismatch",
                    float(height_delta),
                    0.0,
                    f"Car {car} báo chiều XUỐNG nhưng chiều cao tăng {int(height_delta)} cm.",
                    {"direction": direction, "height_delta_cm": int(height_delta)},
                )

        # 4. Ngưỡng cứng nhiệt độ bề mặt ES-VS-01
        temp_max = trip.get("temp_max")
        if temp_max is not None:
            t_val = float(temp_max)
            t_warn = th.get("temp_warn_c", 65.0)
            t_crit = th.get("temp_crit_c", 75.0)
            if t_val >= t_crit:
                emit(
                    "thermal",
                    "CRITICAL",
                    10.0,
                    "temp_hard_limit",
                    t_val,
                    t_crit,
                    f"Car {car} nhiệt độ máy kéo đạt {t_val:.1f}°C (>= ngưỡng nguy cấp {t_crit:.1f}°C).",
                    {"sensor_epoch_id": trip.get("sensor_epoch_id")},
                )
            elif t_val >= t_warn:
                emit(
                    "thermal",
                    "WARNING",
                    7.0,
                    "temp_hard_limit",
                    t_val,
                    t_warn,
                    f"Car {car} nhiệt độ máy kéo đạt {t_val:.1f}°C (>= ngưỡng cảnh báo {t_warn:.1f}°C).",
                    {"sensor_epoch_id": trip.get("sensor_epoch_id")},
                )

        # 5. Ngưỡng cứng rung tổng vận tốc (ISO 20816) trên mẫu phase == "run"
        vib_v_max = trip.get("vib_v_max")
        if vib_v_max is not None:
            v_val = float(vib_v_max)
            v_warn = th.get("vib_v_warn_mm_s", 4.5)
            v_crit = th.get("vib_v_crit_mm_s", 7.1)
            if v_val >= v_crit:
                emit(
                    "vibration",
                    "CRITICAL",
                    10.0,
                    "vib_iso_limit",
                    v_val,
                    v_crit,
                    f"Car {car} vận tốc rung đạt {v_val:.1f} mm/s (>= ngưỡng nguy cấp {v_crit:.1f} mm/s).",
                    {"sensor_epoch_id": trip.get("sensor_epoch_id")},
                )
            elif v_val >= v_warn:
                emit(
                    "vibration",
                    "WARNING",
                    7.0,
                    "vib_iso_limit",
                    v_val,
                    v_warn,
                    f"Car {car} vận tốc rung đạt {v_val:.1f} mm/s (>= ngưỡng cảnh báo {v_warn:.1f} mm/s).",
                    {"sensor_epoch_id": trip.get("sensor_epoch_id")},
                )

        # 6. Mất dữ liệu rung: chỉ Car có epoch cảm biến và chuyến controller đủ tin cậy.
        # Car 2 không có epoch nên không sinh báo giả theo thiết kế PoC.
        if (
            trip.get("sensor_epoch_id")
            and not incomplete
            and not is_maint
            and not (flags & (TrafficFlag.FAULT | TrafficFlag.FIRE | TrafficFlag.OVERLOAD))
            and int(trip.get("n_ctrl_run") or 0) >= int(th["missing_vibration_min_ctrl_samples"])
            and int(trip.get("n_vib_run") or 0) < int(th["missing_vibration_min_run_samples"])
        ):
            observed = float(trip.get("n_vib_run") or 0)
            expected = float(th["missing_vibration_min_run_samples"])
            emit(
                "vibration",
                "INFO",
                expected - observed,
                "vibration_data_missing",
                observed,
                expected,
                f"Ứng viên mất dữ liệu rung: Car {car} chỉ có {int(observed)} mẫu phase run "
                f"(cần tối thiểu {int(expected)}) trong chuyến {trip.get('session_id')}.",
                {
                    "sensor_epoch_id": trip.get("sensor_epoch_id"),
                    "n_vib_total": int(trip.get("n_vib_total") or 0),
                    "n_vib_run": int(observed),
                    "direction": trip.get("direction"),
                    "floor_from": trip.get("floor_from"),
                    "floor_to": trip.get("floor_to"),
                },
            )

        return events

    def evaluate_daily(
        self,
        day_stats: DailyStats,
        ctx: EvaluationContext,
    ) -> list[AnomalyEvent]:
        return []
