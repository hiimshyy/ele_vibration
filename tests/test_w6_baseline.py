"""Kiểm thử hồi quy W6 theo cấu hình triển khai thực tế."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from elevator_pdm.anomaly.base import EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import AnomalyEvent, SensorMountEpoch, TripFeature, load_sensor_config
from elevator_pdm.store.sqlite_store import SqliteStore

ROOT = Path(__file__).resolve().parents[1]
CONFIG, _EPOCHS = load_sensor_config(ROOT / "config" / "sensors.json")


def make_trip(idx, *, current=200.0, direction="up", floor_from=1, floor_to=5,
              speed=1500.0, vib_v=0.3, vib_a=0.4, n_vib=6):
    day = "2026-12-07"
    hour, minute = divmod(idx, 60)
    return TripFeature(
        session_key=f"car1/{day}T{hour:02d}-{minute:02d}-00_{idx}.json", car=1,
        session_id=f"{day}T{hour:02d}-{minute:02d}-00", run_number=700000 + idx,
        source_file=f"car1/{idx}.json", day_local=day, start_ms=1800000000000 + idx * 60000,
        end_ms=1800000018000 + idx * 60000, start_local=f"{day}T{hour:02d}:{minute:02d}:00.000",
        duration_s=18.0, direction=direction, floor_from=floor_from, floor_to=floor_to,
        floors_traveled=abs(floor_to - floor_from), height_from_cm=floor_from * 350,
        height_to_cm=floor_to * 350, height_delta_cm=(floor_to - floor_from) * 350,
        traffic_flags=0, incomplete=False, is_baseline_eligible=True, sensor_epoch_id="car1_vs01_junction_box_v1",
        n_ctrl_run=8, speed_max=speed, speed_p90=speed * 0.95, current_max_abs=current,
        current_mean_abs=current * 0.7, current_rms_proxy=current * 0.75,
        current_signed_mean=current * 0.7, voltage_max=200.0, leveling_ratio=0.1,
        current_speed_ratio=current / 1500.0, temp_mean=39.5, temp_max=39.8,
        temp_delta_in_trip=0.2, n_vib_total=n_vib + 2 if n_vib else 0, n_vib_run=n_vib,
        vib_v_max=vib_v if n_vib else None, vib_v_p90=vib_v if n_vib else None,
        vib_a_max=vib_a if n_vib else None, vib_a_p90=vib_a if n_vib else None,
        vib_p_max=1.0 if n_vib else None, vib_nonzero_ratio=0.8 if n_vib else None,
        start_uncertainty_s=1.0, stop_uncertainty_s=1.0, run_counter_delta=1,
    )


def _context(baselines):
    baseline = CONFIG["baseline"]
    return EvaluationContext(
        baselines=baselines, config=CONFIG,
        min_route_samples=int(baseline["min_route_samples"]),
        min_span_samples=int(baseline["min_span_samples"]),
        min_sensor_samples=int(baseline["min_sensor_samples"]),
        min_vibration_route_samples=int(baseline["min_vibration_route_samples"]),
        min_vibration_span_samples=int(baseline["min_vibration_span_samples"]),
    )


class TestW6Baseline(unittest.TestCase):
    def _store(self, path):
        store = SqliteStore(path)
        store.sync_mount_epochs([
            SensorMountEpoch(
                str(item["epoch_id"]), int(item["car"]), str(item["sensor_sn"]),
                str(item["valid_from_local"]), str(item.get("location", "")),
                str(item.get("axis_orientation", "")), str(item.get("notes", "")),
            )
            for item in CONFIG["sensor_mount_epochs"]
        ])
        return store

    def test_vibration_uses_direction_route_with_real_config(self):
        trips = [make_trip(i, vib_v=0.3 + (i % 2) * 0.05) for i in range(24)]
        trips += [make_trip(30 + i, direction="down", floor_from=5, floor_to=1, vib_v=1.2 + (i % 2) * 0.05) for i in range(24)]
        baseline = CONFIG["baseline"]
        baselines = fit_baselines([trip.to_dict() for trip in trips], **{
            "min_route_samples": baseline["min_route_samples"], "min_span_samples": baseline["min_span_samples"],
            "min_sensor_samples": baseline["min_sensor_samples"],
            "min_vibration_route_samples": baseline["min_vibration_route_samples"],
            "min_vibration_span_samples": baseline["min_vibration_span_samples"],
        })
        ctx = _context(baselines)
        up = ctx.lookup_vibration_baseline(1, "car1_vs01_junction_box_v1", "up", 1, 5, 4, "vib_v_max")
        down = ctx.lookup_vibration_baseline(1, "car1_vs01_junction_box_v1", "down", 5, 1, 4, "vib_v_max")
        self.assertLess(up.median, down.median)
        self.assertTrue(up.regime_key.startswith("vib_route:up:"))

    def test_missing_vibration_only_for_configured_sensor_trip(self):
        missing = make_trip(1, n_vib=0).to_dict()
        self.assertTrue(any(event.metric_name == "vibration_data_missing" for event in RuleBasedDetector().evaluate_trip(missing, _context({}))) )
        car2 = dict(missing, car=2, sensor_epoch_id=None)
        self.assertFalse(any(event.metric_name == "vibration_data_missing" for event in RuleBasedDetector().evaluate_trip(car2, _context({}))))

    def test_h1_baseline_keeps_learning_until_controller_group_ready(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                engine = AnomalyEngine()
                store.insert_trip_features([make_trip(i, current=195.0 + (i % 3) * 3.0) for i in range(6)])
                engine.run(store, config=CONFIG)
                self.assertEqual(store.get_meta()["baseline_frozen_at"], "per_group")
                self.assertEqual(store.count_controller_groups(), 0)
                batch = []
                for route_index in range(5):
                    for sample_index in range(20):
                        idx = 100 + route_index * 20 + sample_index
                        batch.append(make_trip(idx, floor_from=route_index, floor_to=route_index + 2))
                store.insert_trip_features(batch)
                engine.run(store, config=CONFIG)
                self.assertGreaterEqual(store.count_controller_groups(), 5)
                self.assertEqual(store.get_meta()["baseline_frozen_at"], "per_group")
                store.insert_trip_features([
                    make_trip(300 + sample_index, floor_from=7, floor_to=9)
                    for sample_index in range(20)
                ])
                engine.run(store, config=CONFIG, rebuild=True)
                self.assertGreaterEqual(store.count_controller_groups(), 6)

    def test_h2_candidate_window_and_second_episode(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                start = datetime(2026, 12, 7, 8, tzinfo=timezone.utc)
                trips = [make_trip(100 + index) for index in range(7)]
                store.insert_trip_features(trips)
                event = AnomalyEvent(trips[0].session_key, 1, start.isoformat(), "statistical_mad", "controller", "WARNING", 3.2, "current_max_abs", 250.0, 200.0, "x", {"regime_key": "route:up:1->5"})
                self.assertFalse(store.record_candidate(event, 3, 24.0))
                event.session_key = trips[1].session_key; event.detected_at = (start + timedelta(hours=1)).isoformat()
                self.assertFalse(store.record_candidate(event, 3, 24.0))
                event.session_key = trips[2].session_key; event.detected_at = (start + timedelta(hours=2)).isoformat()
                self.assertTrue(store.record_candidate(event, 3, 24.0))
                event.session_key = trips[3].session_key; event.detected_at = (start + timedelta(hours=3)).isoformat()
                self.assertFalse(store.record_candidate(event, 3, 24.0))
                event.session_key = trips[4].session_key; event.detected_at = (start + timedelta(hours=4)).isoformat()
                self.assertFalse(store.record_candidate(event, 3, 24.0))
                event.session_key = trips[5].session_key; event.detected_at = (start + timedelta(hours=5)).isoformat()
                self.assertTrue(store.record_candidate(event, 3, 24.0))
                late = AnomalyEvent(trips[6].session_key, 1, (start + timedelta(days=3)).isoformat(), "statistical_mad", "controller", "WARNING", 3.2, "speed_max", 900.0, 1500.0, "x", {"regime_key": "route:up:1->5"})
                self.assertFalse(store.record_candidate(late, 3, 24.0))

    def test_v02_candidate_requires_gap_and_distinct_run_number(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                trips = [make_trip(200 + index) for index in range(5)]
                trips[1].run_number = trips[0].run_number
                store.insert_trip_features(trips)
                start = datetime(2026, 12, 7, 8, tzinfo=timezone.utc)
                def event(index, minutes):
                    return AnomalyEvent(trips[index].session_key, 1, (start + timedelta(minutes=minutes)).isoformat(), "statistical_mad", "controller", "WARNING", 3.2, "current_max_abs", 250.0, 200.0, "x", {"regime_key": "route:up:1->5"})
                self.assertFalse(store.record_candidate(event(0, 0), 3, 24.0, 60.0))
                self.assertFalse(store.record_candidate(event(1, 61), 3, 24.0, 60.0))  # run_number trùng
                self.assertFalse(store.record_candidate(event(2, 30), 3, 24.0, 60.0))  # chưa đủ 60 phút
                self.assertFalse(store.record_candidate(event(2, 61), 3, 24.0, 60.0))
                self.assertTrue(store.record_candidate(event(3, 121), 3, 24.0, 60.0))
                self.assertFalse(store.record_candidate(event(4, 181), 3, 24.0, 60.0))

    def test_v02_duration_baseline_uses_stop_uncertainty_compensation(self):
        baseline_trips = []
        for index in range(20):
            trip = make_trip(index)
            trip.duration_s = 18.0 + (index % 2) * 0.2
            trip.stop_uncertainty_s = 2.0
            baseline_trips.append(trip.to_dict())
        base = CONFIG["baseline"]
        baselines = fit_baselines(
            baseline_trips, min_route_samples=base["min_route_samples"],
            min_span_samples=base["min_span_samples"], min_sensor_samples=base["min_sensor_samples"],
            min_vibration_route_samples=base["min_vibration_route_samples"],
            min_vibration_span_samples=base["min_vibration_span_samples"],
        )
        duration = next(value for value in baselines.values() if value.metric_name == "duration_s" and value.regime_key.startswith("route:"))
        self.assertAlmostEqual(duration.median, 16.1, places=3)
        anomalous = make_trip(100).to_dict()
        anomalous["duration_s"] = 24.0
        anomalous["stop_uncertainty_s"] = 2.0
        events = StatisticalDetector().evaluate_trip(anomalous, _context(baselines))
        event = next(item for item in events if item.metric_name == "duration_s")
        self.assertEqual(event.observed_value, 22.0)
        self.assertEqual(event.expected_value, duration.median)

    def test_h3_incremental_and_rebuild_replay_same_frozen_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                engine = AnomalyEngine()
                store.insert_trip_features([make_trip(i, current=195.0 + (i % 3) * 3.0) for i in range(20)])
                engine.run(store, config=CONFIG)
                store.insert_trip_features([make_trip(30 + i, current=260.0 + i) for i in range(3)])
                engine.run(store, config=CONFIG)
                incremental = [(row["session_key"], row["metric_name"], row["severity"]) for row in store.list_anomalies()]
                engine.run(store, config=CONFIG, rebuild=True)
                rebuilt = [(row["session_key"], row["metric_name"], row["severity"]) for row in store.list_anomalies()]
                self.assertEqual(incremental, rebuilt)

    def test_incremental_ingest_uses_timestamp_after_watermark(self):
        """Chuyến mới không được có `ingested_at` bằng watermark do đồng hồ độ phân giải thô."""
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                watermark = "2099-01-01T00:00:00.000000+00:00"
                store.set_meta("last_analyze_utc", watermark)
                store.insert_trip_features([make_trip(1)])
                self.assertGreater(store.list_all_trips()[0]["ingested_at"], watermark)

    def test_m3_reconciles_stale_sensor_epoch(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                stale = make_trip(1)
                stale.sensor_epoch_id = "car1_vs01_nde_bearing_hub_v2"
                stale.start_local = "2026-11-03T10:00:00.000"
                store.insert_trip_features([stale])
                changed = store.reconcile_mount_epochs(_EPOCHS)
                self.assertEqual(changed, 1)
                self.assertEqual(store.list_all_trips()[0]["sensor_epoch_id"], "car1_vs01_junction_box_v1")

    def test_m1_and_m4_production_configuration(self):
        self.assertGreaterEqual(CONFIG["baseline"]["min_span_samples"], 20)
        self.assertGreaterEqual(CONFIG["baseline"]["min_vibration_span_samples"], 20)
        epoch = CONFIG["sensor_mount_epochs"][0]
        self.assertEqual(epoch["valid_from_local"], "1970-01-01T00:00:00")

    def test_r_m1_span_baseline_is_not_used_for_statistical_alerts(self):
        trips = []
        for index in range(20):
            trips.append(make_trip(index, floor_from=index % 5, floor_to=(index % 5) + 2).to_dict())
        base = CONFIG["baseline"]
        baselines = fit_baselines(
            trips, min_route_samples=base["min_route_samples"], min_span_samples=base["min_span_samples"],
            min_sensor_samples=base["min_sensor_samples"], min_vibration_route_samples=base["min_vibration_route_samples"],
            min_vibration_span_samples=base["min_vibration_span_samples"],
        )
        self.assertTrue(any(item.regime_key.startswith("span:") for item in baselines.values()))
        self.assertIsNone(_context(baselines).lookup_controller_baseline(1, "up", 0, 2, 2, "current_max_abs"))

    def test_r_h2_critical_span_requires_confirmation(self):
        span_event = AnomalyEvent("x", 1, "2026-12-07T00:00:00", "statistical_mad", "controller", "CRITICAL", 8.0, "current_max_abs", 300.0, 200.0, "x", {"regime_key": "span:down:2", "baseline_n": 20})
        route_event = AnomalyEvent("y", 1, "2026-12-07T00:00:00", "statistical_mad", "controller", "CRITICAL", 8.0, "current_max_abs", 300.0, 200.0, "x", {"regime_key": "route:down:3->1", "baseline_n": 20})
        self.assertTrue(AnomalyEngine._needs_confirmation(span_event, CONFIG))
        self.assertFalse(AnomalyEngine._needs_confirmation(route_event, CONFIG))

    def test_critical_speed_event_bypasses_candidate_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                engine = AnomalyEngine()
                store.insert_trip_features([make_trip(i, speed=1500.0 + (i % 3) * 2.0) for i in range(20)])
                engine.run(store, config=CONFIG)
                store.insert_trip_features([make_trip(30, speed=970.0)])
                engine.run(store, config=CONFIG)
                self.assertTrue(any(row["metric_name"] == "speed_max" and row["severity"] == "CRITICAL" for row in store.list_anomalies()))

    def test_v03a_baseline_freezes_after_three_clean_weekdays_and_reproduces(self):
        """v0.3a #15 + AC-REP-01: chỉ đóng băng sau >= 3 ngày thường (T2–T6) sạch và tái lập khi --rebuild."""
        from dataclasses import replace
        from unittest.mock import patch

        def trip_on_day(
            idx: int, day: str, current: float, floor_from: int = 1, floor_to: int = 5
        ) -> TripFeature:
            base = make_trip(idx, current=current, floor_from=floor_from, floor_to=floor_to)
            hour, minute = divmod(idx % 120, 60)
            sid = f"{day}T{8 + hour:02d}-{minute:02d}-00"
            epoch_ms = int(datetime.fromisoformat(f"{day}T{8 + hour:02d}:{minute:02d}:00+07:00").timestamp() * 1000)
            return replace(
                base,
                session_key=f"car1/{sid}_{idx}.json",
                session_id=sid,
                source_file=f"car1/{sid}_{idx}.json",
                day_local=day,
                start_ms=epoch_ms,
                end_ms=epoch_ms + 18000,
                start_local=f"{day}T{8 + hour:02d}:{minute:02d}:00.000",
            )

        with tempfile.TemporaryDirectory() as tmp:
            with self._store(Path(tmp) / "pdm.db") as store:
                engine = AnomalyEngine()
                # Ngày 1: Thứ 4 (2026-12-02) - 22 chuyến sạch dòng ~190 -> vẫn đang learning
                store.insert_trip_features([trip_on_day(i, "2026-12-02", 190.0) for i in range(22)])
                engine.run(store, config=CONFIG)
                self.assertEqual(store.get_meta()["baseline_freeze_status"], "learning")

                # Ngày 2: Thứ 7 (2026-12-05) & CN (2026-12-06) - cuối tuần KHÔNG tính vào 3 ngày thường
                store.insert_trip_features([trip_on_day(100 + i, "2026-12-05", 200.0) for i in range(15)])
                store.insert_trip_features([trip_on_day(200 + i, "2026-12-06", 200.0) for i in range(15)])
                engine.run(store, config=CONFIG)
                self.assertEqual(store.get_meta()["baseline_freeze_status"], "learning")

                # Ngày thường thứ 2: Thứ 2 (2026-12-07) - baseline tạm vẫn được cập nhật (chưa khóa)
                store.insert_trip_features([trip_on_day(300 + i, "2026-12-07", 205.0) for i in range(20)])
                engine.run(store, config=CONFIG)
                self.assertEqual(store.get_meta()["baseline_freeze_status"], "learning")

                # Ngày thường thứ 3: Thứ 3 (2026-12-08) - đủ 3 ngày thường (T2-T6) -> đóng băng!
                store.insert_trip_features([trip_on_day(400 + i, "2026-12-08", 210.0) for i in range(20)])
                engine.run(store, config=CONFIG)
                self.assertEqual(store.get_meta()["baseline_freeze_status"], "frozen")
                frozen_bs = store.load_baselines()
                frozen_curr_med = next(
                    v.median for v in frozen_bs.values()
                    if v.metric_name == "current_max_abs" and v.regime_key == "route:up:1->5"
                )

                # Ngày thường thứ 4: Thứ 4 (2026-12-09) có 30 chuyến dòng 260 ở route 1->5 -> KHÔNG được làm trôi baseline
                # và có 20 chuyến ở route mới 2->8 trưởng thành sau cutoff -> đóng băng đủ cả 5 metric controller
                # đồng thời kiểm tra AC-PERF-01: incremental không gọi list_all_trips()
                batch_day4 = [trip_on_day(500 + i, "2026-12-09", 260.0) for i in range(30)] + [
                    trip_on_day(600 + i, "2026-12-09", 180.0, floor_from=2, floor_to=8) for i in range(20)
                ]
                store.insert_trip_features(batch_day4)
                with patch.object(store, "list_all_trips", side_effect=AssertionError("Không được quét toàn bộ lịch sử!")):
                    res_inc = engine.run(store, config=CONFIG, rebuild=False)
                self.assertEqual(res_inc.mode, "incremental")
                self.assertEqual(res_inc.trips_evaluated, 50)

                after_inc_bs = store.load_baselines()
                after_inc_med = next(
                    v.median for v in after_inc_bs.values()
                    if v.metric_name == "current_max_abs" and v.regime_key == "route:up:1->5"
                )
                self.assertEqual(after_inc_med, frozen_curr_med)
                late_route_metrics = {
                    v.metric_name for v in after_inc_bs.values()
                    if v.regime_key == "route:up:2->8"
                }
                self.assertEqual(
                    late_route_metrics,
                    {"duration_s", "current_max_abs", "current_mean_abs", "current_rms_proxy", "speed_max"},
                )
                inc_health = [(d["day_local"], d["health_score"]) for d in store.get_daily_health(days=20)]

                # AC-REP-01: --rebuild trên DB đã tích lũy nhiều ngày vẫn tái lập đúng baseline & daily_health
                engine.run(store, config=CONFIG, rebuild=True)
                rebuilt_bs = store.load_baselines()
                rebuilt_med = next(
                    v.median for v in rebuilt_bs.values()
                    if v.metric_name == "current_max_abs" and v.regime_key == "route:up:1->5"
                )
                self.assertEqual(rebuilt_med, frozen_curr_med)
                self.assertEqual(
                    {v.metric_name for v in rebuilt_bs.values() if v.regime_key == "route:up:2->8"},
                    late_route_metrics,
                )
                rebuilt_health = [(d["day_local"], d["health_score"]) for d in store.get_daily_health(days=20)]
                self.assertEqual(inc_health, rebuilt_health)


if __name__ == "__main__":
    unittest.main()
