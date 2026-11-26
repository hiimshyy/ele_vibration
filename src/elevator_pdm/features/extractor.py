"""Trích xuất đặc trưng chuyến chạy (TripFeature) từ file JSON phiên thang máy.

Quy tắc:
- Các chỉ số rung (vận tốc, gia tốc, độ dời) chỉ tính trên các mẫu có `phase == "run"`.
- Nhiệt độ tính trên toàn bộ mẫu rung có mặt trong phiên (nhiệt biến thiên chậm).
- Điều kiện học baseline (`is_baseline_eligible`) tự động loại bỏ các phiên incomplete,
  MAINTENANCE, FAULT, FIRE, OVERLOAD và REGISTER_GAP.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Optional, Sequence

from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import SensorMountEpoch, TripFeature

BASELINE_EXCLUDE_FLAGS = (
    TrafficFlag.REGISTER_GAP
    | TrafficFlag.MAINTENANCE
    | TrafficFlag.FAULT
    | TrafficFlag.FIRE
    | TrafficFlag.OVERLOAD
)


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _percentile(values: Sequence[float], q: float) -> Optional[float]:
    """Tính phân vị nội suy tuyến tính trên danh sách số thực (0.0 <= q <= 1.0)."""
    n = len(values)
    if n == 0:
        return None
    ordered = sorted(values)
    if n == 1:
        return round(ordered[0], 4)
    pos = q * (n - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return round(ordered[lo], 4)
    val = ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)
    return round(val, 4)


def _axis_peak(sample: dict[str, Any], keys: tuple[str, str, str]) -> Optional[float]:
    vals = []
    for k in keys:
        v = _to_float(sample.get(k))
        if v is not None:
            vals.append(abs(v))
    return max(vals) if vals else None


def resolve_mount_epoch(
    car: int,
    start_local: Optional[str],
    epochs: Sequence[SensorMountEpoch],
) -> Optional[str]:
    """Chọn epoch_id mới nhất của `car` có `valid_from_local <= start_local`."""
    if not start_local or not epochs:
        return None
    matched = [
        ep
        for ep in epochs
        if ep.car == car and ep.valid_from_local <= start_local
    ]
    if not matched:
        return None
    matched.sort(key=lambda ep: ep.valid_from_local)
    return matched[-1].epoch_id


def extract_trip_feature(
    session: dict[str, Any],
    session_key: str,
    source_file: str,
    epochs: Sequence[SensorMountEpoch] = (),
    min_ctrl_run_samples: int = 2,
) -> TripFeature:
    """Chuyển đổi một dict phiên JSON thành `TripFeature`."""
    car = int(session["car"])
    session_id = str(session.get("session_id") or "")
    start_local = str(session.get("start_local") or session_id)
    day_local = start_local[:10] if len(start_local) >= 10 else ""
    start_ms = _to_int(session.get("start_ms")) or 0
    end_ms = _to_int(session.get("end_ms"))
    duration_s = _to_float(session.get("duration_s"))
    direction = session.get("direction")
    if direction is not None:
        direction = str(direction)

    floor_from = _to_int(session.get("floor_from"))
    floor_to = _to_int(session.get("floor_to"))
    floors_traveled = (
        abs(floor_to - floor_from)
        if floor_from is not None and floor_to is not None
        else None
    )

    height_from_cm = _to_int(session.get("height_from_cm"))
    height_to_cm = _to_int(session.get("height_to_cm"))
    height_delta_cm = (
        height_to_cm - height_from_cm
        if height_from_cm is not None and height_to_cm is not None
        else None
    )

    traffic_flags = _to_int(session.get("traffic_flags")) or 0
    incomplete = bool(session.get("incomplete", False))
    run_number = _to_int(session.get("run_number"))
    run_counter_delta = _to_int(session.get("run_counter_delta"))
    start_uncertainty_s = _to_float(session.get("start_uncertainty_s"))
    stop_uncertainty_s = _to_float(session.get("stop_uncertainty_s"))

    # ---- Đặc trưng Controller ----
    ctrl_samples = session.get("controller") or []
    running_ctrl = [c for c in ctrl_samples if isinstance(c, dict) and c.get("running")]
    n_ctrl_run = _to_int(session.get("n_ctrl_run"))
    if n_ctrl_run is None:
        n_ctrl_run = len(running_ctrl)

    run_speeds = [
        v for c in running_ctrl if (v := _to_float(c.get("speed_mm_s"))) is not None
    ]
    speed_max = _to_float(session.get("speed_max_mm_s"))
    if speed_max is None and run_speeds:
        speed_max = max(run_speeds)
    speed_p90 = _percentile(run_speeds, 0.90)

    run_currents = [
        v for c in running_ctrl if (v := _to_float(c.get("current_raw"))) is not None
    ]
    abs_currents = [abs(v) for v in run_currents]
    current_max_abs = _to_float(session.get("current_max_abs"))
    if current_max_abs is None and abs_currents:
        current_max_abs = max(abs_currents)
    current_mean_abs = (
        round(sum(abs_currents) / len(abs_currents), 4) if abs_currents else None
    )
    current_rms_proxy = (
        round(math.sqrt(sum(v * v for v in run_currents) / len(run_currents)), 4)
        if run_currents
        else None
    )
    current_signed_mean = (
        round(sum(run_currents) / len(run_currents), 4) if run_currents else None
    )

    voltage_max = _to_float(session.get("voltage_max"))
    if ctrl_samples:
        leveling_hits = sum(
            1 for c in ctrl_samples if isinstance(c, dict) and c.get("leveling")
        )
        leveling_ratio: Optional[float] = round(leveling_hits / len(ctrl_samples), 4)
    else:
        leveling_ratio = None

    current_speed_ratio = (
        round(current_max_abs / speed_max, 6)
        if current_max_abs is not None and speed_max is not None and speed_max > 0
        else None
    )

    # ---- Đặc trưng Nhiệt độ & Rung ES-VS-01 ----
    vib_samples = [v for v in (session.get("vibration") or []) if isinstance(v, dict)]
    n_vib_total = len(vib_samples)

    temps = [
        t for v in vib_samples if (t := _to_float(v.get("temp"))) is not None
    ]
    temp_mean = round(sum(temps) / len(temps), 3) if temps else None
    temp_max = round(max(temps), 3) if temps else None
    temp_delta_in_trip = round(temps[-1] - temps[0], 3) if temps else None

    run_vibs = [v for v in vib_samples if v.get("phase") == "run"]
    n_vib_run = len(run_vibs)
    v_peaks: list[float] = []
    a_peaks: list[float] = []
    p_peaks: list[float] = []
    nonzero_hits = 0

    for v in run_vibs:
        vp = _axis_peak(v, ("vx", "vy", "vz"))
        ap = _axis_peak(v, ("ax", "ay", "az"))
        pp = _axis_peak(v, ("px", "py", "pz"))
        if vp is not None:
            v_peaks.append(vp)
        if ap is not None:
            a_peaks.append(ap)
        if pp is not None:
            p_peaks.append(pp)
        if (vp is not None and vp > 0) or (ap is not None and ap > 0) or (pp is not None and pp > 0):
            nonzero_hits += 1

    vib_v_max = round(max(v_peaks), 4) if v_peaks else None
    vib_v_p90 = _percentile(v_peaks, 0.90)
    vib_a_max = round(max(a_peaks), 4) if a_peaks else None
    vib_a_p90 = _percentile(a_peaks, 0.90)
    vib_p_max = round(max(p_peaks), 4) if p_peaks else None
    vib_nonzero_ratio = round(nonzero_hits / n_vib_run, 4) if n_vib_run > 0 else None

    sensor_epoch_id = resolve_mount_epoch(car, start_local, epochs)

    is_baseline_eligible = (
        (not incomplete)
        and direction in ("up", "down")
        and floors_traveled is not None
        and floors_traveled >= 1
        and n_ctrl_run >= min_ctrl_run_samples
        and (traffic_flags & BASELINE_EXCLUDE_FLAGS) == 0
    )

    return TripFeature(
        session_key=session_key,
        car=car,
        session_id=session_id,
        run_number=run_number,
        source_file=source_file,
        day_local=day_local,
        start_ms=start_ms,
        end_ms=end_ms,
        start_local=start_local,
        duration_s=duration_s,
        direction=direction,
        floor_from=floor_from,
        floor_to=floor_to,
        floors_traveled=floors_traveled,
        height_from_cm=height_from_cm,
        height_to_cm=height_to_cm,
        height_delta_cm=height_delta_cm,
        traffic_flags=traffic_flags,
        incomplete=incomplete,
        is_baseline_eligible=is_baseline_eligible,
        sensor_epoch_id=sensor_epoch_id,
        n_ctrl_run=n_ctrl_run,
        speed_max=speed_max,
        speed_p90=speed_p90,
        current_max_abs=current_max_abs,
        current_mean_abs=current_mean_abs,
        current_rms_proxy=current_rms_proxy,
        current_signed_mean=current_signed_mean,
        voltage_max=voltage_max,
        leveling_ratio=leveling_ratio,
        current_speed_ratio=current_speed_ratio,
        temp_mean=temp_mean,
        temp_max=temp_max,
        temp_delta_in_trip=temp_delta_in_trip,
        n_vib_total=n_vib_total,
        n_vib_run=n_vib_run,
        vib_v_max=vib_v_max,
        vib_v_p90=vib_v_p90,
        vib_a_max=vib_a_max,
        vib_a_p90=vib_a_p90,
        vib_p_max=vib_p_max,
        vib_nonzero_ratio=vib_nonzero_ratio,
        start_uncertainty_s=start_uncertainty_s,
        stop_uncertainty_s=stop_uncertainty_s,
        run_counter_delta=run_counter_delta,
        passenger_count_ext=None,
    )


def extract_from_file(
    file_path: str | Path,
    session_key: str,
    epochs: Sequence[SensorMountEpoch] = (),
    min_ctrl_run_samples: int = 2,
) -> TripFeature:
    """Đọc một file JSON phiên chạy từ đĩa và trích xuất `TripFeature`."""
    path = Path(file_path)
    with path.open("r", encoding="utf-8") as f:
        session = json.load(f)
    return extract_trip_feature(
        session=session,
        session_key=session_key,
        source_file=str(path),
        epochs=epochs,
        min_ctrl_run_samples=min_ctrl_run_samples,
    )
