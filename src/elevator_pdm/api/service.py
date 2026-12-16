"""Tầng dịch vụ truy vấn trung lập (JSON DTO) tách rời giao thức tích hợp ngoài."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional, Sequence

from elevator_pdm.anomaly.base import BaseDetector
from elevator_pdm.anomaly.engine import AnalysisResult, AnomalyEngine
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import IngestResult, load_sensor_config
from elevator_pdm.store.archive import ArchiveResult, archive_old_sessions, process_lock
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

    @property
    def lock_path(self) -> Path:
        return self.db_path.parent / ".pdm.lock"

    def _build_detectors(
        self,
        detectors: Optional[Sequence[BaseDetector]],
        with_ml: bool,
    ) -> Optional[list[BaseDetector]]:
        if detectors is not None:
            return list(detectors)
        if not with_ml:
            return None
        from elevator_pdm.anomaly.ml_detector import IsolationForestDetector

        return [RuleBasedDetector(), StatisticalDetector(), IsolationForestDetector()]

    def ingest(self, sessions_dir: str | Path = "data/sessions") -> IngestResult:
        raw_cfg, epochs = load_sensor_config(self.config_path)
        min_ctrl = int(raw_cfg.get("baseline", {}).get("min_ctrl_run_samples", 2))
        with process_lock(self.lock_path):
            with SqliteStore(self.db_path) as store:
                return store.ingest_sessions_dir(
                    sessions_dir=sessions_dir,
                    epochs=epochs,
                    min_ctrl_run_samples=min_ctrl,
                )

    def analyze(
        self,
        rebuild: bool = False,
        detectors: Optional[Sequence[BaseDetector]] = None,
        with_ml: bool = False,
    ) -> AnalysisResult:
        raw_cfg, epochs = load_sensor_config(self.config_path)
        det_list = self._build_detectors(detectors, with_ml=with_ml)
        engine = AnomalyEngine(detectors=det_list)
        with process_lock(self.lock_path):
            with SqliteStore(self.db_path) as store:
                if epochs:
                    store.sync_mount_epochs(epochs)
                    store.reconcile_mount_epochs(epochs)
                return engine.run(store=store, config=raw_cfg, rebuild=rebuild)

    def run_cycle(
        self,
        sessions_dir: str | Path = "data/sessions",
        rebuild: bool = False,
        with_ml: bool = False,
    ) -> dict[str, Any]:
        """Chạy trọn gói một chu kỳ: ingest tăng dần -> phát hiện bất thường & sức khỏe ngày."""
        raw_cfg, epochs = load_sensor_config(self.config_path)
        min_ctrl = int(raw_cfg.get("baseline", {}).get("min_ctrl_run_samples", 2))
        det_list = self._build_detectors(None, with_ml=with_ml)
        engine = AnomalyEngine(detectors=det_list)
        with process_lock(self.lock_path):
            with SqliteStore(self.db_path) as store:
                ing = store.ingest_sessions_dir(
                    sessions_dir=sessions_dir,
                    epochs=epochs,
                    min_ctrl_run_samples=min_ctrl,
                )
                ana = engine.run(store=store, config=raw_cfg, rebuild=rebuild)
        return {"ingest": ing.to_dict(), "analysis": ana.to_dict()}

    def benchmark_ml(self, contamination: float = 0.01) -> dict[str, Any]:
        """Khảo sát A/B chỉ-đọc giữa StatisticalDetector và IsolationForestDetector."""
        from elevator_pdm.anomaly.ml_detector import benchmark_stats_vs_ml

        raw_cfg, _epochs = load_sensor_config(self.config_path)
        with SqliteStore(self.db_path) as store:
            return benchmark_stats_vs_ml(store=store, config=raw_cfg, contamination=contamination)

    def add_feedback(self, anomaly_id: int, label: str, note: str = "") -> dict[str, Any]:
        with process_lock(self.lock_path):
            with SqliteStore(self.db_path) as store:
                return store.add_feedback(anomaly_id=anomaly_id, label=label, note=note)

    def list_feedback(
        self,
        anomaly_id: Optional[int] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with SqliteStore(self.db_path) as store:
            return store.list_feedback(anomaly_id=anomaly_id, limit=limit)

    def archive(
        self,
        sessions_dir: str | Path,
        before_day: str,
        archive_dir: str | Path = "data/archives",
        dry_run: bool = True,
        delete_originals: bool = False,
    ) -> ArchiveResult:
        with process_lock(self.lock_path):
            with SqliteStore(self.db_path) as store:
                return archive_old_sessions(
                    sessions_dir=sessions_dir,
                    store=store,
                    before_day=before_day,
                    archive_dir=archive_dir,
                    dry_run=dry_run,
                    delete_originals=delete_originals,
                )

    def _current_dispersion_threshold(self) -> float:
        raw_cfg, _epochs = load_sensor_config(self.config_path)
        return float((raw_cfg.get("baseline") or {}).get("current_max_abs_dispersion_rel_threshold", 0.10))

    def get_system_status(self) -> dict[str, Any]:
        with SqliteStore(self.db_path) as store:
            cars = store.get_car_overview()
            latest_health: dict[int, dict[str, Any]] = {}
            for row in store.get_daily_health(days=100):
                car = int(row["car"])
                if car not in latest_health:
                    latest_health[car] = {
                        "day_local": row["day_local"],
                        "health_score": row["health_score"],
                        "anomaly_warn_count": row["anomaly_warn_count"],
                        "anomaly_crit_count": row["anomaly_crit_count"],
                    }
            for c in cars:
                c["latest_health"] = latest_health.get(int(c["car"]))
            return {
                "db_path": str(self.db_path),
                "meta": store.get_meta(),
                "baselines_count": store.count_baselines(),
                "anomaly_counts": store.get_anomaly_summary(),
                "feedback_counts": store.get_feedback_summary(),
                "sensor_mount_epochs": store.list_mount_epochs(),
                "cars": cars,
                "routes": store.get_route_summary(
                    limit=10,
                    dispersion_threshold=self._current_dispersion_threshold(),
                ),
            }

    def get_route_summary(
        self,
        car: Optional[int] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        threshold = self._current_dispersion_threshold()
        with SqliteStore(self.db_path) as store:
            return store.get_route_summary(
                car=car, limit=limit, dispersion_threshold=threshold
            )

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
