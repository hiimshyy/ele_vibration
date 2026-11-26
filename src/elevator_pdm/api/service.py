"""Tầng dịch vụ truy vấn trung lập (JSON DTO) tách rời giao thức tích hợp ngoài."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from elevator_pdm.features.schema import IngestResult, load_sensor_config
from elevator_pdm.store.sqlite_store import SqliteStore


class PdmService:
    """Facade đọc/ghi trên `data/pdm.db`, dùng chung cho CLI, HTTP API hoặc Webhook."""

    def __init__(
        self,
        db_path: str | Path = "data/pdm.db",
        config_path: str | Path = "config/sensors.json",
    ):
        self.db_path = Path(db_path)
        self.config_path = Path(config_path)

    def ingest(self, sessions_dir: str | Path = "data/sessions") -> IngestResult:
        raw_cfg, epochs = load_sensor_config(self.config_path)
        min_ctrl = int(raw_cfg.get("baseline", {}).get("min_ctrl_run_samples", 2))
        with SqliteStore(self.db_path) as store:
            return store.ingest_sessions_dir(
                sessions_dir=sessions_dir,
                epochs=epochs,
                min_ctrl_run_samples=min_ctrl,
            )

    def get_system_status(self) -> dict[str, Any]:
        with SqliteStore(self.db_path) as store:
            return {
                "db_path": str(self.db_path),
                "meta": store.get_meta(),
                "sensor_mount_epochs": store.list_mount_epochs(),
                "cars": store.get_car_overview(),
            }

    def get_route_summary(
        self,
        car: Optional[int] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        with SqliteStore(self.db_path) as store:
            return store.get_route_summary(car=car, limit=limit)

    def get_trip_detail(self, session_key: str) -> Optional[dict[str, Any]]:
        with SqliteStore(self.db_path) as store:
            trip = store.get_trip(session_key)
            if trip is None:
                return None
            anomalies = [
                a
                for a in store.list_anomalies(car=trip["car"], limit=500)
                if a.get("session_key") == session_key
            ]
            return {"trip": trip, "anomalies": anomalies}

    def list_anomalies(
        self,
        car: Optional[int] = None,
        since_ms: Optional[int] = None,
        min_severity: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with SqliteStore(self.db_path) as store:
            return store.list_anomalies(
                car=car,
                since_ms=since_ms,
                min_severity=min_severity,
                limit=limit,
            )

    def get_daily_health(
        self,
        car: Optional[int] = None,
        days: int = 14,
    ) -> list[dict[str, Any]]:
        with SqliteStore(self.db_path) as store:
            return store.get_daily_health(car=car, days=days)
