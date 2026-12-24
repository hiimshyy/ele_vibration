"""Tầng lưu trữ SQLite (`data/pdm.db`) cho đặc trưng chuyến, baseline và cảnh báo."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.extractor import extract_from_file, resolve_mount_epoch
from elevator_pdm.features.schema import (
    AnomalyEvent,
    DailyHealth,
    IngestResult,
    SensorMountEpoch,
    TripFeature,
)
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

    def reconcile_mount_epochs(self, epochs: Sequence[SensorMountEpoch]) -> int:
        """Cập nhật lại `sensor_epoch_id` theo khoảng thời gian bằng SQL (AC-PERF-01)."""
        if not epochs:
            return 0
        by_car: dict[int, dict[str, str]] = {}
        for ep in epochs:
            by_car.setdefault(int(ep.car), {})[ep.valid_from_local] = ep.epoch_id
        before = self.conn.total_changes
        with self.conn:
            for car, vf_map in sorted(by_car.items()):
                intervals = sorted(vf_map.items(), key=lambda item: item[0])
                earliest = intervals[0][0]
                self.conn.execute(
                    "UPDATE trip_features SET sensor_epoch_id = NULL "
                    "WHERE car = ? AND (start_local = '' OR start_local < ?) "
                    "AND sensor_epoch_id IS NOT NULL",
                    (car, earliest),
                )
                for idx, (vf_start, epoch_id) in enumerate(intervals):
                    if idx + 1 < len(intervals):
                        vf_end = intervals[idx + 1][0]
                        self.conn.execute(
                            "UPDATE trip_features SET sensor_epoch_id = ? "
                            "WHERE car = ? AND start_local >= ? AND start_local < ? "
                            "AND COALESCE(sensor_epoch_id, '') != ?",
                            (epoch_id, car, vf_start, vf_end, epoch_id),
                        )
                    else:
                        self.conn.execute(
                            "UPDATE trip_features SET sensor_epoch_id = ? "
                            "WHERE car = ? AND start_local >= ? "
                            "AND COALESCE(sensor_epoch_id, '') != ?",
                            (epoch_id, car, vf_start, epoch_id),
                        )
        return self.conn.total_changes - before

    # ---- Ingest tăng dần ----

    def existing_session_keys(self) -> set[str]:
        cur = self.conn.execute("SELECT session_key FROM trip_features")
        return {row[0] for row in cur.fetchall()}

    def insert_trip_features(self, features: Sequence[TripFeature]) -> int:
        """Ghi theo lô các `TripFeature` (bỏ qua nếu trùng `session_key`)."""
        if not features:
            return 0
        now = datetime.now(timezone.utc)
        last_ingested = self.conn.execute("SELECT MAX(ingested_at) FROM trip_features").fetchone()[0]
        last_analyzed = self.conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'last_analyze_utc'"
        ).fetchone()
        latest_watermark = max(
            str(last_ingested or ""),
            str(last_analyzed[0] if last_analyzed else ""),
        )
        if latest_watermark and now.isoformat(timespec="microseconds") <= latest_watermark:
            now = datetime.fromisoformat(latest_watermark) + timedelta(microseconds=1)
        now_utc = now.isoformat(timespec="microseconds")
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
        self.reconcile_mount_epochs(epochs)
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

    # ---- Truy vấn & ghi bảng Baseline / Anomalies / DailyHealth (Phase 2) ----

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES (?, ?)",
                (key, value),
            )

    def get_meta(self) -> dict[str, str]:
        cur = self.conn.execute("SELECT key, value FROM schema_meta")
        return {row["key"]: row["value"] for row in cur.fetchall()}

    def list_all_trips(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features ORDER BY start_ms ASC, session_key ASC"
        )
        return [dict(r) for r in cur.fetchall()]

    def list_trips_since(self, watermark: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features WHERE ingested_at > ? ORDER BY start_ms ASC, session_key ASC",
            (watermark,),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_trips_from_day(self, min_day: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features WHERE day_local >= ? ORDER BY start_ms ASC, session_key ASC",
            (min_day,),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_trips_for_car(self, car: int) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features WHERE car = ? ORDER BY start_ms ASC, session_key ASC",
            (car,),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_trips_for_route(
        self,
        car: int,
        direction: str,
        floor_from: int,
        floor_to: int,
    ) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features "
            "WHERE car = ? AND direction = ? AND floor_from = ? AND floor_to = ? "
            "ORDER BY start_ms ASC, session_key ASC",
            (car, direction, floor_from, floor_to),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_trips_for_epoch(self, car: int, sensor_epoch_id: str) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM trip_features "
            "WHERE car = ? AND sensor_epoch_id = ? "
            "ORDER BY start_ms ASC, session_key ASC",
            (car, sensor_epoch_id),
        )
        return [dict(r) for r in cur.fetchall()]

    def list_clean_day_counts(self) -> list[tuple[int, str, int]]:
        cur = self.conn.execute(
            "SELECT car, day_local, COUNT(*) AS n FROM trip_features "
            "WHERE is_baseline_eligible = 1 AND day_local != '' "
            "GROUP BY car, day_local ORDER BY car ASC, day_local ASC"
        )
        return [(int(r["car"]), str(r["day_local"]), int(r["n"])) for r in cur.fetchall()]

    def list_clean_peer_samples_before(
        self, max_day_exclusive: str
    ) -> dict[tuple[int, str], tuple[list[float], list[float]]]:
        """Truy vấn nhẹ 4 cột để dựng median ngày lịch sử cho peer comparison khi nâng cấp DB cũ."""
        cur = self.conn.execute(
            "SELECT car, day_local, current_max_abs, duration_s FROM trip_features "
            "WHERE is_baseline_eligible = 1 AND day_local != '' AND day_local < ?",
            (max_day_exclusive,),
        )
        out: dict[tuple[int, str], tuple[list[float], list[float]]] = {}
        for r in cur.fetchall():
            key = (int(r["car"]), str(r["day_local"]))
            pair = out.get(key)
            if pair is None:
                pair = ([], [])
                out[key] = pair
            if r["current_max_abs"] is not None:
                pair[0].append(float(r["current_max_abs"]))
            if r["duration_s"] is not None:
                pair[1].append(float(r["duration_s"]))
        return out

    def replace_baselines(self, stats: Sequence[Any]) -> int:
        sql = """
        INSERT INTO baselines (
            baseline_key, channel, car, regime_key, sensor_epoch_id,
            metric_name, sample_count, median, mad, p95, p99, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        rows = [
            (
                b.baseline_key,
                b.channel,
                b.car,
                b.regime_key,
                b.sensor_epoch_id,
                b.metric_name,
                b.sample_count,
                b.median,
                b.mad,
                b.p95,
                b.p99,
                b.updated_at,
            )
            for b in stats
        ]
        with self.conn:
            self.conn.execute("DELETE FROM baselines")
            if rows:
                self.conn.executemany(sql, rows)
        return len(rows)

    def count_baselines(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) FROM baselines").fetchone()[0])

    def count_controller_groups(self) -> int:
        """Đếm regime controller riêng biệt, không đếm 5 metric là 5 nhóm."""
        return int(self.conn.execute(
            "SELECT COUNT(DISTINCT car || '|' || regime_key) FROM baselines "
            "WHERE channel = 'controller'"
        ).fetchone()[0])

    def load_baselines(self) -> dict[str, Any]:
        """Đọc baseline đã đóng băng từ SQLite để chấm tăng dần không học lại."""
        from elevator_pdm.anomaly.base import BaselineStat

        rows = self.conn.execute("SELECT * FROM baselines ORDER BY baseline_key").fetchall()
        return {
            str(row["baseline_key"]): BaselineStat(
                baseline_key=str(row["baseline_key"]), channel=str(row["channel"]),
                car=int(row["car"]), regime_key=str(row["regime_key"]),
                sensor_epoch_id=row["sensor_epoch_id"], metric_name=str(row["metric_name"]),
                sample_count=int(row["sample_count"]), median=float(row["median"]),
                mad=float(row["mad"]), p95=row["p95"], p99=row["p99"],
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        }

    def list_anomaly_session_keys(self) -> set[str]:
        """Trả về các chuyến đã có cảnh báo để loại khỏi lượt fit baseline kế tiếp."""
        return {
            str(row[0]) for row in self.conn.execute(
                "SELECT DISTINCT session_key FROM anomalies WHERE session_key IS NOT NULL "
                "AND severity IN ('WARNING', 'CRITICAL')"
            ).fetchall()
        }

    def list_candidate_session_keys(self) -> set[str]:
        """Mọi candidate hit là dữ liệu nghi ngờ, không được đưa vào fit đang học."""
        return {
            str(row[0]) for row in self.conn.execute(
                "SELECT DISTINCT session_key FROM candidate_hits"
            ).fetchall()
        }

    def clear_candidates(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM candidate_hits")
            self.conn.execute("DELETE FROM anomaly_candidates")

    @staticmethod
    def _candidate_detected_at(value: str) -> datetime:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def record_candidate(
        self,
        event: AnomalyEvent,
        required_hits: int,
        window_hours: float,
        min_gap_minutes: float = 0.0,
    ) -> bool:
        """Ghi hit ứng viên trong cửa sổ thời gian; sau confirm mở được episode mới."""
        if not event.session_key:
            return True
        context = event.context or {}
        regime = str(context.get("regime_key") or "")
        epoch = context.get("sensor_epoch_id")
        candidate_key = "|".join((str(event.car), event.detector_name, event.channel,
                                  event.metric_name, regime, str(epoch or "-")))
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        required = max(1, int(required_hits))
        window_s = max(0.0, float(window_hours)) * 3600.0
        min_gap_s = max(0.0, float(min_gap_minutes)) * 60.0
        current_trip = self.conn.execute(
            "SELECT run_number FROM trip_features WHERE session_key = ?", (event.session_key,)
        ).fetchone()
        if current_trip is None:
            raise KeyError(f"Không tìm thấy trip của candidate: {event.session_key}")
        current_run = current_trip["run_number"]
        with self.conn:
            row = self.conn.execute(
                "SELECT first_detected_at, last_detected_at, status FROM anomaly_candidates WHERE candidate_key = ?", (candidate_key,)
            ).fetchone()
            if row is not None:
                last_hit = self.conn.execute(
                    "SELECT h.detected_at, t.run_number FROM candidate_hits h "
                    "JOIN trip_features t ON t.session_key = h.session_key "
                    "WHERE h.candidate_key = ? ORDER BY h.detected_at DESC LIMIT 1",
                    (candidate_key,),
                ).fetchone()
                if last_hit is not None:
                    if current_run is not None and current_run == last_hit["run_number"]:
                        return False
                    gap_s = abs((self._candidate_detected_at(event.detected_at) - self._candidate_detected_at(last_hit["detected_at"])).total_seconds())
                    if gap_s < min_gap_s:
                        return False
            reset = row is not None and str(row["status"]) == "CONFIRMED"
            if row is not None and not reset and window_s > 0.0:
                elapsed = abs((self._candidate_detected_at(event.detected_at) - self._candidate_detected_at(row["first_detected_at"])).total_seconds())
                reset = elapsed > window_s
            if row is None:
                self.conn.execute(
                    "INSERT INTO anomaly_candidates (candidate_key, car, detector_name, channel, "
                    "metric_name, regime_key, sensor_epoch_id, first_session_key, first_detected_at, "
                    "last_session_key, last_detected_at, hit_count, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'PENDING', ?, ?)",
                    (candidate_key, event.car, event.detector_name, event.channel, event.metric_name,
                     regime, epoch, event.session_key, event.detected_at, event.session_key,
                     event.detected_at, now, now),
                )
            elif reset:
                self.conn.execute("DELETE FROM candidate_hits WHERE candidate_key = ?", (candidate_key,))
                self.conn.execute(
                    "UPDATE anomaly_candidates SET first_session_key = ?, first_detected_at = ?, "
                    "last_session_key = ?, last_detected_at = ?, hit_count = 0, status = 'PENDING', "
                    "confirmed_at = NULL, updated_at = ? WHERE candidate_key = ?",
                    (event.session_key, event.detected_at, event.session_key, event.detected_at, now, candidate_key),
                )
            before = self.conn.total_changes
            self.conn.execute(
                "INSERT OR IGNORE INTO candidate_hits(candidate_key, session_key, detected_at) VALUES (?, ?, ?)",
                (candidate_key, event.session_key, event.detected_at),
            )
            if self.conn.total_changes > before:
                self.conn.execute(
                    "UPDATE anomaly_candidates SET hit_count = hit_count + 1, last_session_key = ?, "
                    "last_detected_at = ?, updated_at = ? WHERE candidate_key = ?",
                    (event.session_key, event.detected_at, now, candidate_key),
                )
            current = self.conn.execute(
                "SELECT hit_count, status FROM anomaly_candidates WHERE candidate_key = ?", (candidate_key,)
            ).fetchone()
            if str(current["status"]) == "PENDING" and int(current["hit_count"]) >= required:
                self.conn.execute(
                    "UPDATE anomaly_candidates SET status = 'CONFIRMED', confirmed_at = ?, updated_at = ? "
                    "WHERE candidate_key = ?", (now, now, candidate_key),
                )
                return True
        return False

    def clear_anomalies(self, only_daily: bool = False) -> None:
        with self.conn:
            if only_daily:
                self.conn.execute("DELETE FROM anomalies WHERE session_key IS NULL")
            else:
                self.conn.execute("DELETE FROM anomalies")

    def delete_anomalies_for_sessions(self, session_keys: set[str]) -> None:
        if not session_keys:
            return
        with self.conn:
            self.conn.executemany(
                "DELETE FROM anomalies WHERE session_key = ?",
                [(k,) for k in session_keys],
            )

    def insert_anomalies(self, events: Sequence[AnomalyEvent]) -> int:
        if not events:
            return 0
        sql = """
        INSERT INTO anomalies (
            session_key, car, detected_at, created_at, detector_name, channel,
            severity, score, metric_name, observed_value, expected_value,
            message, context_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        rows = [
            (
                e.session_key, e.car, e.detected_at, e.created_at or now,
                e.detector_name, e.channel, e.severity, e.score, e.metric_name,
                e.observed_value, e.expected_value, e.message,
                json.dumps(e.context, ensure_ascii=False),
            )
            for e in events
        ]
        with self.conn:
            self.conn.executemany(sql, rows)
        return len(rows)

    def load_trip_anomaly_events(self, min_day: Optional[str] = None) -> list[AnomalyEvent]:
        if min_day is not None:
            cur = self.conn.execute(
                "SELECT * FROM anomalies WHERE session_key IS NOT NULL "
                "AND substr(detected_at, 1, 10) >= ? ORDER BY detected_at ASC, id ASC",
                (min_day,),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM anomalies WHERE session_key IS NOT NULL ORDER BY detected_at ASC, id ASC"
            )
        out: list[AnomalyEvent] = []
        for r in cur.fetchall():
            try:
                ctx = json.loads(r["context_json"] or "{}")
            except json.JSONDecodeError:
                ctx = {}
            out.append(
                AnomalyEvent(
                    session_key=r["session_key"],
                    car=int(r["car"]),
                    detected_at=str(r["detected_at"]),
                    detector_name=str(r["detector_name"]),
                    channel=str(r["channel"]),
                    severity=str(r["severity"]),
                    score=float(r["score"]),
                    metric_name=str(r["metric_name"]),
                    observed_value=r["observed_value"],
                    expected_value=r["expected_value"],
                    message=str(r["message"]),
                    context=ctx,
                    created_at=str(r["created_at"]),
                )
            )
        return out

    def count_daily_anomalies(self) -> int:
        return int(
            self.conn.execute("SELECT COUNT(*) FROM anomalies WHERE session_key IS NULL").fetchone()[0]
        )

    def clear_daily_anomalies_from(self, min_day: str) -> None:
        """Xóa cảnh báo ngày từ `min_day` trở đi và `peer_comparison` để cập nhật tăng dần."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM anomalies WHERE session_key IS NULL "
                "AND (substr(detected_at, 1, 10) >= ? OR detector_name = 'peer_comparison')",
                (min_day,),
            )

    def load_daily_health_rows(self) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM daily_health ORDER BY day_local ASC, car ASC"
        )
        out: list[dict[str, Any]] = []
        for r in cur.fetchall():
            item = dict(r)
            try:
                item["summary"] = json.loads(item.pop("summary_json") or "{}")
            except json.JSONDecodeError:
                item["summary"] = {}
            out.append(item)
        return out

    def upsert_daily_health(
        self, records: Sequence[DailyHealth], min_day: Optional[str] = None
    ) -> int:
        sql = """
        INSERT OR REPLACE INTO daily_health (
            day_car_key, day_local, car, total_trips, clean_trips,
            maintenance_trips, fault_trips, anomaly_warn_count, anomaly_crit_count,
            health_score, temp_mean, current_drift_z, duration_drift_z, vib_drift_z,
            summary_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        rows = [
            (
                d.day_car_key,
                d.day_local,
                d.car,
                d.total_trips,
                d.clean_trips,
                d.maintenance_trips,
                d.fault_trips,
                d.anomaly_warn_count,
                d.anomaly_crit_count,
                d.health_score,
                d.temp_mean,
                d.current_drift_z,
                d.duration_drift_z,
                d.vib_drift_z,
                json.dumps(d.summary, ensure_ascii=False),
            )
            for d in records
        ]
        with self.conn:
            if min_day is None:
                self.conn.execute("DELETE FROM daily_health")
            else:
                self.conn.execute("DELETE FROM daily_health WHERE day_local >= ?", (min_day,))
            if rows:
                self.conn.executemany(sql, rows)
        return len(rows)

    def replace_daily_health(self, records: Sequence[DailyHealth]) -> int:
        return self.upsert_daily_health(records, min_day=None)

    def get_anomaly_summary(self) -> dict[str, int]:
        cur = self.conn.execute(
            "SELECT severity, COUNT(*) AS n FROM anomalies GROUP BY severity"
        )
        counts = {"INFO": 0, "WARNING": 0, "CRITICAL": 0}
        for r in cur.fetchall():
            counts[str(r["severity"])] = int(r["n"])
        return counts

    # ---- Vòng phản hồi bảo trì (anomaly_feedback) ----

    def add_feedback(
        self,
        anomaly_id: int,
        label: str,
        note: str = "",
    ) -> dict[str, Any]:
        valid = ("true_positive", "false_positive", "maintenance", "ignored")
        if label not in valid:
            raise ValueError(f"Nhãn phản hồi không hợp lệ: {label} (chấp nhận {valid})")
        row = self.conn.execute(
            "SELECT id, session_key, car, detected_at, detector_name, metric_name "
            "FROM anomalies WHERE id = ?",
            (anomaly_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Không tìm thấy cảnh báo id={anomaly_id}")
        now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO anomaly_feedback ("
                "anomaly_id, session_key, car, detected_at, detector_name, metric_name, "
                "label, note, created_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    anomaly_id,
                    row["session_key"],
                    int(row["car"]),
                    str(row["detected_at"]),
                    str(row["detector_name"]),
                    str(row["metric_name"]),
                    label,
                    note,
                    now_utc,
                ),
            )
            fid = int(cur.lastrowid)
        return {
            "id": fid,
            "anomaly_id": anomaly_id,
            "session_key": row["session_key"],
            "car": int(row["car"]),
            "detected_at": str(row["detected_at"]),
            "detector_name": str(row["detector_name"]),
            "metric_name": str(row["metric_name"]),
            "label": label,
            "note": note,
            "created_at": now_utc,
        }

    def backfill_feedback_metadata(self) -> int:
        """Đồng bộ thông tin định danh logic của các nhãn cũ trước khi xóa/rebuild bảng `anomalies`."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE anomaly_feedback
                   SET session_key = COALESCE(session_key, (SELECT a.session_key FROM anomalies a WHERE a.id = anomaly_feedback.anomaly_id)),
                       car = COALESCE(car, (SELECT a.car FROM anomalies a WHERE a.id = anomaly_feedback.anomaly_id)),
                       detected_at = COALESCE(detected_at, (SELECT a.detected_at FROM anomalies a WHERE a.id = anomaly_feedback.anomaly_id)),
                       detector_name = COALESCE(detector_name, (SELECT a.detector_name FROM anomalies a WHERE a.id = anomaly_feedback.anomaly_id)),
                       metric_name = COALESCE(metric_name, (SELECT a.metric_name FROM anomalies a WHERE a.id = anomaly_feedback.anomaly_id))
                   WHERE anomaly_id IS NOT NULL
                     AND (detected_at IS NULL OR detector_name IS NULL OR metric_name IS NULL OR car IS NULL)"""
            )
            return int(cur.rowcount or 0)

    def relink_feedback(self) -> int:
        """Khớp lại `anomaly_id` trong `anomaly_feedback` sau `analyze --rebuild` (R-M5)."""
        feedback_rows = self.conn.execute(
            "SELECT id, session_key, car, detected_at, detector_name, metric_name "
            "FROM anomaly_feedback ORDER BY id ASC"
        ).fetchall()
        if not feedback_rows:
            return 0
        anomaly_rows = self.conn.execute(
            "SELECT id, session_key, car, detected_at, detector_name, metric_name "
            "FROM anomalies ORDER BY id ASC"
        ).fetchall()
        lookup: dict[tuple[str, Optional[int], Optional[str], Optional[str], Optional[str]], int] = {}
        for a in anomaly_rows:
            key = (
                str(a["session_key"] or ""),
                int(a["car"]) if a["car"] is not None else None,
                a["detected_at"],
                a["detector_name"],
                a["metric_name"],
            )
            lookup.setdefault(key, int(a["id"]))

        updates: list[tuple[Optional[int], int]] = []
        matched = 0
        for fb in feedback_rows:
            key = (
                str(fb["session_key"] or ""),
                int(fb["car"]) if fb["car"] is not None else None,
                fb["detected_at"],
                fb["detector_name"],
                fb["metric_name"],
            )
            new_aid = lookup.get(key)
            if new_aid is not None:
                matched += 1
            updates.append((new_aid, int(fb["id"])))

        with self.conn:
            self.conn.executemany(
                "UPDATE anomaly_feedback SET anomaly_id = ? WHERE id = ?",
                updates,
            )
        return matched

    def list_feedback(
        self,
        anomaly_id: Optional[int] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if anomaly_id is not None:
            cur = self.conn.execute(
                "SELECT * FROM anomaly_feedback WHERE anomaly_id = ? ORDER BY id DESC LIMIT ?",
                (anomaly_id, limit),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM anomaly_feedback ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        return [dict(r) for r in cur.fetchall()]

    def get_feedback_summary(self) -> dict[str, int]:
        cur = self.conn.execute(
            "SELECT label, COUNT(*) AS n FROM anomaly_feedback GROUP BY label"
        )
        out = {"true_positive": 0, "false_positive": 0, "maintenance": 0, "ignored": 0}
        for r in cur.fetchall():
            out[str(r["label"])] = int(r["n"])
        return out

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
        dispersion_threshold: float = 0.10,
    ) -> list[dict[str, Any]]:
        """Tổng hợp tuyến sạch kèm dispersion của baseline dòng theo tuyến."""
        where = "WHERE is_baseline_eligible = 1"
        params: list[Any] = []
        if car is not None:
            where += " AND car = ?"
            params.append(car)
        params.extend([float(dispersion_threshold), limit])
        sql = f"""
        WITH route_rows AS (
            SELECT car, direction, floor_from, floor_to,
                   COUNT(*) AS trip_count,
                   COUNT(DISTINCT day_local) AS clean_trip_days,
                   ROUND(COUNT(*) * 1.0 / NULLIF(COUNT(DISTINCT day_local), 0), 2) AS clean_trips_per_active_day,
                   ROUND(AVG(duration_s), 2) AS avg_duration_s,
                   ROUND(AVG(current_max_abs), 1) AS avg_current_max_abs,
                   MAX(current_max_abs) AS max_current_max_abs,
                   ROUND(AVG(speed_max), 1) AS avg_speed_max
            FROM trip_features {where}
            GROUP BY car, direction, floor_from, floor_to
        )
        SELECT r.*, b.sample_count AS baseline_sample_count,
               b.median AS current_max_abs_median, b.mad AS current_max_abs_mad,
               CASE WHEN b.median IS NULL OR b.median = 0 THEN NULL ELSE ROUND(b.mad / b.median, 4) END AS dispersion_rel,
               CASE WHEN b.sample_count IS NULL OR b.median IS NULL OR b.median = 0 THEN NULL
                    WHEN b.mad / b.median > ? THEN 1 ELSE 0 END AS baseline_phan_tan
        FROM route_rows r
        LEFT JOIN baselines b ON b.channel = 'controller' AND b.car = r.car
          AND b.regime_key = ('route:' || r.direction || ':' || r.floor_from || '->' || r.floor_to)
          AND b.sensor_epoch_id IS NULL AND b.metric_name = 'current_max_abs'
        ORDER BY r.trip_count DESC, r.car ASC, r.direction ASC, r.floor_from ASC, r.floor_to ASC
        LIMIT ?
        """
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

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
        SELECT a.*,
               (SELECT f.label FROM anomaly_feedback f
                WHERE f.anomaly_id = a.id ORDER BY f.id DESC LIMIT 1) AS feedback_label,
               (SELECT f.note FROM anomaly_feedback f
                WHERE f.anomaly_id = a.id ORDER BY f.id DESC LIMIT 1) AS feedback_note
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
