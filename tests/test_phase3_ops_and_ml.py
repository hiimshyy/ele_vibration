#!/usr/bin/env python3
"""Unit tests cho Phase 3: feedback, process_lock, archive, HTTP API và Isolation Forest ML."""

import json
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.anomaly.ml_detector import IsolationForestDetector, benchmark_stats_vs_ml
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.api import cli
from elevator_pdm.api.http_server import create_server
from elevator_pdm.api.service import PdmService
from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import AnomalyEvent, SensorMountEpoch, TripFeature
from elevator_pdm.store.archive import archive_old_sessions, process_lock
from elevator_pdm.store.sqlite_store import SqliteStore


def _make_trip_feature(
    idx: int,
    day: str = "2026-11-20",
    current_max_abs: float = 200.0,
    current_mean_abs: float = 135.0,
    duration_s: float = 18.0,
    speed_max: float = 1500.0,
    leveling_ratio: float = 0.1,
    traffic_flags: int = 0,
) -> TripFeature:
    hh = (idx // 60) % 24
    mm = idx % 60
    sid = f"{day}T{hh:02d}-{mm:02d}-00"
    start_local = f"{day}T{hh:02d}:{mm:02d}:00.000"
    return TripFeature(
        session_key=f"car1/{sid}_{idx}_up.json",
        car=1,
        session_id=sid,
        run_number=510000 + idx,
        source_file=f"car1/{sid}_{idx}_up.json",
        day_local=day,
        start_ms=1795100000000 + idx * 10000,
        end_ms=1795100000000 + idx * 10000 + int(duration_s * 1000),
        start_local=start_local,
        duration_s=duration_s,
        direction="up",
        floor_from=1,
        floor_to=5,
        floors_traveled=4,
        height_from_cm=315,
        height_to_cm=1815,
        height_delta_cm=1500,
        traffic_flags=traffic_flags,
        incomplete=False,
        is_baseline_eligible=(traffic_flags == 0),
        sensor_epoch_id="car1_v1",
        n_ctrl_run=8,
        speed_max=speed_max,
        speed_p90=speed_max * 0.95,
        current_max_abs=current_max_abs,
        current_mean_abs=current_mean_abs,
        current_rms_proxy=current_mean_abs * 1.05,
        current_signed_mean=current_mean_abs,
        voltage_max=200.0,
        leveling_ratio=leveling_ratio,
        current_speed_ratio=round(current_max_abs / max(speed_max, 1.0), 5),
        temp_mean=39.5,
        temp_max=39.8,
        temp_delta_in_trip=0.2,
        n_vib_total=8,
        n_vib_run=6,
        vib_v_max=0.3,
        vib_v_p90=0.3,
        vib_a_max=0.4,
        vib_a_p90=0.4,
        vib_p_max=1.5,
        vib_nonzero_ratio=0.8,
        start_uncertainty_s=1.0,
        stop_uncertainty_s=1.2,
        run_counter_delta=1,
    )


class TestPhase3OpsAndML(unittest.TestCase):
    def test_feedback_lifecycle_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pdm.db"
            with SqliteStore(db_path) as store:
                self.assertEqual(store.schema_version, 4)
                store.sync_mount_epochs(
                    [SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")]
                )
                tf = _make_trip_feature(1, traffic_flags=TrafficFlag.FAULT)
                store.insert_trip_features([tf])
                store.insert_anomalies(
                    [
                        AnomalyEvent(
                            session_key=tf.session_key,
                            car=1,
                            detected_at=tf.start_local,
                            detector_name="rule_based",
                            channel="controller",
                            severity="CRITICAL",
                            score=10.0,
                            metric_name="board_fault",
                            observed_value=1024.0,
                            expected_value=0.0,
                            message="Fault test",
                        )
                    ]
                )
                anoms = store.list_anomalies()
                aid = anoms[0]["id"]
                fb = store.add_feedback(aid, "true_positive", "Xác nhận lỗi biến tần")
                self.assertEqual(fb["label"], "true_positive")

                anoms_after = store.list_anomalies()
                self.assertEqual(anoms_after[0]["feedback_label"], "true_positive")
                self.assertEqual(anoms_after[0]["feedback_note"], "Xác nhận lỗi biến tần")
                self.assertEqual(store.get_feedback_summary()["true_positive"], 1)

                with self.assertRaises(ValueError):
                    store.add_feedback(aid, "invalid_label")
                with self.assertRaises(KeyError):
                    store.add_feedback(999999, "false_positive")

    def test_feedback_survives_rebuild_and_relinks_bidirectional(self):
        """R-M5: nhãn feedback không bị xóa khi `--rebuild` và khớp lại 2 chiều."""
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pdm.db"
            # 1) Kiểm tra nâng cấp từ DB v3 cũ có ON DELETE CASCADE
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE sensor_mount_epochs (
                    epoch_id TEXT PRIMARY KEY, car INTEGER NOT NULL, sensor_sn TEXT NOT NULL,
                    valid_from_local TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
                    axis_orientation TEXT NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE trip_features (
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
                );
                CREATE TABLE baselines (
                    baseline_key TEXT PRIMARY KEY, channel TEXT NOT NULL, car INTEGER NOT NULL,
                    regime_key TEXT NOT NULL, sensor_epoch_id TEXT, metric_name TEXT NOT NULL,
                    sample_count INTEGER NOT NULL, median REAL NOT NULL, mad REAL NOT NULL,
                    p95 REAL, p99 REAL, updated_at TEXT NOT NULL
                );
                CREATE TABLE anomalies (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, session_key TEXT REFERENCES trip_features(session_key),
                    car INTEGER NOT NULL, detected_at TEXT NOT NULL, created_at TEXT NOT NULL,
                    detector_name TEXT NOT NULL, channel TEXT NOT NULL, severity TEXT NOT NULL, score REAL NOT NULL,
                    metric_name TEXT NOT NULL, observed_value REAL, expected_value REAL,
                    message TEXT NOT NULL, context_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE anomaly_candidates (
                    candidate_key TEXT PRIMARY KEY, car INTEGER NOT NULL, detector_name TEXT NOT NULL,
                    channel TEXT NOT NULL, metric_name TEXT NOT NULL, regime_key TEXT NOT NULL DEFAULT '',
                    sensor_epoch_id TEXT, first_session_key TEXT NOT NULL, first_detected_at TEXT NOT NULL,
                    last_session_key TEXT NOT NULL, last_detected_at TEXT NOT NULL, hit_count INTEGER NOT NULL,
                    status TEXT NOT NULL CHECK (status IN ('PENDING', 'CONFIRMED')), created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL, confirmed_at TEXT
                );
                CREATE TABLE candidate_hits (
                    candidate_key TEXT NOT NULL REFERENCES anomaly_candidates(candidate_key) ON DELETE CASCADE,
                    session_key TEXT NOT NULL REFERENCES trip_features(session_key) ON DELETE CASCADE,
                    detected_at TEXT NOT NULL, PRIMARY KEY(candidate_key, session_key)
                );
                CREATE TABLE daily_health (
                    day_car_key TEXT PRIMARY KEY, day_local TEXT NOT NULL, car INTEGER NOT NULL,
                    total_trips INTEGER NOT NULL, clean_trips INTEGER NOT NULL, maintenance_trips INTEGER NOT NULL,
                    fault_trips INTEGER NOT NULL, anomaly_warn_count INTEGER NOT NULL DEFAULT 0,
                    anomaly_crit_count INTEGER NOT NULL DEFAULT 0, health_score REAL, temp_mean REAL,
                    current_drift_z REAL, duration_drift_z REAL, vib_drift_z REAL,
                    summary_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE anomaly_feedback (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    anomaly_id INTEGER NOT NULL REFERENCES anomalies(id) ON DELETE CASCADE,
                    label TEXT NOT NULL CHECK (label IN ('true_positive', 'false_positive', 'maintenance', 'ignored')),
                    note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
                );
                """
            )
            conn.close()

            with SqliteStore(db_path) as store:
                self.assertEqual(store.schema_version, 4)
                self.assertEqual(store.conn.execute("PRAGMA foreign_key_list(anomaly_feedback)").fetchall(), [])

                store.sync_mount_epochs(
                    [SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")]
                )
                normal = [_make_trip_feature(i) for i in range(22)]
                bad = _make_trip_feature(99, current_max_abs=450.0, current_mean_abs=300.0)
                store.insert_trip_features(normal + [bad])

                cfg_low = {
                    "thresholds": {
                        "statistical": {
                            "current_max_abs": {
                                "eps": 8.0,
                                "min_delta": 50.0,
                                "warn_z": 3.0,
                                "critical_z": 4.0,
                                "p99_gate": True,
                            }
                        }
                    }
                }
                engine = AnomalyEngine(detectors=[RuleBasedDetector(), StatisticalDetector()])
                engine.run(store, config=cfg_low, rebuild=True)

                anoms = store.list_anomalies()
                target = next(a for a in anoms if a["metric_name"] == "current_max_abs")
                old_id = target["id"]
                store.add_feedback(old_id, "maintenance", "Kiểm tra bảo trì biến tần")

                # Chiều 1: --rebuild tạo anomaly id mới -> feedback vẫn còn và tự khớp lại
                engine.run(store, config=cfg_low, rebuild=True)
                anoms_rebuilt = store.list_anomalies()
                rebuilt_target = next(a for a in anoms_rebuilt if a["metric_name"] == "current_max_abs")
                self.assertNotEqual(rebuilt_target["id"], old_id)
                self.assertEqual(rebuilt_target["feedback_label"], "maintenance")
                self.assertEqual(rebuilt_target["feedback_note"], "Kiểm tra bảo trì biến tần")
                self.assertEqual(store.list_feedback()[0]["anomaly_id"], rebuilt_target["id"])

                # Chiều 2: --rebuild với ngưỡng cao hơn làm anomaly biến mất -> feedback vẫn được giữ (unlinked),
                # sau đó --rebuild lại với ngưỡng cũ -> feedback tự khớp lại với anomaly mới!
                cfg_high = {
                    "thresholds": {
                        "statistical": {
                            "current_max_abs": {
                                "eps": 8.0,
                                "min_delta": 500.0,
                                "warn_z": 3.0,
                                "critical_z": 4.0,
                            }
                        }
                    }
                }
                engine.run(store, config=cfg_high, rebuild=True)
                self.assertFalse(any(a["metric_name"] == "current_max_abs" for a in store.list_anomalies()))
                fb_unlinked = store.list_feedback()
                self.assertEqual(len(fb_unlinked), 1)
                self.assertIsNone(fb_unlinked[0]["anomaly_id"])
                self.assertEqual(fb_unlinked[0]["label"], "maintenance")

                engine.run(store, config=cfg_low, rebuild=True)
                anoms_restored = store.list_anomalies()
                restored_target = next(a for a in anoms_restored if a["metric_name"] == "current_max_abs")
                self.assertEqual(restored_target["feedback_label"], "maintenance")
                self.assertEqual(store.list_feedback()[0]["anomaly_id"], restored_target["id"])

    def test_process_lock_nonblocking_contends(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lock_file = Path(tmpdir) / ".pdm.lock"
            with process_lock(lock_file, blocking=False):
                with self.assertRaises(RuntimeError):
                    with process_lock(lock_file, blocking=False):
                        pass

    def test_archive_only_indexed_files_and_respects_dry_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sess_dir = root / "sessions" / "car1"
            sess_dir.mkdir(parents=True)
            arch_dir = root / "archives"
            db_path = root / "pdm.db"

            f_old_1 = sess_dir / "2026-10-05T10-00-00_up.json"
            f_old_2 = sess_dir / "2026-10-10T10-00-00_up.json"
            f_old_unindexed = sess_dir / "2026-10-12T10-00-00_up.json"
            f_new = sess_dir / "2026-11-20T10-00-00_up.json"
            for fp in (f_old_1, f_old_2, f_old_unindexed, f_new):
                fp.write_text('{"ok": true}', encoding="utf-8")

            with SqliteStore(db_path) as store:
                store.sync_mount_epochs(
                    [SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")]
                )
                t1 = _make_trip_feature(1, day="2026-10-05")
                t1.session_key = f"car1/{f_old_1.name}"
                t2 = _make_trip_feature(2, day="2026-10-10")
                t2.session_key = f"car1/{f_old_2.name}"
                store.insert_trip_features([t1, t2])

                # Dry run không tạo file nén và không xóa gì
                r_dry = archive_old_sessions(
                    root / "sessions", store, before_day="2026-11-01", archive_dir=arch_dir, dry_run=True
                )
                self.assertEqual(r_dry.eligible_files, 2)
                self.assertEqual(r_dry.skipped_unindexed, 1)
                self.assertFalse(arch_dir.exists())

                # Execute với delete_originals=True: chỉ nén & xóa đúng 2 file đã ingest
                r_exec = archive_old_sessions(
                    root / "sessions",
                    store,
                    before_day="2026-11-01",
                    archive_dir=arch_dir,
                    dry_run=False,
                    delete_originals=True,
                )
                self.assertEqual(r_exec.deleted_files, 2)
                self.assertEqual(len(r_exec.archives_created), 1)
                self.assertFalse(f_old_1.exists())
                self.assertFalse(f_old_2.exists())
                self.assertTrue(f_old_unindexed.exists())  # Chưa ingest -> không bao giờ xóa
                self.assertTrue(f_new.exists())

                with tarfile.open(r_exec.archives_created[0], "r:gz") as tf:
                    names = sorted(tf.getnames())
                self.assertEqual(names, [f"car1/{f_old_1.name}", f"car1/{f_old_2.name}"])

    def test_read_only_http_server_endpoints(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "pdm.db"
            cfg_path = root / "sensors.json"
            cfg_path.write_text('{"sensor_mount_epochs": []}', encoding="utf-8")

            with SqliteStore(db_path) as store:
                store.sync_mount_epochs(
                    [SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")]
                )
                t1 = _make_trip_feature(1)
                store.insert_trip_features([t1])
                AnomalyEngine().run(store, rebuild=True)

            svc = PdmService(db_path=db_path, config_path=cfg_path)
            srv = create_server(svc, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                for ep in ("/health", "/status", "/daily-health", "/anomalies", "/routes"):
                    with urlopen(base + ep, timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        json.loads(resp.read().decode("utf-8"))

                with urlopen(f"{base}/trips/{t1.session_key}", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    detail = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(detail["trip"]["session_key"], t1.session_key)

                with self.assertRaises(HTTPError) as ctx:
                    urlopen(f"{base}/trips/car1/khong-ton-tai.json", timeout=5)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_isolation_forest_detector_and_ab_benchmark(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pdm.db"
            with SqliteStore(db_path) as store:
                store.sync_mount_epochs(
                    [SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")]
                )
                # 120 chuyến bình thường + 2 chuyến lệch đa biến rõ rệt
                trips = [
                    _make_trip_feature(
                        i,
                        current_max_abs=198.0 + (i % 5),
                        current_mean_abs=134.0 + (i % 4),
                        duration_s=17.8 + (i % 3) * 0.2,
                        speed_max=1500.0 + (i % 4),
                        leveling_ratio=0.10 + (i % 2) * 0.02,
                    )
                    for i in range(120)
                ]
                outlier1 = _make_trip_feature(
                    200,
                    current_max_abs=360.0,
                    current_mean_abs=240.0,
                    duration_s=28.0,
                    speed_max=1000.0,
                    leveling_ratio=0.55,
                )
                outlier2 = _make_trip_feature(
                    201,
                    current_max_abs=245.0,
                    current_mean_abs=180.0,
                    duration_s=23.5,
                    speed_max=1200.0,
                    leveling_ratio=0.60,
                )
                store.insert_trip_features(trips + [outlier1, outlier2])

                engine = AnomalyEngine(
                    detectors=[
                        RuleBasedDetector(),
                        StatisticalDetector(),
                        IsolationForestDetector(contamination=0.02, min_train_samples=50),
                    ]
                )
                res = engine.run(store, rebuild=True)
                self.assertGreaterEqual(res.trip_anomalies, 2)
                ml_anoms = [
                    a for a in store.list_anomalies() if a["detector_name"] == "isolation_forest"
                ]
                flagged_keys = {a["session_key"] for a in ml_anoms}
                self.assertIn(outlier1.session_key, flagged_keys)

                report = benchmark_stats_vs_ml(store, contamination=0.02)
                self.assertEqual(report["isolation_forest"]["models_trained"], 1)
                self.assertGreaterEqual(report["comparison"]["both_flagged"], 1)

    def test_cli_accepts_db_and_config_before_or_after_subcommand(self):
        ap = cli.build_parser()
        a1 = ap.parse_args(
            ["--db", "/tmp/a.db", "--config", "/tmp/c.json", "run", "--sessions-dir", "/tmp/s"]
        )
        self.assertEqual(a1.db, "/tmp/a.db")
        self.assertEqual(a1.config, "/tmp/c.json")
        self.assertEqual(a1.sessions_dir, "/tmp/s")

        a2 = ap.parse_args(
            ["run", "--sessions-dir", "/tmp/s", "--db", "/tmp/b.db", "--config", "/tmp/d.json"]
        )
        self.assertEqual(a2.db, "/tmp/b.db")
        self.assertEqual(a2.config, "/tmp/d.json")
        self.assertEqual(a2.sessions_dir, "/tmp/s")


if __name__ == "__main__":
    unittest.main()
