"""Mô phỏng ingest 270 chuyến theo lô 6 như timer để kiểm tra điều kiện frozen."""

import tempfile
from pathlib import Path

from elevator_pdm.anomaly.engine import AnomalyEngine
from elevator_pdm.features.schema import SensorMountEpoch
from elevator_pdm.store.sqlite_store import SqliteStore
from test_w6_baseline import CONFIG, make_trip

with tempfile.TemporaryDirectory() as temporary:
    with SqliteStore(Path(temporary) / "pdm.db") as store:
        store.sync_mount_epochs([SensorMountEpoch("car1_vs01_junction_box_v1", 1, "VS01", "2026-11-17T00:00:00", "Vỏ")])
        engine = AnomalyEngine()
        for batch in range(45):
            trips = []
            for offset in range(6):
                index = batch * 6 + offset
                floor_from = offset
                trips.append(make_trip(index, floor_from=floor_from, floor_to=floor_from + 2))
            store.insert_trip_features(trips)
            engine.run(store, config=CONFIG)
            total = (batch + 1) * 6
            if total in (60, 120, 180, 270):
                print(f"trips={total} groups={store.count_controller_groups()} frozen={store.get_meta()['baseline_frozen_at']}")
