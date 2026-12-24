"""Interface mở (BaseDetector) và ngữ cảnh đánh giá dùng chung cho mọi detector."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional, Protocol

from elevator_pdm.features.schema import AnomalyEvent


def make_baseline_key(
    channel: str,
    car: int,
    regime_key: str,
    sensor_epoch_id: Optional[str],
    metric_name: str,
) -> str:
    """Tạo khóa duy nhất cho một bản ghi baseline trong bảng `baselines`."""
    epoch_part = sensor_epoch_id or "-"
    return f"{channel}|car{car}|{regime_key}|{epoch_part}|{metric_name}"


@dataclass(frozen=True)
class BaselineStat:
    """Thống kê nền bền vững (Median/MAD/p95/p99) cho một chỉ số trong một chế độ chạy."""

    baseline_key: str
    channel: str
    car: int
    regime_key: str
    sensor_epoch_id: Optional[str]
    metric_name: str
    sample_count: int
    median: float
    mad: float
    p95: Optional[float]
    p99: Optional[float]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DailyStats:
    """Tập hợp dữ liệu của một cabin trong một ngày phục vụ đánh giá tầng xu hướng."""

    day_local: str
    car: int
    trips: list[dict[str, Any]]
    trip_anomalies: list[AnomalyEvent] = field(default_factory=list)


@dataclass
class EvaluationContext:
    """Ngữ cảnh chia sẻ giữa các detector khi chấm điểm từng chuyến hoặc từng ngày."""

    baselines: dict[str, BaselineStat]
    config: dict[str, Any] = field(default_factory=dict)
    min_route_samples: int = 20
    min_span_samples: int = 5
    min_vibration_route_samples: int = 10
    min_vibration_span_samples: int = 10
    min_sensor_samples: int = 10

    @property
    def thresholds(self) -> dict[str, float]:
        """Tương thích ngược với cấu hình ngưỡng phẳng của các bản trước."""
        raw = self.config.get("thresholds") or {}
        return {k: float(v) for k, v in raw.items() if isinstance(v, (int, float))}

    def threshold(self, group: str, key: str, default: float) -> float:
        """Đọc một ngưỡng phân nhóm, vẫn chấp nhận khóa phẳng của cấu hình cũ."""
        raw = self.config.get("thresholds") or {}
        section = raw.get(group)
        if isinstance(section, dict) and key in section:
            return float(section[key])
        if key in raw and isinstance(raw[key], (int, float)):
            return float(raw[key])
        return float(default)

    def metric_thresholds(
        self, metric_name: str, car: Optional[int] = None
    ) -> dict[str, Any]:
        """Trả về cấu hình detector thống kê của một đặc trưng (hỗ trợ ghi đè `by_car`)."""
        raw = self.config.get("thresholds") or {}
        statistical = raw.get("statistical")
        if isinstance(statistical, dict):
            values = statistical.get(metric_name)
            if isinstance(values, dict):
                merged = dict(values)
                by_car = merged.get("by_car")
                if car is not None and isinstance(by_car, dict):
                    car_override = by_car.get(str(car))
                    if isinstance(car_override, dict):
                        merged.update(car_override)
                return merged
        return {}

    def get_baseline(
        self,
        channel: str,
        car: int,
        regime_key: str,
        metric_name: str,
        sensor_epoch_id: Optional[str] = None,
    ) -> Optional[BaselineStat]:
        key = make_baseline_key(channel, car, regime_key, sensor_epoch_id, metric_name)
        return self.baselines.get(key)

    def lookup_controller_baseline(
        self,
        car: int,
        direction: Optional[str],
        floor_from: Optional[int],
        floor_to: Optional[int],
        floors_traveled: Optional[int],
        metric_name: str,
    ) -> Optional[BaselineStat]:
        """Ưu tiên baseline tuyến chính xác (floor_from -> floor_to), fallback span."""
        if direction not in ("up", "down"):
            return None
        if floor_from is not None and floor_to is not None:
            route_key = f"route:{direction}:{floor_from}->{floor_to}"
            exact = self.get_baseline("controller", car, route_key, metric_name, None)
            if exact is not None and exact.sample_count >= self.min_route_samples:
                return exact
        if floors_traveled is not None and floors_traveled >= 1:
            span_key = f"span:{direction}:{floors_traveled}"
            span = self.get_baseline("controller", car, span_key, metric_name, None)
            allow_span = bool((self.config.get("baseline") or {}).get("allow_span_statistical_alerts", False))
            if allow_span and span is not None and span.sample_count >= self.min_span_samples:
                return span
        return None

    def lookup_vibration_baseline(
        self,
        car: int,
        epoch_id: Optional[str],
        direction: Optional[str],
        floor_from: Optional[int],
        floor_to: Optional[int],
        floors_traveled: Optional[int],
        metric_name: str,
    ) -> Optional[BaselineStat]:
        """Tách nền rung theo epoch, hướng và tuyến, rồi fallback span/epoch."""
        if not epoch_id or direction not in ("up", "down"):
            return None
        epoch = str(epoch_id)
        if floor_from is not None and floor_to is not None:
            route_key = f"vib_route:{direction}:{floor_from}->{floor_to}"
            exact = self.get_baseline("vibration", car, route_key, metric_name, epoch)
            if exact is not None and exact.sample_count >= self.min_vibration_route_samples:
                return exact
        if floors_traveled is not None and floors_traveled >= 1:
            span_key = f"vib_span:{direction}:{floors_traveled}"
            span = self.get_baseline("vibration", car, span_key, metric_name, epoch)
            allow_span = bool((self.config.get("baseline") or {}).get("allow_span_statistical_alerts", False))
            if allow_span and span is not None and span.sample_count >= self.min_vibration_span_samples:
                return span
        fallback = self.get_baseline("vibration", car, f"vib_epoch:{epoch}", metric_name, epoch)
        if fallback is not None and fallback.sample_count >= self.min_sensor_samples:
            return fallback
        return None


class BaseDetector(Protocol):
    """Giao diện chuẩn cho detector (thống kê, quy tắc vật lý hoặc ML/scikit-learn)."""

    name: str
    channel: str

    def evaluate_trip(self, trip: dict[str, Any], ctx: EvaluationContext) -> list[AnomalyEvent]:
        """Đánh giá một chuyến chạy và trả về danh sách sự kiện bất thường (nếu có)."""
        ...

    def evaluate_daily(self, day_stats: DailyStats, ctx: EvaluationContext) -> list[AnomalyEvent]:
        """Đánh giá tổng hợp theo ngày (mặc định có thể trả danh sách rỗng)."""
        ...
