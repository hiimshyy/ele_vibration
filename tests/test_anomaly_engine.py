#!/usr/bin/env python3
"""Unit tests & synthetic fault injection cho Anomaly Detection Engine (Phase 2)."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from elevator_pdm.anomaly.base import EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.drift import compute_daily_health_and_drift
from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.anomaly.rules import RuleBasedDetector
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.api import cli
from elevator_pdm.api.service import PdmService
from elevator_pdm.collector.session_logger import TrafficFlag
from elevator_pdm.features.schema import AnomalyEvent, SensorMountEpoch, TripFeature
from elevator_pdm.store.sqlite_store import SqliteStore


def _make_feature(
    idx: int,
    car: int = 1,
    day: str = "2026-11-20",
    direction: str = "up",
    floor_from: int = 1,
    floor_to: int = 5,
    duration_s: float = 18.0,
    speed_max: float = 1500.0,
    current_max_abs: float = 200.0,
    current_mean_abs: float = 140.0,
    temp_mean: float | None = 39.5,
    temp_max: float | None = 39.8,
    vib_v_max: float | None = 0.3,
    vib_a_max: float | None = 0.4,
    n_vib_run: int = 6,
    sensor_epoch_id: str | None = "car1_v1",
    traffic_flags: int = 0,
    incomplete: bool = False,
    start_uncertainty_s: float = 1.2,
    stop_uncertainty_s: float = 1.5,
    run_counter_delta: int = 1,
    height_delta_cm: int | None = None,
) -> TripFeature:
    if car != 1 and sensor_epoch_id == "car1_v1":
        sensor_epoch_id = None
        temp_mean = None
        temp_max = None
        vib_v_max = None
        vib_a_max = None
        n_vib_run = 0
    floors_traveled = abs(floor_to - floor_from)
    if height_delta_cm is None:
        height_delta_cm = (floor_to - floor_from) * 350
    hh = (idx // 60) % 24
    mm = idx % 60
    sid = f"{day}T{hh:02d}-{mm:02d}-00"
    start_local = f"{day}T{hh:02d}:{mm:02d}:00.000"
    eligible = (
        (not incomplete)
        and direction in ("up", "down")
        and floors_traveled >= 1
        and (
            traffic_flags
            & (
                TrafficFlag.REGISTER_GAP
                | TrafficFlag.MAINTENANCE
                | TrafficFlag.FAULT
                | TrafficFlag.FIRE
                | TrafficFlag.OVERLOAD
            )
        )
        == 0
    )
    return TripFeature(
        session_key=f"car{car}/{sid}_{idx}_{direction}.json",
        car=car,
        session_id=sid,
        run_number=500000 + idx,
        source_file=f"car{car}/{sid}_{idx}_{direction}.json",
        day_local=day,
        start_ms=1795100000000 + idx * 10000,
        end_ms=1795100000000 + idx * 10000 + int(duration_s * 1000),
        start_local=start_local,
        duration_s=duration_s,
        direction=direction,
        floor_from=floor_from,
        floor_to=floor_to,
        floors_traveled=floors_traveled,
        height_from_cm=floor_from * 350,
        height_to_cm=floor_to * 350,
        height_delta_cm=height_delta_cm,
        traffic_flags=traffic_flags,
        incomplete=incomplete,
        is_baseline_eligible=eligible,
        sensor_epoch_id=sensor_epoch_id,
        n_ctrl_run=8,
        speed_max=speed_max,
        speed_p90=speed_max * 0.95,
        current_max_abs=current_max_abs,
        current_mean_abs=current_mean_abs,
        current_rms_proxy=current_mean_abs * 1.05,
        current_signed_mean=current_mean_abs,
        voltage_max=200.0,
        leveling_ratio=0.1,
        current_speed_ratio=round(current_max_abs / max(speed_max, 1.0), 5),
        temp_mean=temp_mean,
        temp_max=temp_max,
        temp_delta_in_trip=0.2 if temp_mean is not None else None,
        n_vib_total=n_vib_run + 2 if n_vib_run else 0,
        n_vib_run=n_vib_run,
        vib_v_max=vib_v_max,
        vib_v_p90=vib_v_max,
        vib_a_max=vib_a_max,
        vib_a_p90=vib_a_max,
        vib_p_max=1.5 if n_vib_run else None,
        vib_nonzero_ratio=0.8 if n_vib_run else None,
        start_uncertainty_s=start_uncertainty_s,
        stop_uncertainty_s=stop_uncertainty_s,
        run_counter_delta=run_counter_delta,
    )


class TestRuleBasedDetector(unittest.TestCase):
    def setUp(self):
        self.det = RuleBasedDetector()
        self.ctx = EvaluationContext(
            baselines={},
            config={
                "thresholds": {
                    "temp_warn_c": 65.0,
                    "temp_crit_c": 75.0,
                    "vib_v_warn_mm_s": 4.5,
                    "vib_v_crit_mm_s": 7.1,
                }
            },
        )

    def test_board_flags_and_hard_limits(self):
        fault_trip = _make_feature(1, traffic_flags=TrafficFlag.FAULT).to_dict()
        evs = self.det.evaluate_trip(fault_trip, self.ctx)
        self.assertTrue(any(e.metric_name == "board_fault" and e.severity == "CRITICAL" for e in evs))

        overload_trip = _make_feature(2, traffic_flags=TrafficFlag.OVERLOAD).to_dict()
        evs = self.det.evaluate_trip(overload_trip, self.ctx)
        self.assertTrue(any(e.metric_name == "board_overload" and e.severity == "CRITICAL" for e in evs))

        fire_trip = _make_feature(3, traffic_flags=TrafficFlag.FIRE).to_dict()
        evs = self.det.evaluate_trip(fire_trip, self.ctx)
        self.assertTrue(any(e.metric_name == "board_fire_mode" and e.severity == "WARNING" for e in evs))

        hot_trip = _make_feature(4, temp_max=76.2, vib_v_max=7.5).to_dict()
        evs = self.det.evaluate_trip(hot_trip, self.ctx)
        metrics = {(e.metric_name, e.severity) for e in evs}
        self.assertIn(("temp_hard_limit", "CRITICAL"), metrics)
        self.assertIn(("vib_iso_limit", "CRITICAL"), metrics)

    def test_kinematic_rules_respect_maintenance(self):
        # Chạy 12s không đổi tầng ở chế độ thường -> cảnh báo
        stuck = _make_feature(10, floor_from=3, floor_to=3, duration_s=12.0).to_dict()
        evs = self.det.evaluate_trip(stuck, self.ctx)
        self.assertTrue(any(e.metric_name == "zero_floor_long_run" for e in evs))

        # Khi đang MAINTENANCE -> KHÔNG báo giả zero_floor_long_run
        maint = _make_feature(
            11, floor_from=3, floor_to=3, duration_s=12.0, traffic_flags=TrafficFlag.MAINTENANCE
        ).to_dict()
        evs_m = self.det.evaluate_trip(maint, self.ctx)
        self.assertFalse(any(e.metric_name == "zero_floor_long_run" for e in evs_m))

        # Chiều lên nhưng chiều cao giảm mạnh -> cảnh báo
        mismatch = _make_feature(12, direction="up", height_delta_cm=-200).to_dict()
        evs_h = self.det.evaluate_trip(mismatch, self.ctx)
        self.assertTrue(any(e.metric_name == "height_direction_mismatch" for e in evs_h))


class TestStatisticalAndMountEpochs(unittest.TestCase):
    def test_synthetic_fault_injection_and_epoch_isolation(self):
        trips = []
        # 25 chuyến bình thường ở epoch v1 (vỏ hộp: vib ~0.3 mm/s, dòng ~200, dur ~18s, temp ~39.5°C)
        for i in range(25):
            trips.append(
                _make_feature(
                    i,
                    current_max_abs=195.0 + (i % 5) * 3.0,
                    current_mean_abs=135.0 + (i % 5) * 2.0,
                    duration_s=17.5 + (i % 4) * 0.4,
                    speed_max=1500.0 + (i % 3) * 2.0,
                    temp_mean=39.2 + (i % 3) * 0.3,
                    vib_v_max=0.2 + (i % 3) * 0.1,
                    vib_a_max=0.3 + (i % 3) * 0.1,
                    sensor_epoch_id="car1_v1",
                ).to_dict()
            )
        # 15 chuyến bình thường ở epoch v2 (sau khi dời lên thân máy: vib cao hơn hẳn ~2.0 mm/s)
        for i in range(15):
            trips.append(
                _make_feature(
                    100 + i,
                    day="2026-12-02",
                    vib_v_max=1.9 + (i % 3) * 0.1,
                    vib_a_max=2.1 + (i % 3) * 0.1,
                    temp_mean=46.0 + (i % 3) * 0.2,
                    sensor_epoch_id="car1_v2",
                ).to_dict()
            )
        # Chuyến MAINTENANCE cực đoan không được làm hỏng baseline
        trips.append(
            _make_feature(
                200,
                current_max_abs=999.0,
                duration_s=120.0,
                traffic_flags=TrafficFlag.MAINTENANCE,
            ).to_dict()
        )

        baselines = fit_baselines(trips, min_route_samples=20, min_sensor_samples=10)
        ctx = EvaluationContext(
            baselines=baselines,
            min_route_samples=20,
            config={"thresholds": {"statistical": {"duration_s": {"start_uncertainty_max_s": 86400.0}}}},
        )
        det = StatisticalDetector()

        # 1. Chuyến bình thường ở cả epoch v1 và epoch v2 không bị báo giả
        self.assertEqual(det.evaluate_trip(trips[0], ctx), [])
        self.assertEqual(det.evaluate_trip(trips[25], ctx), [])

        # 2. Tiêm lỗi tăng dòng +150 (350 vs nền ~201) -> bắt được current_max_abs
        high_curr = _make_feature(300, current_max_abs=360.0, current_mean_abs=240.0).to_dict()
        evs_c = det.evaluate_trip(high_curr, ctx)
        self.assertTrue(any(e.metric_name == "current_max_abs" for e in evs_c))

        # 3. Tiêm lỗi chạy chậm kéo dài (+12s, uncertainty thấp) -> bắt được duration_s
        slow = _make_feature(301, duration_s=31.0, start_uncertainty_s=1.0, stop_uncertainty_s=1.0).to_dict()
        evs_d = det.evaluate_trip(slow, ctx)
        self.assertTrue(any(e.metric_name == "duration_s" for e in evs_d))

        # start_uncertainty lớn không tắt detector; duration hiệu dụng vẫn phải bị chấm.
        uncertain = _make_feature(302, duration_s=31.0, start_uncertainty_s=30.0).to_dict()
        evs_u = det.evaluate_trip(uncertain, ctx)
        self.assertTrue(any(e.metric_name == "duration_s" for e in evs_u))

        # Chuyến sạch với start_uncertainty lớn không phát duration false positive.
        uncertain_clean = _make_feature(3021, duration_s=18.0, start_uncertainty_s=30.0).to_dict()
        evs_clean = det.evaluate_trip(uncertain_clean, ctx)
        self.assertFalse(any(e.metric_name == "duration_s" for e in evs_clean))

        # 4. Tiêm lỗi tụt tốc độ đỉnh (900 vs 1500 mm/s) -> bắt được speed_max
        slow_spd = _make_feature(303, speed_max=900.0).to_dict()
        evs_s = det.evaluate_trip(slow_spd, ctx)
        self.assertTrue(any(e.metric_name == "speed_max" for e in evs_s))

        # 5. Tiêm lỗi tăng nhiệt (+11°C ở epoch v1) -> bắt được temp_mean
        hot = _make_feature(304, temp_mean=50.5, sensor_epoch_id="car1_v1").to_dict()
        evs_t = det.evaluate_trip(hot, ctx)
        self.assertTrue(any(e.metric_name == "temp_mean" for e in evs_t))

        # 6. Tiêm lỗi rung bất thường ở epoch v1 (2.5 m/s² vs nền 0.4) -> bắt được vib_a_max
        vib_spike = _make_feature(305, vib_a_max=2.5, vib_v_max=2.2, sensor_epoch_id="car1_v1").to_dict()
        evs_v = det.evaluate_trip(vib_spike, ctx)
        self.assertTrue(any(e.metric_name == "vib_a_max" for e in evs_v))
        self.assertTrue(any(e.metric_name == "vib_v_max" for e in evs_v))

    def test_vibration_thresholds_skip_flags_and_candidate_label(self):
        """Cấu hình thật phải điều khiển ngưỡng rung, trừ cờ board khỏi statistical."""
        trips = [
            _make_feature(
                i,
                vib_v_max=0.2 + (i % 3) * 0.05,
                vib_a_max=0.3 + (i % 3) * 0.05,
            ).to_dict()
            for i in range(25)
        ]
        baselines = fit_baselines(trips, min_route_samples=20, min_sensor_samples=10)
        config = json.loads((Path(__file__).parents[1] / "config" / "sensors.json").read_text(encoding="utf-8"))
        ctx = EvaluationContext(baselines=baselines, config=config, min_route_samples=20)
        detector = StatisticalDetector()

        # Theo config thật, rung 1.0 mm/s so với nền ~0.25 mm/s phải vượt `vib_v_max`.
        abnormal = _make_feature(500, vib_v_max=1.0, vib_a_max=0.4).to_dict()
        events = detector.evaluate_trip(abnormal, ctx)
        vibration = [event for event in events if event.metric_name == "vib_v_max"]
        self.assertEqual(len(vibration), 1)
        self.assertTrue(vibration[0].message.startswith("Ứng viên bất thường:"))

        for flag in (TrafficFlag.OVERLOAD, TrafficFlag.REGISTER_GAP):
            flagged = dict(abnormal)
            flagged["traffic_flags"] = flag
            self.assertEqual(detector.evaluate_trip(flagged, ctx), [])

    def test_heavy_load_current_gating_avoids_rush_hour_false_warnings(self):
        """Dòng giờ cao điểm sát p99 hoặc dưới sàn định mức không gây WARNING/CRITICAL giả."""
        trips = []
        # 90 chuyến nhẹ (~120) + 10 chuyến giờ cao điểm (~210) -> med~120, p99~210
        for i in range(100):
            c_max = 210.0 if i >= 90 else 115.0 + (i % 5) * 3.0
            c_mean = 120.0 if i >= 90 else 55.0 + (i % 5) * 2.0
            trips.append(
                _make_feature(
                    i,
                    car=2,
                    current_max_abs=c_max,
                    current_mean_abs=c_mean,
                ).to_dict()
            )
        baselines = fit_baselines(trips, min_route_samples=20, min_sensor_samples=10)
        cfg = {
            "thresholds": {
                "current_max_warn_raw": 380.0,
                "current_max_crit_raw": 460.0,
                "current_mean_warn_raw": 240.0,
                "current_mean_crit_raw": 310.0,
            }
        }
        ctx = EvaluationContext(baselines=baselines, config=cfg, min_route_samples=20)
        det = StatisticalDetector()

        # 1. Chuyến vượt p99 rất nhẹ (218 vs p99=210) -> không báo giả
        barely_over = _make_feature(401, car=2, current_max_abs=218.0, current_mean_abs=125.0).to_dict()
        self.assertEqual(det.evaluate_trip(barely_over, ctx), [])

        # 2. Chuyến giờ cao điểm đầy khách (310 vs p99=210, dưới sàn 380) -> chỉ INFO, không kéo tụt health
        rush_hour = _make_feature(402, car=2, current_max_abs=310.0, current_mean_abs=185.0).to_dict()
        evs_r = det.evaluate_trip(rush_hour, ctx)
        self.assertTrue(len(evs_r) >= 1)
        self.assertTrue(all(e.severity == "INFO" for e in evs_r))

        # 3. Đỉnh dòng cực đoan (490 vs p99=210, vượt sàn crit 460) -> bắt CRITICAL
        extreme = _make_feature(403, car=2, current_max_abs=490.0, current_mean_abs=330.0).to_dict()
        evs_x = det.evaluate_trip(extreme, ctx)
        self.assertTrue(any(e.metric_name == "current_max_abs" and e.severity == "CRITICAL" for e in evs_x))
        self.assertTrue(any(e.metric_name == "current_mean_abs" and e.severity == "CRITICAL" for e in evs_x))

    def test_l1_car2_low_baseline_and_real_config_without_shared_380_floor(self):
        """L1: cấu hình thật bỏ sàn chung 380/460 và bắt được dòng x2.0/x2.5 trên Car 2 (không tính INFO)."""
        config = json.loads((Path(__file__).parents[1] / "config" / "sensors.json").read_text(encoding="utf-8"))
        rules_cfg = config["thresholds"]["rules"]
        self.assertNotIn("current_max_warn_raw", rules_cfg)
        self.assertNotIn("current_mean_warn_raw", rules_cfg)
        self.assertIn("car_profiles", config)
        self.assertTrue(config["car_profiles"]["1"]["regen_braking"])
        self.assertFalse(config["car_profiles"]["2"]["regen_braking"])
        self.assertEqual(config["car_profiles"]["2"]["extra_counterweight_blocks"], 3)

        trips = []
        for i in range(30):
            trips.append(
                _make_feature(
                    i,
                    car=2,
                    current_max_abs=105.0 + (i % 5) * 3.0,
                    current_mean_abs=42.0 + (i % 5) * 2.0,
                ).to_dict()
            )
            trips.append(
                _make_feature(
                    100 + i,
                    car=1,
                    current_max_abs=190.0 + (i % 5) * 4.0,
                    current_mean_abs=95.0 + (i % 5) * 3.0,
                ).to_dict()
            )
        baselines = fit_baselines(trips, min_route_samples=20, min_sensor_samples=10)
        ctx = EvaluationContext(baselines=baselines, config=config, min_route_samples=20)
        det = StatisticalDetector()

        # Car 2 dòng x2.0 (210 < 380) và x2.5 (262.5 < 380) phải phát WARNING/CRITICAL (không phải INFO)
        c2_x2 = _make_feature(501, car=2, current_max_abs=210.0, current_mean_abs=84.0).to_dict()
        evs_c2_x2 = [e for e in det.evaluate_trip(c2_x2, ctx) if e.severity != "INFO"]
        self.assertTrue(any(e.metric_name == "current_max_abs" for e in evs_c2_x2))

        c2_x25 = _make_feature(502, car=2, current_max_abs=262.5, current_mean_abs=105.0).to_dict()
        evs_c2_x25 = [e for e in det.evaluate_trip(c2_x25, ctx) if e.severity != "INFO"]
        self.assertTrue(any(e.metric_name == "current_max_abs" for e in evs_c2_x25))

        # Car 1 dòng bình thường / nhẹ (230) không báo giả; x2.0 (380) bắt được WARNING
        c1_ok = _make_feature(503, car=1, current_max_abs=230.0, current_mean_abs=115.0).to_dict()
        self.assertEqual(det.evaluate_trip(c1_ok, ctx), [])
        c1_x2 = _make_feature(504, car=1, current_max_abs=380.0, current_mean_abs=190.0).to_dict()
        evs_c1_x2 = [e for e in det.evaluate_trip(c1_x2, ctx) if e.severity != "INFO"]
        self.assertTrue(any(e.metric_name == "current_max_abs" for e in evs_c1_x2))


class TestDriftAndEngineIntegration(unittest.TestCase):
    def test_ewma_drift_and_peer_comparison(self):
        trips = []
        idx = 0
        # 5 ngày khỏe mạnh cho cả car 1 (curr ~200) và car 2 (curr ~100 -> ratio ~2.0)
        for d in range(18, 23):
            day = f"2026-11-{d:02d}"
            for _ in range(25):
                trips.append(_make_feature(idx, car=1, day=day, current_max_abs=200.0).to_dict())
                idx += 1
                trips.append(_make_feature(idx, car=2, day=day, current_max_abs=100.0).to_dict())
                idx += 1

        # Học baseline từ 5 ngày khỏe mạnh
        baselines = fit_baselines(trips, min_route_samples=20, min_sensor_samples=10)
        ctx = EvaluationContext(baselines=baselines, min_route_samples=20)

        # 3 ngày tiếp theo: Car 1 bị trôi tăng dòng mạnh (+110 -> ~310, ratio lên ~3.1), Car 2 giữ nguyên
        for d in range(23, 26):
            day = f"2026-11-{d:02d}"
            for _ in range(25):
                trips.append(_make_feature(idx, car=1, day=day, current_max_abs=310.0).to_dict())
                idx += 1
                trips.append(_make_feature(idx, car=2, day=day, current_max_abs=100.0).to_dict())
                idx += 1

        daily_health, daily_anoms = compute_daily_health_and_drift(trips, [], ctx)
        self.assertTrue(any(a.metric_name == "current_drift_ewma" and a.car == 1 for a in daily_anoms))
        self.assertTrue(any(a.metric_name == "peer_current_ratio_c1_c2" for a in daily_anoms))

        # Health score Car 1 ngày cuối phải thấp hơn ngày đầu
        c1_days = [r for r in daily_health if r.car == 1]
        self.assertGreater(c1_days[0].health_score, c1_days[-1].health_score)

    def test_engine_persistence_incremental_and_custom_detector_plugin(self):
        class DummyMlDetector:
            name = "dummy_ml"
            channel = "multivariate"

            def evaluate_trip(self, trip, ctx):
                if float(trip.get("current_max_abs") or 0) > 500:
                    return [
                        AnomalyEvent(
                            session_key=trip["session_key"],
                            car=int(trip["car"]),
                            detected_at=trip["start_local"],
                            detector_name=self.name,
                            channel=self.channel,
                            severity="WARNING",
                            score=0.99,
                            metric_name="ml_score",
                            observed_value=0.99,
                            expected_value=0.5,
                            message="Custom ML plugin flagged trip",
                        )
                    ]
                return []

            def evaluate_daily(self, day_stats, ctx):
                return []

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            db_path = root / "pdm.db"
            cfg_path = root / "sensors.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "sensor_mount_epochs": [
                            {
                                "epoch_id": "car1_v1",
                                "car": 1,
                                "sensor_sn": "VS01",
                                "valid_from_local": "1970-01-01T00:00:00",
                                "location": "Vỏ",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            epoch = SensorMountEpoch("car1_v1", 1, "VS01", "1970-01-01T00:00:00", "Vỏ")
            with SqliteStore(db_path) as store:
                store.sync_mount_epochs([epoch])
                batch1 = [_make_feature(i, current_max_abs=200.0) for i in range(25)]
                batch1.append(_make_feature(99, current_max_abs=600.0, traffic_flags=TrafficFlag.FAULT))
                store.insert_trip_features(batch1)

                engine = AnomalyEngine(
                    detectors=[RuleBasedDetector(), StatisticalDetector(), DummyMlDetector()]
                )
                r1 = engine.run(store, rebuild=True)
                self.assertEqual(r1.mode, "rebuild")
                self.assertEqual(r1.trips_evaluated, 26)
                self.assertGreaterEqual(r1.crit_count, 1)
                self.assertGreaterEqual(r1.warn_count, 1)

                # Chèn thêm 1 chuyến mới và chạy incremental -> chỉ chấm đúng 1 chuyến mới
                store.insert_trip_features([_make_feature(100, current_max_abs=205.0)])
                r2 = engine.run(store, rebuild=False)
                self.assertEqual(r2.mode, "incremental")
                self.assertEqual(r2.trips_evaluated, 1)

            # Kiểm tra CLI `health --json` và `anomalies --json`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["--db", str(db_path), "--config", str(cfg_path), "health", "--json"])
            self.assertEqual(rc, 0)
            health_rows = json.loads(buf.getvalue())
            self.assertEqual(len(health_rows), 1)
            self.assertLess(health_rows[0]["health_score"], 100.0)

            svc = PdmService(db_path=db_path, config_path=cfg_path)
            anoms = svc.list_anomalies(min_severity="WARNING")
            self.assertTrue(any(a["detector_name"] == "dummy_ml" for a in anoms))


if __name__ == "__main__":
    unittest.main()
