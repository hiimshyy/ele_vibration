#!/usr/bin/env python3
"""Unit tests cho tầng trích xuất đặc trưng (features/extractor.py & schema.py)."""

import math
import unittest

from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.extractor import extract_trip_feature, resolve_mount_epoch
from elevator_pdm.features.schema import SensorMountEpoch


def _sample_session(**overrides):
    base = {
        "session_id": "2026-11-20T20-00-36",
        "car": 1,
        "direction": "up",
        "start_ms": 1795179636912,
        "end_ms": 1795179648422,
        "start_local": "2026-11-20T20:00:36.912",
        "end_local": "2026-11-20T20:00:48.422",
        "duration_s": 11.51,
        "start_uncertainty_s": 1.2,
        "stop_uncertainty_s": 1.8,
        "n_ctrl_run": 3,
        "speed_max_mm_s": 1500,
        "current_max_abs": 200,
        "voltage_max": 210,
        "floor_from": 1,
        "floor_to": 5,
        "height_from_cm": 315,
        "height_to_cm": 1815,
        "run_number": 515124,
        "run_counter_delta": 1,
        "traffic_flags": 0,
        "incomplete": False,
        "vibration": [
            # pre & post cố tình đặt giá trị rung lớn để đảm bảo extractor chỉ lấy phase == "run"
            {"phase": "pre", "temp": 39.0, "vx": 9.9, "vy": 0.0, "vz": 0.0, "ax": 9.9, "ay": 0.0, "az": 0.0, "px": 50.0, "py": 0.0, "pz": 0.0},
            {"phase": "run", "temp": 39.5, "vx": 0.2, "vy": 0.4, "vz": 0.1, "ax": 0.5, "ay": 0.3, "az": 0.1, "px": 1.0, "py": 2.0, "pz": 0.5},
            {"phase": "run", "temp": 40.0, "vx": 0.0, "vy": 0.0, "vz": 0.0, "ax": 0.0, "ay": 0.0, "az": 0.0, "px": 0.0, "py": 0.0, "pz": 0.0},
            {"phase": "stop_window", "temp": 40.2, "vx": 8.8, "vy": 0.0, "vz": 0.0, "ax": 8.8, "ay": 0.0, "az": 0.0, "px": 40.0, "py": 0.0, "pz": 0.0},
            {"phase": "post", "temp": 40.5, "vx": 7.7, "vy": 0.0, "vz": 0.0, "ax": 7.7, "ay": 0.0, "az": 0.0, "px": 30.0, "py": 0.0, "pz": 0.0},
        ],
        "controller": [
            {"running": True, "speed_mm_s": 500, "current_raw": 100, "leveling": False},
            {"running": True, "speed_mm_s": 1500, "current_raw": 200, "leveling": False},
            {"running": True, "speed_mm_s": 1000, "current_raw": -100, "leveling": False},
            {"running": False, "speed_mm_s": 0, "current_raw": 0, "leveling": True},
        ],
    }
    base.update(overrides)
    return base


class TestFeatureExtractor(unittest.TestCase):
    def setUp(self):
        self.epochs = [
            SensorMountEpoch(
                epoch_id="car1_junction_v1",
                car=1,
                sensor_sn="VS01",
                valid_from_local="1970-01-01T00:00:00",
                location="Hộp đầu nối",
            ),
            SensorMountEpoch(
                epoch_id="car1_bearing_v2",
                car=1,
                sensor_sn="VS01",
                valid_from_local="2026-12-01T00:00:00",
                location="Thân máy kéo gần ổ bi",
            ),
        ]

    def test_extract_car1_with_phases_and_math(self):
        tf = extract_trip_feature(
            _sample_session(),
            session_key="car1/2026-11-20T20-00-36_up.json",
            source_file="data/sessions/car1/2026-11-20T20-00-36_up.json",
            epochs=self.epochs,
        )
        self.assertEqual(tf.car, 1)
        self.assertEqual(tf.day_local, "2026-11-20")
        self.assertEqual(tf.floors_traveled, 4)
        self.assertEqual(tf.height_delta_cm, 1500)
        self.assertEqual(tf.sensor_epoch_id, "car1_junction_v1")
        self.assertTrue(tf.is_baseline_eligible)

        # Chỉ tính rung trên 2 mẫu phase == "run" (không bị nhiễm 9.9/8.8/7.7 ở pre/stop/post)
        self.assertEqual(tf.n_vib_total, 5)
        self.assertEqual(tf.n_vib_run, 2)
        self.assertEqual(tf.vib_v_max, 0.4)
        self.assertEqual(tf.vib_a_max, 0.5)
        self.assertEqual(tf.vib_p_max, 2.0)
        self.assertEqual(tf.vib_nonzero_ratio, 0.5)

        # Nhiệt độ tính trên toàn bộ 5 mẫu rung
        self.assertAlmostEqual(tf.temp_mean, (39.0 + 39.5 + 40.0 + 40.2 + 40.5) / 5, places=3)
        self.assertEqual(tf.temp_max, 40.5)
        self.assertEqual(tf.temp_delta_in_trip, 1.5)

        # Dòng & tốc độ trên 3 mẫu running (100, 200, -100)
        self.assertEqual(tf.current_max_abs, 200.0)
        self.assertAlmostEqual(tf.current_mean_abs, 400.0 / 3.0, places=3)
        self.assertAlmostEqual(tf.current_rms_proxy, math.sqrt((10000 + 40000 + 10000) / 3.0), places=3)
        self.assertAlmostEqual(tf.current_signed_mean, 200.0 / 3.0, places=3)
        self.assertEqual(tf.leveling_ratio, 0.25)
        self.assertAlmostEqual(tf.current_speed_ratio, 200.0 / 1500.0, places=5)

    def test_mount_epoch_resolution_switches_at_boundary(self):
        self.assertEqual(
            resolve_mount_epoch(1, "2026-11-30T23:59:59.999", self.epochs),
            "car1_junction_v1",
        )
        self.assertEqual(
            resolve_mount_epoch(1, "2026-12-01T00:00:00.000", self.epochs),
            "car1_bearing_v2",
        )
        self.assertIsNone(resolve_mount_epoch(2, "2026-12-05T10:00:00", self.epochs))

    def test_baseline_eligibility_filters_abnormal_trips(self):
        cases = [
            {"incomplete": True},
            {"traffic_flags": TrafficFlag.MAINTENANCE},
            {"traffic_flags": TrafficFlag.FAULT},
            {"traffic_flags": TrafficFlag.FIRE},
            {"traffic_flags": TrafficFlag.OVERLOAD},
            {"traffic_flags": TrafficFlag.REGISTER_GAP},
            {"floor_from": 3, "floor_to": 3},
            {"direction": None},
            {"n_ctrl_run": 1},
        ]
        for ov in cases:
            tf = extract_trip_feature(_sample_session(**ov), "car1/x.json", "x.json", self.epochs)
            self.assertFalse(tf.is_baseline_eligible, f"Phải loại khỏi baseline với {ov}")

        # Cờ PARKING hoặc INDEPENDENT vẫn giữ hợp lệ nếu không vi phạm điều kiện khác
        tf_ok = extract_trip_feature(
            _sample_session(traffic_flags=TrafficFlag.PARKING), "car1/ok.json", "ok.json", self.epochs
        )
        self.assertTrue(tf_ok.is_baseline_eligible)

    def test_car2_without_vibration(self):
        tf = extract_trip_feature(
            _sample_session(car=2, vibration=[]),
            session_key="car2/2026-11-20T20-00-48_up.json",
            source_file="car2/2026-11-20T20-00-48_up.json",
            epochs=self.epochs,
        )
        self.assertEqual(tf.car, 2)
        self.assertIsNone(tf.sensor_epoch_id)
        self.assertEqual(tf.n_vib_total, 0)
        self.assertEqual(tf.n_vib_run, 0)
        self.assertIsNone(tf.temp_mean)
        self.assertIsNone(tf.vib_v_max)
        self.assertIsNone(tf.vib_nonzero_ratio)
        self.assertTrue(tf.is_baseline_eligible)


if __name__ == "__main__":
    unittest.main()
