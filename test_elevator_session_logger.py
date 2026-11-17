#!/usr/bin/env python3
"""Unit & replay tests for elevator_session_logger and socketio_client."""

import csv
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

import elevator_session_logger as esl
from socketio_client import SocketIOClient


FIXTURE_PATH = "/home/orangepi/face_recog_app/tests/fixtures/conn_data_20261103.jsonl"


def make_cfg(outdir, car=1, nguong_chay=0.0, min_duration=1.5, pre_roll=2.0, post_roll=2.0):
    return SimpleNamespace(
        outdir=outdir,
        car=car,
        floor_min=0,
        floor_max=9,
        nguong_chay=nguong_chay,
        min_duration=min_duration,
        pre_roll=pre_roll,
        post_roll=post_roll,
    )


class TestDecodeAndFilters(unittest.TestCase):
    def test_floor_conversion_and_labels(self):
        self.assertEqual(esl.decode_floor_8465(1), 0)
        self.assertEqual(esl.decode_floor_8465(2), 1)
        self.assertEqual(esl.decode_floor_8465(10), 9)
        self.assertIsNone(esl.decode_floor_8465(0))
        self.assertIsNone(esl.decode_floor_8465(11))
        self.assertEqual(esl.format_floor_label(0), "B")
        self.assertEqual(esl.format_floor_label(1), "1")
        self.assertIsNone(esl.format_floor_label(None))

    def test_decode_elevator_full_fields(self):
        state = {
            "8480-1": (1 << 0) | (1 << 2) | (1 << 3) | (1 << 6),  # up, running, maint, parking
            "8471-1": (1 << 2) | (1 << 3),  # overload, fully_open
            "8472-1": (1 << 6),             # closing
            "8467-1": (1 << 14),            # leveling
            "8473-1": 3,
            "8481-1": 65453,                # -83 in signed 16-bit two's complement
            "8482-1": 174,
            "8465-1": 1,                    # floor B -> index 0
            "8464-1": 314,
            "8211-1": (1 << 0) | (1 << 5) | (1 << 12),  # bit 12 filtered out (>9)
            "8448-1": 45005,
            "8449-1": 7,
            "12288-1": (2 << 8) | 15,       # fault_current=2, fault_total=15
            "12290-1": 42,
        }
        ctrl = esl.decode_elevator(state, car=1)
        self.assertIsNotNone(ctrl)
        self.assertTrue(ctrl["running"])
        self.assertEqual(ctrl["dir"], "up")
        self.assertTrue(ctrl["maintenance"])
        self.assertFalse(ctrl["fault"])
        self.assertTrue(ctrl["parking"])
        self.assertFalse(ctrl["fire"])
        self.assertFalse(ctrl["independent"])
        self.assertTrue(ctrl["overload"])
        self.assertTrue(ctrl["door_fully_open"])
        self.assertFalse(ctrl["door_fully_closed"])
        self.assertFalse(ctrl["door_opening"])
        self.assertTrue(ctrl["door_closing"])
        self.assertTrue(ctrl["door_open"])
        self.assertTrue(ctrl["door_closed"])
        self.assertTrue(ctrl["leveling"])
        self.assertEqual(ctrl["speed_mm_s"], 3)
        self.assertEqual(ctrl["current_raw"], -83)
        self.assertEqual(ctrl["voltage_raw"], 174)
        self.assertEqual(ctrl["raw_floor"], 1)
        self.assertEqual(ctrl["floor"], 0)
        self.assertEqual(ctrl["floor_label"], "B")
        self.assertEqual(ctrl["height_cm"], 314)
        self.assertEqual(ctrl["height_m"], 3.14)
        self.assertEqual(ctrl["car_calls_mask"], (1 << 0) | (1 << 5))
        self.assertEqual(ctrl["run_number"], (7 << 16) | 45005)
        self.assertEqual(ctrl["fault_total"], 15)
        self.assertEqual(ctrl["fault_current"], 2)
        self.assertEqual(ctrl["latest_fault_code"], 42)

    def test_packet_touches_car(self):
        self.assertTrue(esl.packet_touches_car(None, 1))
        self.assertFalse(esl.packet_touches_car({"ADDR": 2, "8471-2": 8, "8472-2": 64}, 1))
        self.assertTrue(esl.packet_touches_car({"ADDR": 2, "8471-2": 8, "8472-2": 64}, 2))
        self.assertTrue(esl.packet_touches_car({"ADDR": 2, "8465-1": 4, "8465-2": 2}, 1))
        self.assertTrue(esl.packet_touches_car({"8473-1": 100}, 1))
        self.assertFalse(esl.packet_touches_car({"8480-11": 1280}, 1))


class TestSocketIOClientLastPacket(unittest.TestCase):
    def test_dispatch_sets_last_packet_and_preserves_callback_arity(self):
        received = []
        client = SocketIOClient(
            "http://127.0.0.1:3000",
            [{"sn": "2026010900100098", "level": "2026010900100098"}],
            lambda sn, level, merged: received.append((sn, level, dict(merged), client.last_packet)),
        )
        self.assertIsNone(client.last_packet)
        pkt1 = {"sn": "2026010900100098", "level": "2026010900100098", "data": {"ADDR": 1, "8480-1": 1280}}
        pkt2 = {"sn": "2026010900100098", "level": "2026010900100098", "data": {"ADDR": 2, "8480-2": 1281}}
        client._dispatch(pkt1)
        client._dispatch(pkt2)
        self.assertEqual(len(received), 2)
        self.assertEqual(received[0][3], pkt1)
        self.assertEqual(received[1][3], pkt2)
        self.assertEqual(received[1][2]["8480-1"], 1280)
        self.assertEqual(received[1][2]["8480-2"], 1281)


class TestSessionManager(unittest.TestCase):
    def test_session_lifecycle_late_run_number_and_flags(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            t0 = datetime(2026, 11, 17, 10, 0, 0)

            def at(sec):
                return datetime.fromtimestamp(t0.timestamp() + sec)

            # Stopped initially
            merged = {
                "8480-1": 1280, "8473-1": 0, "8465-1": 2, "8464-1": 314,
                "8481-1": 0, "8482-1": 0, "8448-1": 100, "8449-1": 1,
                "8471-1": 16, "8472-1": 32, "8467-1": 49408, "8211-1": 0,
            }
            mgr.on_elevator(merged, now=at(0.0), mono=0.0, packet_data={"ADDR": 1, "8480-1": 1280})
            self.assertTrue(mgr.seen_stopped)
            self.assertEqual(mgr.state, esl.IDLE)

            # Pre-roll vibration sample
            mgr.on_vibration({"1-3": 1, "10-3": 2, "0-3": 350, "TS": "2026-11-17T03:00:01.000Z"},
                             now=at(1.0), mono=1.0)

            # Start moving with speed=3 (bit2=1), run_number still 100
            merged.update({"8480-1": 1285, "8473-1": 3, "8481-1": 65453, "8482-1": 50, "8211-1": 1 << 5})
            mgr.on_elevator(merged, now=at(2.0), mono=2.0, packet_data={"ADDR": 1, "8480-1": 1285})
            self.assertEqual(mgr.state, esl.RUNNING)

            # Packet for car 2 must be ignored and NOT added to controller samples
            mgr.on_elevator({**merged, "8480-2": 1285}, now=at(3.0), mono=3.0,
                            packet_data={"ADDR": 2, "8480-2": 1285})
            self.assertEqual(len(mgr.session["controller"]), 1)

            # Mid-run vibration and controller update with late run_number=101 + overload
            mgr.on_vibration({"1-3": 5, "10-3": 12, "0-3": 351, "TS": "2026-11-17T03:00:04.000Z"},
                             now=at(4.0), mono=4.0)
            merged.update({"8473-1": 1500, "8481-1": 137, "8482-1": 200, "8465-1": 6, "8464-1": 1818,
                           "8448-1": 101, "8471-1": 16 | (1 << 2)})
            mgr.on_elevator(merged, now=at(5.0), mono=5.0, packet_data={"ADDR": 1, "8448-1": 101})

            # Stop at floor 6 (0-based 5)
            merged.update({"8480-1": 1281, "8473-1": 0, "8481-1": 0, "8482-1": 0, "8471-1": 16})
            mgr.on_elevator(merged, now=at(8.0), mono=8.0, packet_data={"ADDR": 1, "8480-1": 1281})
            self.assertEqual(mgr.state, esl.CLOSING)

            # Post-roll vibration
            mgr.on_vibration({"1-3": 0, "10-3": 1, "0-3": 351, "TS": "2026-11-17T03:00:09.000Z"},
                             now=at(9.0), mono=9.0)

            # Tick past post-roll
            mgr.tick(now=at(10.5), mono=10.5)
            self.assertEqual(mgr.state, esl.IDLE)

            files = sorted(f for f in os.listdir(tmpdir) if f.endswith(".json"))
            self.assertEqual(len(files), 1)
            with open(os.path.join(tmpdir, files[0])) as f:
                s = json.load(f)

            self.assertEqual(s["car"], 1)
            self.assertEqual(s["direction"], "up")
            self.assertEqual(s["start_ms"], int(at(2.0).timestamp() * 1000))
            self.assertEqual(s["end_ms"], int(at(8.0).timestamp() * 1000))
            self.assertEqual(s["duration_s"], 6.0)
            self.assertEqual(s["floor_from"], 1)
            self.assertEqual(s["floor_from_label"], "1")
            self.assertEqual(s["floor_to"], 5)
            self.assertEqual(s["floor_to_label"], "5")
            self.assertEqual(s["height_from_cm"], 314)
            self.assertEqual(s["height_to_cm"], 1818)
            self.assertEqual(s["speed_max_mm_s"], 1500)
            self.assertEqual(s["current_max_abs"], 137)
            self.assertEqual(s["voltage_max"], 200)
            self.assertEqual(s["run_number_start"], (1 << 16) | 100)
            self.assertEqual(s["run_number"], (1 << 16) | 101)
            self.assertIsNone(s["run_counter_delta"])
            self.assertTrue(s["flags"]["overload"])
            self.assertEqual(s["traffic_flags"], esl.TrafficFlag.OVERLOAD)
            self.assertFalse(s["incomplete"])
            self.assertEqual([v["phase"] for v in s["vibration"]], ["pre", "run", "post"])
            self.assertTrue(all("t_ms" in v for v in s["vibration"]))
            self.assertEqual(len(s["controller"]), 3)
            self.assertTrue(all("t_ms" in c for c in s["controller"]))

            with open(os.path.join(tmpdir, "index.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(list(rows[0].keys()), esl.INDEX_FIELDS)
            self.assertEqual(rows[0]["run_number"], str((1 << 16) | 101))
            self.assertEqual(rows[0]["traffic_flags"], str(esl.TrafficFlag.OVERLOAD))

    def test_disconnect_sets_register_gap_flag(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            t0 = datetime(2026, 11, 17, 10, 5, 0)
            mgr.on_elevator({"8480-1": 1280, "8473-1": 0, "8465-1": 1}, now=t0, mono=0.0)
            mgr.on_elevator({"8480-1": 1285, "8473-1": 100, "8465-1": 1, "8448-1": 50},
                            now=datetime.fromtimestamp(t0.timestamp() + 1.0), mono=1.0)
            mgr.on_disconnect(RuntimeError("socket dropped"),
                              now=datetime.fromtimestamp(t0.timestamp() + 3.0))
            self.assertEqual(mgr.state, esl.IDLE)
            files = [f for f in os.listdir(tmpdir) if f.endswith(".json")]
            self.assertEqual(len(files), 1)
            with open(os.path.join(tmpdir, files[0])) as f:
                s = json.load(f)
            self.assertTrue(s["incomplete"])
            self.assertTrue(s["traffic_flags"] & esl.TrafficFlag.REGISTER_GAP)


class TestFixtureReplay(unittest.TestCase):
    def _replay_car(self, car):
        self.assertTrue(os.path.exists(FIXTURE_PATH), f"Missing fixture: {FIXTURE_PATH}")
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=car))
            mgr.on_connect()
            merged = {}
            last_t = 0.0
            last_wall = 0.0
            with open(FIXTURE_PATH) as f:
                for line in f:
                    rec = json.loads(line)
                    if rec.get("event") != "CONN_DATA":
                        continue
                    t = rec["t"]
                    wall = rec["wall"]
                    last_t = t
                    last_wall = wall
                    mgr.tick(now=datetime.fromtimestamp(wall), mono=t)
                    data = rec["body"]["data"]
                    merged.update(data)
                    mgr.on_elevator(merged, now=datetime.fromtimestamp(wall),
                                    mono=t, packet_data=data)
            mgr.tick(now=datetime.fromtimestamp(last_wall + 5.0), mono=last_t + 5.0)
            with open(os.path.join(tmpdir, "index.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
            sessions = []
            for fn in sorted(os.listdir(tmpdir)):
                if fn.endswith(".json"):
                    with open(os.path.join(tmpdir, fn)) as jf:
                        sessions.append(json.load(jf))
            return rows, sessions

    def test_replay_car2_matches_12_trips(self):
        rows, sessions = self._replay_car(car=2)
        self.assertEqual(len(rows), 12)
        self.assertEqual(len(sessions), 12)
        self.assertTrue(all(not s["incomplete"] for s in sessions))
        # First trip: 8465=2 -> 6 => 0-based floor 1 -> 5, run_number=(1<<16)|45591
        self.assertEqual(sessions[0]["floor_from"], 1)
        self.assertEqual(sessions[0]["floor_to"], 5)
        self.assertEqual(sessions[0]["run_number"], (1 << 16) | 45591)
        self.assertEqual(sessions[-1]["run_number"], (1 << 16) | 45602)
        self.assertTrue(all(s["run_counter_delta"] == 1 for s in sessions[1:]))

    def test_replay_car1_matches_all_trips(self):
        rows, sessions = self._replay_car(car=1)
        # 1 initial mid-run incomplete session (45004) + 10 complete sessions (45005..45014)
        self.assertEqual(len(rows), 11)
        self.assertEqual(len(sessions), 11)
        self.assertTrue(sessions[0]["incomplete"])
        self.assertEqual(sessions[0]["run_number"], (7 << 16) | 45004)
        self.assertTrue(all(not s["incomplete"] for s in sessions[1:]))
        self.assertEqual(sessions[1]["run_number"], (7 << 16) | 45005)
        self.assertEqual(sessions[-1]["run_number"], (7 << 16) | 45014)
        self.assertTrue(all(s["run_counter_delta"] == 1 for s in sessions[1:]))


if __name__ == "__main__":
    unittest.main()
