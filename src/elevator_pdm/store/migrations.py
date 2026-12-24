"""SQLite schema và migration tăng dần cho Feature & Anomaly Store."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

SCHEMA_VERSION = 4

DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS sensor_mount_epochs (
        epoch_id TEXT PRIMARY KEY, car INTEGER NOT NULL, sensor_sn TEXT NOT NULL,
        valid_from_local TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
        axis_orientation TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE IF NOT EXISTS trip_features (
        session_key TEXT PRIMARY KEY, car INTEGER NOT NULL, session_id TEXT NOT NULL,
        run_number INTEGER, source_file TEXT NOT NULL, day_local TEXT NOT NULL,
        start_ms INTEGER NOT NULL, end_ms INTEGER, start_local TEXT NOT NULL, duration_s REAL,
        direction TEXT, floor_from INTEGER, floor_to INTEGER, floors_traveled INTEGER,
        height_from_cm INTEGER, height_to_cm INTEGER, height_delta_cm INTEGER,
        traffic_flags INTEGER NOT NULL DEFAULT 0, incomplete INTEGER NOT NULL DEFAULT 0,
        is_baseline_eligible INTEGER NOT NULL DEFAULT 0,
        sensor_epoch_id TEXT REFERENCES sensor_mount_epochs(epoch_id),
        n_ctrl_run INTEGER NOT NULL DEFAULT 0, speed_max REAL, speed_p90 REAL,
        current_max_abs REAL, current_mean_abs REAL, current_rms_proxy REAL,
        current_signed_mean REAL, voltage_max REAL, leveling_ratio REAL, current_speed_ratio REAL,
        temp_mean REAL, temp_max REAL, temp_delta_in_trip REAL,
        n_vib_total INTEGER NOT NULL DEFAULT 0, n_vib_run INTEGER NOT NULL DEFAULT 0,
        vib_v_max REAL, vib_v_p90 REAL, vib_a_max REAL, vib_a_p90 REAL, vib_p_max REAL,
        vib_nonzero_ratio REAL, start_uncertainty_s REAL, stop_uncertainty_s REAL,
        run_counter_delta INTEGER, passenger_count_ext INTEGER, ingested_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS baselines (
        baseline_key TEXT PRIMARY KEY, channel TEXT NOT NULL, car INTEGER NOT NULL,
        regime_key TEXT NOT NULL, sensor_epoch_id TEXT, metric_name TEXT NOT NULL,
        sample_count INTEGER NOT NULL, median REAL NOT NULL, mad REAL NOT NULL,
        p95 REAL, p99 REAL, updated_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS anomalies (
        id INTEGER PRIMARY KEY AUTOINCREMENT, session_key TEXT REFERENCES trip_features(session_key),
        car INTEGER NOT NULL, detected_at TEXT NOT NULL, created_at TEXT NOT NULL,
        detector_name TEXT NOT NULL, channel TEXT NOT NULL, severity TEXT NOT NULL, score REAL NOT NULL,
        metric_name TEXT NOT NULL, observed_value REAL, expected_value REAL,
        message TEXT NOT NULL, context_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS anomaly_candidates (
        candidate_key TEXT PRIMARY KEY, car INTEGER NOT NULL, detector_name TEXT NOT NULL,
        channel TEXT NOT NULL, metric_name TEXT NOT NULL, regime_key TEXT NOT NULL DEFAULT '',
        sensor_epoch_id TEXT, first_session_key TEXT NOT NULL, first_detected_at TEXT NOT NULL,
        last_session_key TEXT NOT NULL, last_detected_at TEXT NOT NULL, hit_count INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('PENDING', 'CONFIRMED')), created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, confirmed_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS candidate_hits (
        candidate_key TEXT NOT NULL REFERENCES anomaly_candidates(candidate_key) ON DELETE CASCADE,
        session_key TEXT NOT NULL REFERENCES trip_features(session_key) ON DELETE CASCADE,
        detected_at TEXT NOT NULL, PRIMARY KEY(candidate_key, session_key)
    )""",
    """CREATE TABLE IF NOT EXISTS daily_health (
        day_car_key TEXT PRIMARY KEY, day_local TEXT NOT NULL, car INTEGER NOT NULL,
        total_trips INTEGER NOT NULL, clean_trips INTEGER NOT NULL, maintenance_trips INTEGER NOT NULL,
        fault_trips INTEGER NOT NULL, anomaly_warn_count INTEGER NOT NULL DEFAULT 0,
        anomaly_crit_count INTEGER NOT NULL DEFAULT 0, health_score REAL, temp_mean REAL,
        current_drift_z REAL, duration_drift_z REAL, vib_drift_z REAL,
        summary_json TEXT NOT NULL DEFAULT '{}'
    )""",
    """CREATE TABLE IF NOT EXISTS anomaly_feedback (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        anomaly_id INTEGER,
        session_key TEXT,
        car INTEGER,
        detected_at TEXT,
        detector_name TEXT,
        metric_name TEXT,
        label TEXT NOT NULL CHECK (label IN ('true_positive', 'false_positive', 'maintenance', 'ignored')),
        note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_trip_car_run ON trip_features(car, run_number)",
    "CREATE INDEX IF NOT EXISTS idx_trip_car_route ON trip_features(car, direction, floor_from, floor_to)",
    "CREATE INDEX IF NOT EXISTS idx_trip_car_day ON trip_features(car, day_local)",
    "CREATE INDEX IF NOT EXISTS idx_trip_start_ms ON trip_features(car, start_ms)",
    "CREATE INDEX IF NOT EXISTS idx_trip_epoch ON trip_features(sensor_epoch_id)",
    "CREATE INDEX IF NOT EXISTS idx_anomalies_car_time ON anomalies(car, detected_at)",
    "CREATE INDEX IF NOT EXISTS idx_anomalies_session ON anomalies(session_key)",
    "CREATE INDEX IF NOT EXISTS idx_candidates_status ON anomaly_candidates(status, car)",
    "CREATE INDEX IF NOT EXISTS idx_daily_health_car_day ON daily_health(car, day_local)",
    "CREATE INDEX IF NOT EXISTS idx_feedback_anomaly ON anomaly_feedback(anomaly_id)",
)


def _column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _migrate_anomaly_feedback(conn: sqlite3.Connection) -> None:
    """Gỡ `ON DELETE CASCADE` khỏi `anomaly_feedback` và thêm cột định danh logic (R-M5)."""
    cols = _column_names(conn, "anomaly_feedback")
    fks = conn.execute("PRAGMA foreign_key_list(anomaly_feedback)").fetchall()
    required_cols = {"session_key", "car", "detected_at", "detector_name", "metric_name"}
    if not fks and required_cols.issubset(cols):
        return
    conn.execute(
        """CREATE TABLE anomaly_feedback_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            anomaly_id INTEGER,
            session_key TEXT,
            car INTEGER,
            detected_at TEXT,
            detector_name TEXT,
            metric_name TEXT,
            label TEXT NOT NULL CHECK (label IN ('true_positive', 'false_positive', 'maintenance', 'ignored')),
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )"""
    )
    if required_cols.issubset(cols):
        conn.execute(
            """INSERT INTO anomaly_feedback_new (
                id, anomaly_id, session_key, car, detected_at, detector_name, metric_name,
                label, note, created_at
            )
            SELECT f.id, f.anomaly_id,
                   COALESCE(f.session_key, a.session_key),
                   COALESCE(f.car, a.car),
                   COALESCE(f.detected_at, a.detected_at),
                   COALESCE(f.detector_name, a.detector_name),
                   COALESCE(f.metric_name, a.metric_name),
                   f.label, f.note, f.created_at
            FROM anomaly_feedback f
            LEFT JOIN anomalies a ON a.id = f.anomaly_id"""
        )
    else:
        conn.execute(
            """INSERT INTO anomaly_feedback_new (
                id, anomaly_id, session_key, car, detected_at, detector_name, metric_name,
                label, note, created_at
            )
            SELECT f.id, f.anomaly_id,
                   a.session_key, a.car, a.detected_at, a.detector_name, a.metric_name,
                   f.label, f.note, f.created_at
            FROM anomaly_feedback f
            LEFT JOIN anomalies a ON a.id = f.anomaly_id"""
        )
    conn.execute("DROP TABLE anomaly_feedback")
    conn.execute("ALTER TABLE anomaly_feedback_new RENAME TO anomaly_feedback")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_feedback_anomaly ON anomaly_feedback(anomaly_id)")


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Cấu hình WAL/FK, tạo schema và nâng cấp DB không phá dữ liệu cũ."""
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    with conn:
        for statement in DDL_STATEMENTS:
            conn.execute(statement)
        _migrate_anomaly_feedback(conn)
        if "created_at" not in _column_names(conn, "anomalies"):
            conn.execute("ALTER TABLE anomalies ADD COLUMN created_at TEXT")
            conn.execute("UPDATE anomalies SET created_at = detected_at WHERE created_at IS NULL")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        conn.execute("UPDATE anomalies SET created_at = ? WHERE created_at IS NULL", (now,))
        conn.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        conn.execute("INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('created_at_utc', ?)", (now,))
    return SCHEMA_VERSION
