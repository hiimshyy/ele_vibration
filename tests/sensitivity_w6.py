#!/usr/bin/env python3
"""Quét độ nhạy synthetic có seed cố định cho thay đổi ngưỡng W6."""

from elevator_pdm.anomaly.base import EvaluationContext
from elevator_pdm.anomaly.baseline import fit_baselines
from elevator_pdm.anomaly.statistical import StatisticalDetector
from elevator_pdm.features.schema import load_sensor_config
from test_w6_baseline import make_trip


def main():
    config, _epochs = load_sensor_config("config/sensors.json")
    baseline_trips = []
    for index in range(30):
        trip = make_trip(
            index,
            current=200.0 + (index % 5 - 2) * 3.0,
            vib_v=0.3 + (index % 3) * 0.04,
            vib_a=0.4 + (index % 3) * 0.04,
        ).to_dict()
        trip["duration_s"] = 18.0 + (index % 4) * 0.2
        trip["speed_max"] = 1500.0 + (index % 4) * 4.0
        baseline_trips.append(trip)
    baselines = fit_baselines(
        baseline_trips,
        min_route_samples=10,
        min_span_samples=5,
        min_sensor_samples=5,
        min_vibration_route_samples=10,
        min_vibration_span_samples=5,
    )
    before = EvaluationContext(
        baselines=baselines,
        min_route_samples=10,
        min_span_samples=5,
        min_sensor_samples=5,
        min_vibration_route_samples=10,
        min_vibration_span_samples=5,
    )
    base = config["baseline"]
    after = EvaluationContext(
        baselines=baselines,
        config=config,
        min_route_samples=int(base["min_route_samples"]),
        min_span_samples=int(base["min_span_samples"]),
        min_sensor_samples=int(base["min_sensor_samples"]),
        min_vibration_route_samples=int(base["min_vibration_route_samples"]),
        min_vibration_span_samples=int(base["min_vibration_span_samples"]),
    )
    detector = StatisticalDetector()
    cases = (
        ("current +30%", lambda row: row.update(current_max_abs=row["current_max_abs"] * 1.3, current_mean_abs=row["current_mean_abs"] * 1.3)),
        ("duration +20%", lambda row: row.update(duration_s=row["duration_s"] * 1.2)),
        ("speed -20%", lambda row: row.update(speed_max=row["speed_max"] * 0.8)),
        ("vib_v=1.5", lambda row: row.update(vib_v_max=1.5)),
    )
    print("metric | before | after")
    for label, inject in cases:
        old_hits = new_hits = 0
        for index in range(100):
            trip = dict(baseline_trips[index % len(baseline_trips)])
            trip["session_key"] = f"synthetic/{label}/{index}"
            inject(trip)
            old_hits += bool(detector.evaluate_trip(trip, before))
            new_hits += bool(detector.evaluate_trip(trip, after))
        print(f"{label} | {old_hits}/100 ({old_hits}%) | {new_hits}/100 ({new_hits}%)")


if __name__ == "__main__":
    main()
