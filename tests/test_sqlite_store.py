#!/usr/bin/env python3
"""Unit tests cho SqliteStore, PdmService và CLI `elevator-pdm`."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from elevator_pdm.anomaly.base import BaselineStat, make_baseline_key
from elevator_pdm.api import cli
from elevator_pdm.api.service import PdmService
from elevator_pdm.features.schema import SensorMountEpoch
from elevator_pdm.store.sqlite_store import SqliteStore


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _make_trip(car: int, sid: str, run_number: int, floor_from: int, floor_to: int, curr: int = 180):
    return {
        "session_id": sid,
        "car": car,
        "direction": "up" if floor_to > floor_from else "down",
        "start_ms": 1795179600000 + run_number * 1000,
        "end_ms": 1795179615000 + run_number * 1000,
        "start_local": f"{sid[:10]}T{sid[11:].replace('-', ':')}.000",
        "end_local": f"{sid[:10]}T{sid[11:].replace('-', ':')}.500",
        "duration_s": 15.0,
        "start_uncertainty_s": 1.0,
        "stop_uncertainty_s": 1.5,
        "n_ctrl_run": 4,
        "speed_max_mm_s": 1500,
        "current_max_abs": curr,
        "voltage_max": 200,
        "floor_from": floor_from,
        "floor_to": floor_to,
        "height_from_cm": floor_from * 350,
        "height_to_cm": floor_to * 350,
        "run_number": run_number,
        "run_counter_delta": 1,
        "traffic_flags": 0,
        "incomplete": False,
        "vibration": (
            [{"phase": "run", "temp": 39.2, "vx": 0.2, "vy": 0.1, "vz": 0.0, "ax": 0.4, "ay": 0.2, "az": 0.1, "px": 1.2, "py": 0.5, "pz": 0.0}]
            if car == 1
            else []
        ),
        "controller": [
            {"running": True, "speed_mm_s": 1200, "current_raw": curr - 20, "leveling": False},
            {"running": True, "speed_mm_s": 1500, "current_raw": curr, "leveling": False},
            {"running": False, "speed_mm_s": 0, "current_raw": 0, "leveling": True},
        ],
    }


class TestSqliteStoreAndService(unittest.TestCase):
    def test_migrations_enable_wal_and_create_tables(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "pdm.db"
            with SqliteStore(db_path) as store:
                mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode.lower(), "wal")
                tables = {
                    row[0]
                    for row in store.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for expected in (
                    "schema_meta",
                    "sensor_mount_epochs",
                    "trip_features",
                    "baselines",
                    "anomalies",
                    "daily_health",
                ):
                    self.assertIn(expected, tables)

    def test_incremental_ingest_idempotent_and_resilient(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sessions_dir = root / "sessions"
            db_path = root / "pdm.db"

            _write_json(
                sessions_dir / "car1" / "2026-11-20T10-00-00_up.json",
                _make_trip(1, "2026-11-20T10-00-00", 515001, 1, 5, curr=210),
            )
            _write_json(
                sessions_dir / "car2" / "2026-11-20T10-01-00_down.json",
                _make_trip(2, "2026-11-20T10-01-00", 120001, 6, 1, curr=120),
            )
            # File tạm atomic đang ghi dở phải bị bỏ qua hoàn toàn
            (sessions_dir / "car1" / ".tmp_inflight.json").write_text("{", encoding="utf-8")
            # File JSON lỗi phải được ghi nhận failed nhưng không làm sập cả đợt ingest
            (sessions_dir / "car1" / "2026-11-20T10-02-00_up.json").write_text(
                "{corrupted", encoding="utf-8"
            )

            epochs = [
                SensorMountEpoch(
                    epoch_id="car1_v1",
                    car=1,
                    sensor_sn="VS01",
                    valid_from_local="1970-01-01T00:00:00",
                    location="Hộp đầu nối",
                )
            ]

            with SqliteStore(db_path) as store:
                r1 = store.ingest_sessions_dir(sessions_dir, epochs=epochs)
                self.assertEqual(r1.scanned_files, 3)
                self.assertEqual(r1.inserted, 2)
                self.assertEqual(r1.skipped_existing, 0)
                self.assertEqual(r1.failed, 1)

                # Chạy lại lần 2: idempotent, không chèn trùng
                r2 = store.ingest_sessions_dir(sessions_dir, epochs=epochs)
                self.assertEqual(r2.inserted, 0)
                self.assertEqual(r2.skipped_existing, 2)
                self.assertEqual(r2.failed, 1)

                # Thêm 1 phiên mới -> chỉ nạp đúng 1 phiên mới
                _write_json(
                    sessions_dir / "car1" / "2026-11-20T10-05-00_up.json",
                    _make_trip(1, "2026-11-20T10-05-00", 515002, 1, 5, curr=220),
                )
                r3 = store.ingest_sessions_dir(sessions_dir, epochs=epochs)
                self.assertEqual(r3.inserted, 1)
                self.assertEqual(r3.skipped_existing, 2)

                # Tra cứu theo khóa (car, run_number) cho join face_recog_app
                found = store.get_trips_by_run_number(1, 515002)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["sensor_epoch_id"], "car1_v1")

                # Thêm mốc lắp đặt mới sau khi đã ingest -> phải tự động gán lại đúng epoch cho phiên sau mốc
                epochs_v2 = [
                    *epochs,
                    SensorMountEpoch(
                        epoch_id="car1_v2",
                        car=1,
                        sensor_sn="VS01",
                        valid_from_local="2026-11-20T10:03:00",
                        location="Cổ trụ gối ổ bi",
                    ),
                ]
                store.ingest_sessions_dir(sessions_dir, epochs=epochs_v2)
                self.assertEqual(
                    store.get_trips_by_run_number(1, 515001)[0]["sensor_epoch_id"],
                    "car1_v1",
                )
                self.assertEqual(
                    store.get_trips_by_run_number(1, 515002)[0]["sensor_epoch_id"],
                    "car1_v2",
                )

    def test_route_summary_includes_dispersion_and_clean_trips_per_day(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sessions = root / "sessions"
            db_path = root / "pdm.db"
            for index in range(20):
                day = "2026-11-20" if index < 10 else "2026-11-21"
                sid = f"{day}T10-{index:02d}-00"
                _write_json(sessions / "car1" / f"{sid}_up.json", _make_trip(1, sid, 520000 + index, 1, 5, curr=200 + index % 3))
            with SqliteStore(db_path) as store:
                store.ingest_sessions_dir(sessions)
                key = make_baseline_key("controller", 1, "route:up:1->5", None, "current_max_abs")
                store.replace_baselines([BaselineStat(key, "controller", 1, "route:up:1->5", None, "current_max_abs", 20, 200.0, 25.0, 230.0, 240.0, "2026-12-07T00:00:00+00:00")])
                route = store.get_route_summary(dispersion_threshold=0.10)[0]
                self.assertEqual(route["clean_trip_days"], 2)
                self.assertEqual(route["clean_trips_per_active_day"], 10.0)
                self.assertEqual(route["dispersion_rel"], 0.125)
                self.assertEqual(route["baseline_phan_tan"], 1)

    def test_service_and_cli_json_outputs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            sessions_dir = root / "sessions"
            db_path = root / "pdm.db"
            cfg_path = root / "sensors.json"
            _write_json(
                cfg_path,
                {
                    "sensor_mount_epochs": [
                        {
                            "epoch_id": "car1_v1",
                            "car": 1,
                            "sensor_sn": "VS01",
                            "valid_from_local": "1970-01-01T00:00:00",
                            "location": "Vỏ máy",
                        }
                    ]
                },
            )
            _write_json(
                sessions_dir / "car1" / "2026-11-20T10-00-00_up.json",
                _make_trip(1, "2026-11-20T10-00-00", 515001, 1, 5, curr=210),
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(
                    [
                        "--db", str(db_path),
                        "--config", str(cfg_path),
                        "ingest",
                        "--sessions-dir", str(sessions_dir),
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            ing = json.loads(buf.getvalue())
            self.assertEqual(ing["inserted"], 1)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["--db", str(db_path), "--config", str(cfg_path), "status", "--json"])
            self.assertEqual(rc2, 0)
            st = json.loads(buf2.getvalue())
            self.assertEqual(len(st["cars"]), 1)
            self.assertEqual(st["cars"][0]["car"], 1)
            self.assertEqual(st["cars"][0]["clean_trips"], 1)
            self.assertIn("routes", st)
            self.assertIn("dispersion_rel", st["routes"][0])
            self.assertIsNone(st["routes"][0]["baseline_phan_tan"])

            svc = PdmService(db_path=db_path, config_path=cfg_path)
            detail = svc.get_trip_detail("car1/2026-11-20T10-00-00_up.json")
            self.assertIsNotNone(detail)
            self.assertEqual(detail["trip"]["run_number"], 515001)
            self.assertEqual(detail["anomalies"], [])


if __name__ == "__main__":
    unittest.main()
