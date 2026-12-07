"""Detector robust z-score (median/MAD) cho từng chuyến."""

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
    """Phát hiện ứng viên bất thường từng chuyến theo baseline tuyến tầng và mốc cảm biến."""

    name = "statistical_mad"
    channel = "controller"

    @staticmethod
    def _metric_config(ctx: EvaluationContext, metric: str, defaults: dict[str, Any]) -> dict[str, Any]:
        configured = ctx.metric_thresholds(metric)
        return {key: configured.get(key, value) for key, value in defaults.items()}

    def evaluate_trip(self, trip: dict[str, Any], ctx: EvaluationContext) -> list[AnomalyEvent]:
        flags = int(trip.get("traffic_flags") or 0)
        if trip.get("incomplete") or (flags & SKIP_STAT_FLAGS):
            return []
        direction = trip.get("direction")
        if direction not in ("up", "down") or int(trip.get("n_ctrl_run") or 0) < 2:
            return []

        events: list[AnomalyEvent] = []
        car = int(trip["car"])
        session_key = str(trip["session_key"])
        detected_at = str(trip.get("start_local") or datetime.now(timezone.utc).isoformat())
        floor_from = trip.get("floor_from")
        floor_to = trip.get("floor_to")
        floors_traveled = trip.get("floors_traveled")

        def emit(
            channel: str, severity: str, score: float, metric_name: str, observed: float,
            baseline: BaselineStat, message: str, extra: dict[str, Any] | None = None,
        ) -> None:
            context = {
                "regime_key": baseline.regime_key,
                "baseline_median": baseline.median,
                "baseline_mad": baseline.mad,
                "baseline_p95": baseline.p95,
                "baseline_p99": baseline.p99,
                "baseline_n": baseline.sample_count,
                "sensor_epoch_id": baseline.sensor_epoch_id,
            }
            if extra:
                context.update(extra)
            events.append(AnomalyEvent(
                session_key=session_key, car=car, detected_at=detected_at,
                detector_name=self.name, channel=channel, severity=severity, score=score,
                metric_name=metric_name, observed_value=round(observed, 4),
                expected_value=baseline.median, message=f"Ứng viên bất thường: {message}",
                context=context,
            ))

        for metric, label in (
            ("current_max_abs", "Dòng điện đỉnh (8481 raw)"),
            ("current_mean_abs", "Dòng điện trung bình (8481 raw)"),
        ):
            value = trip.get(metric)
            if value is None:
                continue
            cfg = self._metric_config(ctx, metric, {
                "eps": 15.0 if metric == "current_max_abs" else 12.0,
                "min_delta": 55.0 if metric == "current_max_abs" else 45.0,
                "warn_z": 4.0, "critical_z": 6.5, "p99_gate": True,
            })
            val = float(value)
            baseline = ctx.lookup_controller_baseline(car, direction, floor_from, floor_to, floors_traveled, metric)
            if baseline is None:
                continue
            z = modified_z_score(val, baseline.median, baseline.mad, float(cfg["eps"]))
            p99 = baseline.p99 if baseline.p99 is not None else baseline.median
            above_p99 = not bool(cfg["p99_gate"]) or val > p99
            if val - baseline.median >= float(cfg["min_delta"]) and above_p99 and z >= float(cfg["warn_z"]):
                severity = "CRITICAL" if z >= float(cfg["critical_z"]) else "WARNING"
                emit("controller", severity, z, metric, val, baseline,
                     f"Car {car} {label} tăng ({val:.1f} raw vs nền {baseline.median:.1f} raw, p99={p99:.1f}, z={z:.2f}) ở {baseline.regime_key}.")

        duration = trip.get("duration_s")
        cfg = self._metric_config(ctx, "duration_s", {
            "eps": 1.5, "min_delta": 4.5, "warn_z": 4.0, "critical_z": 6.5,
            "start_uncertainty_max_s": 10.0, "p99_gate": True,
        })
        start_unc = float(trip.get("start_uncertainty_s") or 0.0)
        stop_unc = float(trip.get("stop_uncertainty_s") or 0.0)
        if duration is not None and start_unc <= float(cfg["start_uncertainty_max_s"]):
            duration_value = float(duration)
            baseline = ctx.lookup_controller_baseline(car, direction, floor_from, floor_to, floors_traveled, "duration_s")
            if baseline is not None:
                effective = duration_value - stop_unc
                z = modified_z_score(effective, baseline.median, baseline.mad, float(cfg["eps"]))
                p99 = baseline.p99 if baseline.p99 is not None else baseline.median
                above_p99 = not bool(cfg["p99_gate"]) or effective > p99
                if effective - baseline.median >= float(cfg["min_delta"]) and above_p99 and z >= float(cfg["warn_z"]):
                    severity = "CRITICAL" if z >= float(cfg["critical_z"]) else "WARNING"
                    emit("controller", severity, z, "duration_s", effective, baseline,
                         f"Car {car} thời lượng hiệu dụng kéo dài ({effective:.1f}s, raw={duration_value:.1f}s, "
                         f"nền hiệu dụng {baseline.median:.1f}s, stop_unc={stop_unc:.1f}s, z={z:.2f}) ở {baseline.regime_key}.",
                         {"duration_raw_s": duration_value, "stop_uncertainty_s": stop_unc, "start_uncertainty_s": start_unc})

        speed = trip.get("speed_max")
        cfg = self._metric_config(ctx, "speed_max", {
            "eps": 60.0, "min_delta": 250.0, "warn_z": 4.5, "critical_z": 7.0, "min_floors": 2,
        })
        if speed is not None and floors_traveled is not None and int(floors_traveled) >= int(cfg["min_floors"]):
            speed_value = float(speed)
            baseline = ctx.lookup_controller_baseline(car, direction, floor_from, floor_to, floors_traveled, "speed_max")
            if baseline is not None:
                z = modified_z_score(speed_value, baseline.median, baseline.mad, float(cfg["eps"]))
                if baseline.median - speed_value >= float(cfg["min_delta"]) and z <= -float(cfg["warn_z"]):
                    severity = "CRITICAL" if z <= -float(cfg["critical_z"]) else "WARNING"
                    emit("controller", severity, abs(z), "speed_max", speed_value, baseline,
                         f"Car {car} tốc độ đỉnh thấp ({speed_value:.0f} vs nền {baseline.median:.0f} mm/s, z={z:.2f}) ở {baseline.regime_key}.")

        epoch_id = trip.get("sensor_epoch_id")
        if not epoch_id:
            return events
        temp_value = trip.get("temp_mean")
        cfg = self._metric_config(ctx, "temp_mean", {"eps": 1.5, "min_delta": 5.0, "warn_z": 4.0, "critical_z": 6.5})
        if temp_value is not None:
            baseline = ctx.get_baseline("thermal", car, f"epoch:{epoch_id}", "temp_mean", str(epoch_id))
            if baseline is not None:
                value = float(temp_value)
                z = modified_z_score(value, baseline.median, baseline.mad, float(cfg["eps"]))
                if value - baseline.median >= float(cfg["min_delta"]) and z >= float(cfg["warn_z"]):
                    severity = "CRITICAL" if z >= float(cfg["critical_z"]) else "WARNING"
                    emit("thermal", severity, z, "temp_mean", value, baseline,
                         f"Car {car} nhiệt độ trung bình tăng ({value:.1f}°C vs nền {baseline.median:.1f}°C, z={z:.2f}, epoch={epoch_id}).")

        if int(trip.get("n_vib_run") or 0) < 2:
            return events
        for metric, unit in (("vib_a_max", "m/s²"), ("vib_v_max", "mm/s")):
            value = trip.get(metric)
            if value is None:
                continue
            cfg = self._metric_config(ctx, metric, {"eps": 0.3, "min_delta": 1.0, "warn_z": 4.0, "critical_z": 6.5, "p99_gate": True})
            baseline = ctx.lookup_vibration_baseline(car, str(epoch_id), direction, floor_from, floor_to, floors_traveled, metric)
            if baseline is None:
                continue
            vibration = float(value)
            z = modified_z_score(vibration, baseline.median, baseline.mad, float(cfg["eps"]))
            p99 = baseline.p99 if baseline.p99 is not None else baseline.median
            above_p99 = not bool(cfg["p99_gate"]) or vibration > p99
            if vibration - baseline.median >= float(cfg["min_delta"]) and above_p99 and z >= float(cfg["warn_z"]):
                severity = "CRITICAL" if z >= float(cfg["critical_z"]) else "WARNING"
                emit("vibration", severity, z, metric, vibration, baseline,
                     f"Car {car} {metric} tăng ({vibration:.2f} vs nền {baseline.median:.2f} {unit}, z={z:.2f}, epoch={epoch_id}).")
        return events

    def evaluate_daily(self, day_stats: DailyStats, ctx: EvaluationContext) -> list[AnomalyEvent]:
        return []
