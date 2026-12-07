"""Các kiểu dữ liệu chuẩn (DTO) dùng chung giữa features, store, anomaly và api."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class SensorMountEpoch:
    """Mốc lắp đặt cảm biến vật lý dùng để tách baseline rung/nhiệt."""

    epoch_id: str
    car: int
    sensor_sn: str
    valid_from_local: str
    location: str
    axis_orientation: str = ""
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TripFeature:
    """Bản ghi đặc trưng trích xuất từ một file JSON phiên chạy thang máy."""

    session_key: str
    car: int
    session_id: str
    run_number: Optional[int]
    source_file: str
    day_local: str
    start_ms: int
    end_ms: Optional[int]
    start_local: str
    duration_s: Optional[float]
    direction: Optional[str]
    floor_from: Optional[int]
    floor_to: Optional[int]
    floors_traveled: Optional[int]
    height_from_cm: Optional[int]
    height_to_cm: Optional[int]
    height_delta_cm: Optional[int]
    traffic_flags: int
    incomplete: bool
    is_baseline_eligible: bool
    sensor_epoch_id: Optional[str]
    n_ctrl_run: int
    speed_max: Optional[float]
    speed_p90: Optional[float]
    current_max_abs: Optional[float]
    current_mean_abs: Optional[float]
    current_rms_proxy: Optional[float]
    current_signed_mean: Optional[float]
    voltage_max: Optional[float]
    leveling_ratio: Optional[float]
    current_speed_ratio: Optional[float]
    temp_mean: Optional[float]
    temp_max: Optional[float]
    temp_delta_in_trip: Optional[float]
    n_vib_total: int
    n_vib_run: int
    vib_v_max: Optional[float]
    vib_v_p90: Optional[float]
    vib_a_max: Optional[float]
    vib_a_p90: Optional[float]
    vib_p_max: Optional[float]
    vib_nonzero_ratio: Optional[float]
    start_uncertainty_s: Optional[float]
    stop_uncertainty_s: Optional[float]
    run_counter_delta: Optional[int]
    passenger_count_ext: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnomalyEvent:
    """Sự kiện bất thường phát hiện ở mức chuyến hoặc mức xu hướng ngày."""

    session_key: Optional[str]
    car: int
    detected_at: str
    detector_name: str
    channel: str
    severity: str  # INFO | WARNING | CRITICAL
    score: float
    metric_name: str
    observed_value: Optional[float]
    expected_value: Optional[float]
    message: str
    context: dict[str, Any] = field(default_factory=dict)
    created_at: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DailyHealth:
    """Tổng hợp tình trạng sức khỏe máy kéo theo từng ngày và từng cabin."""

    day_car_key: str
    day_local: str
    car: int
    total_trips: int
    clean_trips: int
    maintenance_trips: int
    fault_trips: int
    anomaly_warn_count: int
    anomaly_crit_count: int
    health_score: Optional[float]
    temp_mean: Optional[float]
    current_drift_z: Optional[float]
    duration_drift_z: Optional[float]
    vib_drift_z: Optional[float]
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class IngestResult:
    """Kết quả một lượt nạp tăng dần từ data/sessions/ vào SQLite."""

    scanned_files: int
    inserted: int
    skipped_existing: int
    failed: int
    elapsed_s: float
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_sensor_config(config_path: str | Path) -> tuple[dict[str, Any], list[SensorMountEpoch]]:
    """Đọc file config/sensors.json và trả về (raw_config, danh sách SensorMountEpoch)."""
    path = Path(config_path)
    if not path.exists():
        return {}, []
    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)
    epochs: list[SensorMountEpoch] = []
    for item in raw.get("sensor_mount_epochs", []):
        epochs.append(
            SensorMountEpoch(
                epoch_id=str(item["epoch_id"]),
                car=int(item["car"]),
                sensor_sn=str(item["sensor_sn"]),
                valid_from_local=str(item["valid_from_local"]),
                location=str(item.get("location", "")),
                axis_orientation=str(item.get("axis_orientation", "")),
                notes=str(item.get("notes", "")),
            )
        )
    return raw, epochs
