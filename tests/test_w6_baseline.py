#!/usr/bin/env python3
"""Kiểm thử W6: baseline đóng băng, tách rung theo tuyến và xác nhận ứng viên."""

import tempfile
import unittest
from pathlib import Path

from elevator_pdm.anomaly.base import EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import SensorMountEpoch, TripFeature
from elevator_pdm.store.sqlite_store import SqliteStore


def make_trip(idx, *, current=200.0, direction="up", floor_from=1, floor_to=5,
              vib_v=0.3, vib_a=0.4, n_vib=6):
    day = "2026-12-07"
    return TripFeature(
        session_key=f"car1/{day}T10-{idx:02d}-00_{idx}.json", car=1,
        session_id=f"{day}T10-{idx:02d}-00", run_number=700000 + idx,
        source_file=f"car1/{idx}.json", day_local=day, start_ms=1800000000000 + idx * 10000,
        end_ms=1800000018000 + idx * 10000, start_local=f"{day}T10:{idx:02d}:00.000",
        duration_s=18.0, direction=direction, floor_from=floor_from, floor_to=floor_to,
        floors_traveled=abs(floor_to - floor_from), height_from_cm=floor_from * 350,
        height_to_cm=floor_to * 350, height_delta_cm=(floor_to - floor_from) * 350,
        traffic_flags=0, incomplete=False, is_baseline_eligible=True, sensor_epoch_id="car1_v1",
        n_ctrl_run=8, speed_max=1500.0, speed_p90=1450.0, current_max_abs=current,
        current_mean_abs=current * 0.7, current_rms_proxy=current * 0.75,
        current_signed_mean=current * 0.7, voltage_max=200.0, leveling_ratio=0.1,
        current_speed_ratio=current / 1500.0, temp_mean=39.5, temp_max=39.8,
        temp_delta_in_trip=0.2, n_vib_total=n_vib + 2 if n_vib else 0, n_vib_run=n_vib,
        vib_v_max=vib_v if n_vib else None, vib_v_p90=vib_v if n_vib else None,
        vib_a_max=vib_a if n_vib else None, vib_a_p90=vib_a if n_vib else None,
        vib_p_max=1.0 if n_vib else None, vib_nonzero_ratio=0.8 if n_vib else None,
        start_uncertainty_s=1.0, stop_uncertainty_s=1.0, run_counter_delta=1,
    )


CONFIG = {
    "baseline": {"min_route_samples": 10, "min_span_samples": 5, "min_sensor_samples": 5,
                 "min_vibration_route_samples": 10, "min_vibration_span_samples": 5},
    "thresholds": {
        "rules": {"missing_vibration_min_ctrl_samples": 2, "missing_vibration_min_run_samples": 2},
        "candidate": {"confirm_distinct_trips": 3},
        "statistical": {
            "current_max_abs": {"eps": 5.0, "min_delta": 20.0, "warn_z": 2.5, "critical_z": 4.0, "p99_gate": True},
            "current_mean_abs": {"eps": 5.0, "min_delta": 15.0, "warn_z": 2.5, "critical_z": 4.0, "p99_gate": True},
            "duration_s": {"eps": 0.5, "min_delta": 2.0, "warn_z": 2.5, "critical_z": 4.0, "start_uncertainty_max_s": 10.0, "p99_gate": True},
            "speed_max": {"eps": 20.0, "min_delta": 100.0, "warn_z": 2.5, "critical_z": 4.0, "min_floors": 2},
            "vib_v_max": {"eps": 0.1, "min_delta": 0.2, "warn_z": 2.5, "critical_z": 4.0, "p99_gate": True},
            "vib_a_max": {"eps": 0.1, "min_delta": 0.2, "warn_z": 2.5, "critical_z": 4.0, "p99_gate": True},
        },
    },
}


class TestW6Baseline(unittest.TestCase):
    def test_vibration_uses_direction_route_and_falls_back_to_span(self):
        trips = [make_trip(i, vib_v=0.3 + (i % 2) * 0.05) for i in range(12)]
        trips += [make_trip(20 + i, direction="down", floor_from=5, floor_to=1, vib_v=1.2 + (i % 2) * 0.05) for i in range(12)]
        baselines = fit_baselines([trip.to_dict() for trip in trips], min_route_samples=10,
                                  min_span_samples=5, min_sensor_samples=5,
                                  min_vibration_route_samples=10, min_vibration_span_samples=5)
        ctx = EvaluationContext(baselines=baselines, **CONFIG["baseline"])
        up = ctx.lookup_vibration_baseline(1, "car1_v1", "up", 1, 5, 4, "vib_v_max")
        down = ctx.lookup_vibration_baseline(1, "car1_v1", "down", 5, 1, 4, "vib_v_max")
        self.assertIsNotNone(up)
        self.assertIsNotNone(down)
        self.assertLess(up.median, down.median)
        self.assertTrue(up.regime_key.startswith("vib_route:up:"))

    def test_missing_vibration_only_when_sensor_is_expected(self):
        ctx = EvaluationContext(baselines={}, config=CONFIG)
        missing = make_trip(1, n_vib=0).to_dict()
        self.assertTrue(any(e.metric_name == "vibration_data_missing" for e in RuleBasedDetector().evaluate_trip(missing, ctx)))
        car2 = dict(missing, car=2, sensor_epoch_id=None)
        self.assertFalse(any(e.metric_name == "vibration_data_missing" for e in RuleBasedDetector().evaluate_trip(car2, ctx)))

    def test_baseline_frozen_and_alert_after_three_distinct_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "pdm.db"
            with SqliteStore(path) as store:
                store.sync_mount_epochs([SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")])
                store.insert_trip_features([make_trip(i, current=195.0 + (i % 3) * 3.0) for i in range(20)])
                engine = AnomalyEngine()
                engine.run(store, config=CONFIG, rebuild=True)
                initial = store.load_baselines()
                initial_current = next(value for value in initial.values() if value.metric_name == "current_max_abs" and value.regime_key.startswith("route:"))

                store.insert_trip_features([make_trip(40 + i, current=300.0 + i) for i in range(3)])
                result = engine.run(store, config=CONFIG)
                final = store.load_baselines()
                final_current = next(value for value in final.values() if value.baseline_key == initial_current.baseline_key)
                alerts = [row for row in store.list_anomalies() if row["metric_name"] == "current_max_abs"]
                self.assertEqual(result.mode, "incremental")
                self.assertEqual(initial_current.median, final_current.median)
                self.assertEqual(initial_current.mad, final_current.mad)
                self.assertEqual(len(alerts), 1)
                self.assertEqual(alerts[0]["context"]["confirmation_status"], "CONFIRMED")


if __name__ == "__main__":
    unittest.main()
