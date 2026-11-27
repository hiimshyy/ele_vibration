"""Tính toán baseline bền vững (Median/MAD/p95/p99) tách riêng Controller và Mount Epoch."""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Sequence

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
) -> dict[str, BaselineStat]:
    """Học baseline từ các phiên sạch (`is_baseline_eligible == 1`).

    - Kênh `controller`: nhóm theo `(car, route:{dir}:{from}->{to})` và fallback
      `(car, span:{dir}:{floors_traveled})`, KHÔNG gắn `sensor_epoch_id` để không đứt
      mạch khi dời cảm biến rung.
    - Kênh `thermal` và `vibration`: nhóm theo `(car, sensor_epoch_id)` để tách sạch
      dữ liệu giữa các vị trí lắp đặt cảm biến khác nhau.
    """
    now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")

    # bucket_key = (channel, car, regime_key, sensor_epoch_id, metric_name) -> list[float]
    buckets: dict[tuple[str, int, str, str | None, str], list[float]] = defaultdict(list)

    for t in trips:
        if not t.get("is_baseline_eligible"):
            continue
        car = int(t["car"])
        direction = t.get("direction")
        floor_from = t.get("floor_from")
        floor_to = t.get("floor_to")
        floors_traveled = t.get("floors_traveled")

        if direction in ("up", "down"):
            route_key = (
                f"route:{direction}:{floor_from}->{floor_to}"
                if floor_from is not None and floor_to is not None
                else None
            )
            span_key = (
                f"span:{direction}:{floors_traveled}"
                if floors_traveled is not None and floors_traveled >= 1
                else None
            )
            for metric in CONTROLLER_METRICS:
                val = t.get(metric)
                if val is None:
                    continue
                fval = float(val)
                if route_key is not None:
                    buckets[("controller", car, route_key, None, metric)].append(fval)
                if span_key is not None:
                    buckets[("controller", car, span_key, None, metric)].append(fval)

        epoch_id = t.get("sensor_epoch_id")
        if epoch_id:
            ep_regime = f"epoch:{epoch_id}"
            for metric in THERMAL_METRICS:
                val = t.get(metric)
                if val is not None:
                    buckets[("thermal", car, ep_regime, str(epoch_id), metric)].append(float(val))
            if (t.get("n_vib_run") or 0) >= 1:
                for metric in VIBRATION_METRICS:
                    val = t.get(metric)
                    if val is not None:
                        buckets[("vibration", car, ep_regime, str(epoch_id), metric)].append(
                            float(val)
                        )

    out: dict[str, BaselineStat] = {}
    for (channel, car, regime_key, epoch_id, metric), vals in buckets.items():
        if channel == "controller":
            min_n = min_route_samples if regime_key.startswith("route:") else min_span_samples
        else:
            min_n = min_sensor_samples
        if len(vals) < min_n:
            continue
        med, mad, p95, p99 = compute_robust_stats(vals)
        bkey = make_baseline_key(channel, car, regime_key, epoch_id, metric)
        out[bkey] = BaselineStat(
            baseline_key=bkey,
            channel=channel,
            car=car,
            regime_key=regime_key,
            sensor_epoch_id=epoch_id,
            metric_name=metric,
            sample_count=len(vals),
            median=med,
            mad=mad,
            p95=p95,
            p99=p99,
            updated_at=now_utc,
        )
    return out
