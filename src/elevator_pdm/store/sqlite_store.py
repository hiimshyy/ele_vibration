"""Tầng lưu trữ SQLite (`data/pdm.db`) cho đặc trưng chuyến, baseline và cảnh báo."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.extractor import extract_from_file
from elevator_pdm.features.schema import IngestResult, SensorMountEpoch, TripFeature
from elevator_pdm.store.migrations import apply_migrations

TRIP_INSERT_SQL = """
INSERT OR IGNORE INTO trip_features (
    session_key, car, session_id, run_number, source_file, day_local,
    start_ms, end_ms, start_local, duration_s, direction,
    floor_from, floor_to, floors_traveled,
    height_from_cm, height_to_cm, height_delta_cm,
    traffic_flags, incomplete, is_baseline_eligible, sensor_epoch_id,
    n_ctrl_run, speed_max, speed_p90,
    current_max_abs, current_mean_abs, current_rms_proxy, current_signed_mean,
    voltage_max, leveling_ratio, current_speed_ratio,
    temp_mean, temp_max, temp_delta_in_trip,
    n_vib_total, n_vib_run,
    vib_v_max, vib_v_p90, vib_a_max, vib_a_p90, vib_p_max, vib_nonzero_ratio,
    start_uncertainty_s, stop_uncertainty_s, run_counter_delta,
    passenger_count_ext, ingested_at
) VALUES (
    ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?,
    ?, ?, ?,
    ?, ?, ?,
    ?, ?, ?, ?,
    ?, ?, ?,
    ?, ?, ?, ?,
    ?, ?, ?,
    ?, ?, ?,
    ?, ?,
    ?, ?, ?, ?, ?, ?,
    ?, ?, ?,
    ?, ?
)
"""


def _trip_to_row(tf: TripFeature, ingested_at: str) -> tuple[Any, ...]:
    return (
        tf.session_key,
        tf.car,
        tf.session_id,
        tf.run_number,
        tf.source_file,
        tf.day_local,
        tf.start_ms,
        tf.end_ms,
        tf.start_local,
        tf.duration_s,
        tf.direction,
        tf.floor_from,
        tf.floor_to,
        tf.floors_traveled,
        tf.height_from_cm,
        tf.height_to_cm,
        tf.height_delta_cm,
        tf.traffic_flags,
        int(tf.incomplete),
        int(tf.is_baseline_eligible),
        tf.sensor_epoch_id,
        tf.n_ctrl_run,
        tf.speed_max,
        tf.speed_p90,
        tf.current_max_abs,
        tf.current_mean_abs,
        tf.current_rms_proxy,
        tf.current_signed_mean,
        tf.voltage_max,
        tf.leveling_ratio,
        tf.current_speed_ratio,
        tf.temp_mean,
        tf.temp_max,
        tf.temp_delta_in_trip,
        tf.n_vib_total,
        tf.n_vib_run,
        tf.vib_v_max,
        tf.vib_v_p90,
        tf.vib_a_max,
        tf.vib_a_p90,
        tf.vib_p_max,
        tf.vib_nonzero_ratio,
        tf.start_uncertainty_s,
        tf.stop_uncertainty_s,
        tf.run_counter_delta,
        tf.passenger_count_ext,
        ingested_at,
    )


class SqliteStore:
    """Quản lý kết nối SQLite và các thao tác nạp/truy vấn đặc trưng PdM."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.schema_version = apply_migrations(self.conn)

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None

    def __enter__(self) -> SqliteStore:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---- Sensor mount epochs ----

    def sync_mount_epochs(self, epochs: Sequence[SensorMountEpoch]) -> int:
        """Đồng bộ danh sách mốc lắp đặt cảm biến từ `config/sensors.json` vào DB."""
        if not epochs:
            return 0
        sql = """
        INSERT INTO sensor_mount_epochs (
            epoch_id, car, sensor_sn, valid_from_local, location, axis_orientation, notes
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(epoch_id) DO UPDATE SET
            car = excluded.car,
            sensor_sn = excluded.sensor_sn,
            valid_from_local = excluded.valid_from_local,
            location = excluded.location,
            axis_orientation = excluded.axis_orientation,
            notes = excluded.notes
        """
        rows = [
            (
                ep.epoch_id,
                ep.car,
                ep.sensor_sn,
                ep.valid_from_local,
                ep.location,
                ep.axis_orientation,
                ep.notes,
            )
            for ep in epochs
        ]
        with self.conn:
            self.conn.executemany(sql, rows)
        return len(rows)

    def list_mount_epochs(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM sensor_mount_epochs ORDER BY car ASC, valid_from_local ASC"
        )
        return [dict(r) for r in cur.fetchall()]

    # ---- Ingest tăng dần ----

    def existing_session_keys(self) -> set[str]:
        cur = self.conn.execute("SELECT session_key FROM trip_features")
        return {row[0] for row in cur.fetchall()}

    def insert_trip_features(self, features: Sequence[TripFeature]) -> int:
        """Ghi theo lô các `TripFeature` (bỏ qua nếu trùng `session_key`)."""
        if not features:
            return 0
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rows = [_trip_to_row(tf, now_utc) for tf in features]
        before = self.conn.total_changes
        with self.conn:
            self.conn.executemany(TRIP_INSERT_SQL, rows)
        return self.conn.total_changes - before

    def ingest_sessions_dir(
        self,
        sessions_dir: str | Path,
        epochs: Sequence[SensorMountEpoch] = (),
        min_ctrl_run_samples: int = 2,
        batch_size: int = 500,
    ) -> IngestResult:
        """Quét `data/sessions/car<N>/*.json` và chỉ nạp các phiên mới chưa có trong DB."""
        started = time.monotonic()
        root = Path(sessions_dir)
        self.sync_mount_epochs(epochs)
        known = self.existing_session_keys()

        scanned = 0
        inserted = 0
        skipped = 0
        failed = 0
        errors: list[str] = []
        batch: list[TripFeature] = []

        if root.exists():
            car_dirs = sorted(
                p for p in root.iterdir() if p.is_dir() and p.name.startswith("car")
            )
            for car_dir in car_dirs:
                for file_path in sorted(car_dir.iterdir()):
                    name = file_path.name
                    if name.startswith(".") or not name.endswith(".json"):
                        continue
                    scanned += 1
                    session_key = f"{car_dir.name}/{name}"
                    if session_key in known:
                        skipped += 1
                        continue
                    try:
                        tf = extract_from_file(
                            file_path=file_path,
                            session_key=session_key,
                            epochs=epochs,
                            min_ctrl_run_samples=min_ctrl_run_samples,
                        )
                        batch.append(tf)
                        known.add(session_key)
                    except (OSError, json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
                        failed += 1
                        if len(errors) < 50:
                            errors.append(f"{session_key}: {exc}")
                        continue

                    if len(batch) >= batch_size:
                        inserted += self.insert_trip_features(batch)
                        batch.clear()

        if batch:
            inserted += self.insert_trip_features(batch)
            batch.clear()

        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('last_ingest_utc', ?)",
                (now_utc,),
            )

        return IngestResult(
            scanned_files=scanned,
            inserted=inserted,
            skipped_existing=skipped,
            failed=failed,
            elapsed_s=round(time.monotonic() - started, 3),
            errors=errors,
        )

    # ---- Truy vấn cho Service / API ----

    def get_meta(self) -> dict[str, str]:
        cur = self.conn.execute("SELECT key, value FROM schema_meta")
        return {row["key"]: row["value"] for row in cur.fetchall()}

    def get_car_overview(self) -> list[dict[str, Any]]:
        sql = """
        SELECT
            car,
            COUNT(*) AS total_trips,
            SUM(is_baseline_eligible) AS clean_trips,
            SUM(incomplete) AS incomplete_trips,
            SUM(CASE WHEN (traffic_flags & ?) != 0 THEN 1 ELSE 0 END) AS maintenance_trips,
            SUM(CASE WHEN (traffic_flags & ?) != 0 THEN 1 ELSE 0 END) AS fault_trips,
            SUM(CASE WHEN (traffic_flags & ?) != 0 THEN 1 ELSE 0 END) AS fire_trips,
            MIN(start_local) AS first_trip_local,
            MAX(start_local) AS last_trip_local,
            MIN(run_number) AS min_run_number,
            MAX(run_number) AS max_run_number,
            ROUND(AVG(CASE WHEN is_baseline_eligible = 1 THEN current_max_abs END), 2) AS avg_clean_current_max,
            ROUND(AVG(CASE WHEN temp_mean IS NOT NULL THEN temp_mean END), 2) AS avg_temp_c
        FROM trip_features
        GROUP BY car
        ORDER BY car ASC
        """
        cur = self.conn.execute(
            sql,
            (TrafficFlag.MAINTENANCE, TrafficFlag.FAULT, TrafficFlag.FIRE),
        )
        return [dict(r) for r in cur.fetchall()]

    def get_route_summary(
        self,
        car: Optional[int] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        where = "WHERE is_baseline_eligible = 1"
        params: list[Any] = []
        if car is not None:
            where += " AND car = ?"
            params.append(car)
        params.append(limit)
        sql = f"""
        SELECT
            car,
            direction,
            floor_from,
            floor_to,
            COUNT(*) AS trip_count,
            ROUND(AVG(duration_s), 2) AS avg_duration_s,
            ROUND(AVG(current_max_abs), 1) AS avg_current_max_abs,
            MAX(current_max_abs) AS max_current_max_abs,
            ROUND(AVG(speed_max), 1) AS avg_speed_max
        FROM trip_features
        {where}
        GROUP BY car, direction, floor_from, floor_to
        ORDER BY trip_count DESC
        LIMIT ?
        """
        cur = self.conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def get_trip(self, session_key: str) -> Optional[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features WHERE session_key = ?", (session_key,)
        )
        row = cur.fetchone()
        return dict(row) if row is not None else None

    def get_trips_by_run_number(self, car: int, run_number: int) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features WHERE car = ? AND run_number = ? ORDER BY start_ms ASC",
            (car, run_number),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_anomalies(
        self,
        car: Optional[int] = None,
        since_ms: Optional[int] = None,
        min_severity: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if car is not None:
            clauses.append("a.car = ?")
            params.append(car)
        if since_ms is not None:
            clauses.append("COALESCE(t.start_ms, 0) >= ?")
            params.append(since_ms)
        if min_severity:
            sev = min_severity.upper()
            if sev == "CRITICAL":
                clauses.append("a.severity = 'CRITICAL'")
            elif sev == "WARNING":
                clauses.append("a.severity IN ('WARNING', 'CRITICAL')")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        sql = f"""
        SELECT a.*
        FROM anomalies a
        LEFT JOIN trip_features t ON t.session_key = a.session_key
        {where}
        ORDER BY a.detected_at DESC, a.id DESC
        LIMIT ?
        """
        cur = self.conn.execute(sql, params)
        out: list[dict[str, Any]] = []
        for r in cur.fetchall():
            item = dict(r)
            try:
                item["context"] = json.loads(item.pop("context_json") or "{}")
            except json.JSONDecodeError:
                item["context"] = {}
            out.append(item)
        return out

    def get_daily_health(
        self,
        car: Optional[int] = None,
        days: int = 14,
    ) -> list[dict[str, Any]]:
        where = "WHERE car = ?" if car is not None else ""
        params: list[Any] = [car] if car is not None else []
        params.append(days)
        sql = f"""
        SELECT * FROM daily_health
        {where}
        ORDER BY day_local DESC, car ASC
        LIMIT ?
        """
        cur = self.conn.execute(sql, params)
        out: list[dict[str, Any]] = []
        for r in cur.fetchall():
            item = dict(r)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            out.append(item)
        return out
