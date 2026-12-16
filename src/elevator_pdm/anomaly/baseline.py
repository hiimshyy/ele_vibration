"""Học baseline median/MAD theo chế độ chạy của từng cabin."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from elevator_pdm.anomaly.base import BaselineStat, make_baseline_key

CONTROLLER_METRICS = (
    "duration_s",
    "current_max_abs",
    "current_mean_abs",
    "current_rms_proxy",
    "speed_max",
)
THERMAL_METRICS = ("temp_mean", "temp_max")
VIBRATION_METRICS = ("vib_v_max", "vib_a_max", "vib_p_max", "vib_nonzero_ratio")


def _percentile_sorted(ordered: Sequence[float], q: float) -> float:
    n = len(ordered)
    if n == 1:
        return ordered[0]
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def compute_robust_stats(values: Sequence[float]) -> tuple[float, float, float, float]:
    """Trả về (median, mad, p95, p99) từ chuỗi số thực không rỗng."""
    ordered = sorted(float(v) for v in values)
    med = _percentile_sorted(ordered, 0.50)
    abs_devs = sorted(abs(v - med) for v in ordered)
    mad = _percentile_sorted(abs_devs, 0.50)
    p95 = _percentile_sorted(ordered, 0.95)
    p99 = _percentile_sorted(ordered, 0.99)
    return round(med, 4), round(mad, 4), round(p95, 4), round(p99, 4)


def fit_baselines(
    trips: Sequence[dict[str, Any]],
    min_route_samples: int = 20,
    min_span_samples: int = 5,
    min_sensor_samples: int = 10,
    min_vibration_route_samples: int | None = None,
    min_vibration_span_samples: int | None = None,
    excluded_session_keys: Iterable[str] = (),
) -> dict[str, BaselineStat]:
    """Học baseline từ chuyến sạch, loại các chuyến đã bị phát hiện bất thường.

    Controller dùng `(car, direction, route)` rồi fallback span. Rung dùng thêm
    `sensor_epoch_id`, sau đó cùng tách theo hướng/tuyến để không trộn chế độ chạy.
    Fallback cuối `vib_epoch` chỉ dùng khi route/span chưa đủ mẫu.
    """
    now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    excluded = {str(key) for key in excluded_session_keys}
    min_vib_route = min_vibration_route_samples or min_sensor_samples
    min_vib_span = min_vibration_span_samples or min_sensor_samples
    buckets: dict[tuple[str, int, str, str | None, str], list[float]] = defaultdict(list)

    for trip in trips:
        if not trip.get("is_baseline_eligible") or str(trip.get("session_key")) in excluded:
            continue
        car = int(trip["car"])
        direction = trip.get("direction")
        floor_from = trip.get("floor_from")
        floor_to = trip.get("floor_to")
        floors_traveled = trip.get("floors_traveled")

        route_key = span_key = None
        if direction in ("up", "down"):
            if floor_from is not None and floor_to is not None:
                route_key = f"route:{direction}:{floor_from}->{floor_to}"
            if floors_traveled is not None and int(floors_traveled) >= 1:
                span_key = f"span:{direction}:{floors_traveled}"
            for metric in CONTROLLER_METRICS:
                value = trip.get(metric)
                if value is None:
                    continue
                numeric_value = float(value)
                if metric == "duration_s":
                    numeric_value = max(0.0, numeric_value - float(trip.get("stop_uncertainty_s") or 0.0))
                if route_key:
                    buckets[("controller", car, route_key, None, metric)].append(numeric_value)
                if span_key:
                    buckets[("controller", car, span_key, None, metric)].append(numeric_value)

        epoch_id = trip.get("sensor_epoch_id")
        if not epoch_id:
            continue
        epoch = str(epoch_id)
        ep_regime = f"epoch:{epoch}"
        for metric in THERMAL_METRICS:
            value = trip.get(metric)
            if value is not None:
                buckets[("thermal", car, ep_regime, epoch, metric)].append(float(value))

        if int(trip.get("n_vib_run") or 0) < 2 or direction not in ("up", "down"):
            continue
        vib_route = f"vib_route:{direction}:{floor_from}->{floor_to}" if floor_from is not None and floor_to is not None else None
        vib_span = f"vib_span:{direction}:{floors_traveled}" if floors_traveled is not None and int(floors_traveled) >= 1 else None
        for metric in VIBRATION_METRICS:
            value = trip.get(metric)
            if value is None:
                continue
            if vib_route:
                buckets[("vibration", car, vib_route, epoch, metric)].append(float(value))
            if vib_span:
                buckets[("vibration", car, vib_span, epoch, metric)].append(float(value))
            buckets[("vibration", car, f"vib_epoch:{epoch}", epoch, metric)].append(float(value))

    out: dict[str, BaselineStat] = {}
    for (channel, car, regime_key, epoch_id, metric), values in buckets.items():
        if channel == "controller":
            minimum = min_route_samples if regime_key.startswith("route:") else min_span_samples
        elif channel == "vibration":
            if regime_key.startswith("vib_route:"):
                minimum = min_vib_route
            elif regime_key.startswith("vib_span:"):
                minimum = min_vib_span
            else:
                minimum = min_sensor_samples
        else:
            minimum = min_sensor_samples
        if len(values) < minimum:
            continue
        median, mad, p95, p99 = compute_robust_stats(values)
        key = make_baseline_key(channel, car, regime_key, epoch_id, metric)
        out[key] = BaselineStat(
            baseline_key=key,
            channel=channel,
            car=car,
            regime_key=regime_key,
            sensor_epoch_id=epoch_id,
            metric_name=metric,
            sample_count=len(values),
            median=median,
            mad=mad,
            p95=p95,
            p99=p99,
            updated_at=now_utc,
        )
    return out
