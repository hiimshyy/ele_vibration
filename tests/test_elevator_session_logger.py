#!/usr/bin/env python3
"""Unit & replay tests for elevator_session_logger and socketio_client."""

import csv
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

from elevator_pdm.collector import session_logger as esl
from elevator_pdm.collector.socketio_client import SocketIOClient


# Bản ghi CONN_DATA thật của SmartCabin (2026-11-03, ~10 phút, cả 2 cabin, không có VS01).
# Gốc: face_recog_app/tests/fixtures/conn_data_20261103.jsonl
FIXTURE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fixtures"
)
FIXTURE_PATH = os.path.join(FIXTURE_DIR, "conn_data_20261103.jsonl")
# Bản ghi live 2026-11-17 (~10 phút, SmartCabin + VS01), mỗi dòng {t, wall, sn, data=gói delta}.
LIVE_FIXTURE_PATH = os.path.join(FIXTURE_DIR, "live_20261117_cabin_vs01.jsonl")


def make_cfg(outdir, car=1, nguong_chay=0.0, min_duration=1.5, pre_roll=2.0, post_roll=2.0,
             floor_settle=esl.FLOOR_SETTLE_S, start_window_max=esl.START_WINDOW_MAX_S):
    return SimpleNamespace(
        outdir=outdir,
        car=car,
        floor_min=0,
        floor_max=9,
        nguong_chay=nguong_chay,
        min_duration=min_duration,
        pre_roll=pre_roll,
        post_roll=post_roll,
        floor_settle=floor_settle,
        start_window_max=start_window_max,
    )


def at_factory(t0):
    def at(sec):
        return datetime.fromtimestamp(t0.timestamp() + sec)
    return at


def read_sessions(outdir):
    sessions = []
    for fn in sorted(os.listdir(outdir)):
        if fn.endswith(".json"):
            with open(os.path.join(outdir, fn)) as jf:
                sessions.append(json.load(jf))
    sessions.sort(key=lambda s: s["start_ms"])
    return sessions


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

    def test_run_number_requires_both_words(self):
        self.assertIsNone(esl.decode_elevator({"8480-1": 1280, "8448-1": 50}, car=1)["run_number"])
        self.assertIsNone(esl.decode_elevator({"8480-1": 1280, "8449-1": 7}, car=1)["run_number"])
        self.assertEqual(esl.decode_elevator({"8480-1": 1280, "8448-1": 50, "8449-1": 7},
                                             car=1)["run_number"], (7 << 16) | 50)

    def test_reconcile_run_number(self):
        hi7 = 7 << 16
        r = esl.reconcile_run_number
        self.assertIsNone(r(hi7 | 10, None))
        self.assertEqual(r(None, hi7 | 10), hi7 | 10)
        self.assertEqual(r(hi7 | 10, hi7 | 11), hi7 | 11)            # bình thường
        # 8448 đã tràn về 0 nhưng 8449 chưa tới: (7<<16)|0 -> thật là (8<<16)|0
        self.assertEqual(r(hi7 | 65535, hi7 | 0), (8 << 16) | 0)
        # 8449 tới trước, 8448 còn 65535: (8<<16)|65535 -> thật là (7<<16)|65535
        self.assertEqual(r(hi7 | 65534, (8 << 16) | 65535), hi7 | 65535)
        # bộ đếm bị reset -> nhận mốc mới
        self.assertEqual(r(hi7 | 500, 3), 3)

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
            at = at_factory(datetime(2026, 11, 17, 10, 0, 0))

            def vib(sec, v):
                mgr.on_vibration({"1-3": v, "10-3": v, "0-3": 350, "TS": "2026-11-17T03:00:00.000Z"},
                                 now=at(sec), mono=sec)

            # Stopped initially
            merged = {
                "8480-1": 1280, "8473-1": 0, "8465-1": 2, "8464-1": 314,
                "8481-1": 0, "8482-1": 0, "8448-1": 100, "8449-1": 1,
                "8471-1": 16, "8472-1": 32, "8467-1": 49408, "8211-1": 0,
            }
            mgr.on_elevator(merged, now=at(0.0), mono=0.0, packet_data={"ADDR": 1, "8480-1": 1280})
            self.assertTrue(mgr.seen_stopped)
            self.assertEqual(mgr.state, esl.IDLE)
            vib(0.5, 1)  # trước mẫu đứng yên cuối -> "pre"
            mgr.on_elevator(merged, now=at(1.0), mono=1.0, packet_data={"ADDR": 1, "8472-1": 32})
            vib(1.5, 2)  # giữa mẫu đứng yên cuối và mốc phát hiện chạy -> "start_window"

            # Start detected late: cabin already at raw floor 3, speed=3 (bit2=1), run_number still 100
            merged.update({"8480-1": 1285, "8473-1": 3, "8481-1": 65453, "8482-1": 50,
                           "8211-1": 1 << 5, "8465-1": 3, "8464-1": 700})
            mgr.on_elevator(merged, now=at(2.0), mono=2.0, packet_data={"ADDR": 1, "8480-1": 1285})
            self.assertEqual(mgr.state, esl.RUNNING)

            # Packet for car 2 must be ignored and NOT added to controller samples
            mgr.on_elevator({**merged, "8480-2": 1285}, now=at(3.0), mono=3.0,
                            packet_data={"ADDR": 2, "8480-2": 1285})
            self.assertEqual(len(mgr.session["controller"]), 1)

            # Mid-run vibration and controller update with late run_number=101 + overload
            vib(4.0, 5)
            merged.update({"8473-1": 1500, "8481-1": 137, "8482-1": 200, "8465-1": 6, "8464-1": 1818,
                           "8448-1": 101, "8471-1": 16 | (1 << 2)})
            mgr.on_elevator(merged, now=at(5.0), mono=5.0, packet_data={"ADDR": 1, "8448-1": 101})
            vib(6.5, 3)  # sau mẫu "đang chạy" cuối, trước mốc phát hiện dừng -> "stop_window"

            # Stop detected at raw floor 6
            merged.update({"8480-1": 1281, "8473-1": 0, "8481-1": 0, "8482-1": 0, "8471-1": 16})
            mgr.on_elevator(merged, now=at(8.0), mono=8.0, packet_data={"ADDR": 1, "8480-1": 1281})
            self.assertEqual(mgr.state, esl.CLOSING)
            vib(9.0, 0)  # post-roll

            # Past post-roll: SETTLING, vibration no longer attached
            mgr.tick(now=at(10.5), mono=10.5)
            self.assertEqual(mgr.state, esl.SETTLING)
            vib(11.0, 0)

            # Floor register catches up after the stop (raw 7 -> 0-based 6)
            merged.update({"8465-1": 7, "8464-1": 2320})
            mgr.on_elevator(merged, now=at(12.0), mono=12.0, packet_data={"ADDR": 1, "8465-1": 7})
            self.assertEqual(mgr.state, esl.SETTLING)

            # Past floor-settle (stop + 5 s = 13 s)
            mgr.tick(now=at(13.5), mono=13.5)
            self.assertEqual(mgr.state, esl.IDLE)

            files = sorted(f for f in os.listdir(tmpdir) if f.endswith(".json"))
            self.assertEqual(len(files), 1)
            # Ghi atomic không được để lại file tạm .tmp_*
            self.assertFalse(any(f.startswith(".tmp_") for f in os.listdir(tmpdir)))
            with open(os.path.join(tmpdir, files[0])) as f:
                s = json.load(f)

            self.assertEqual(s["car"], 1)
            self.assertEqual(s["direction"], "up")
            self.assertEqual(s["start_ms"], int(at(2.0).timestamp() * 1000))
            self.assertEqual(s["end_ms"], int(at(8.0).timestamp() * 1000))
            self.assertEqual(s["duration_s"], 6.0)
            self.assertEqual(s["start_uncertainty_s"], 1.0)
            self.assertEqual(s["stop_uncertainty_s"], 3.0)
            self.assertEqual(s["n_ctrl_run"], 2)
            # floor_from/height_from from the last stopped sample, not the late start packet
            self.assertEqual(s["floor_from"], 1)
            self.assertEqual(s["floor_from_label"], "1")
            self.assertEqual(s["floor_to"], 6)
            self.assertEqual(s["floor_to_label"], "6")
            self.assertEqual(s["height_from_cm"], 314)
            self.assertEqual(s["height_to_cm"], 2320)
            self.assertEqual(s["speed_max_mm_s"], 1500)
            self.assertEqual(s["current_max_abs"], 137)
            self.assertEqual(s["voltage_max"], 200)
            self.assertEqual(s["run_number_start"], (1 << 16) | 100)
            self.assertEqual(s["run_number"], (1 << 16) | 101)
            self.assertIsNone(s["run_counter_delta"])
            self.assertTrue(s["flags"]["overload"])
            self.assertEqual(s["traffic_flags"], esl.TrafficFlag.OVERLOAD)
            self.assertFalse(s["incomplete"])
            self.assertEqual([v["phase"] for v in s["vibration"]],
                             ["pre", "start_window", "run", "stop_window", "post"])
            self.assertTrue(all("t_ms" in v for v in s["vibration"]))
            # 2.0 open, 5.0 run, 8.0 stop, 12.0 settle (3.0 = car 2, ignored)
            self.assertEqual([c["t_ms"] for c in s["controller"]],
                             [int(at(x).timestamp() * 1000) for x in (2.0, 5.0, 8.0, 12.0)])
            # iot_core không publish khối lỗi 0x3000+ -> null
            self.assertEqual(s["fault"], {"total_start": None, "total_end": None,
                                          "current_end": None, "latest_code_end": None})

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

    def _run_one_trip(self, mgr, at, start, stop, floor_from_raw=2, floor_to_raw=5):
        base = {"8480-1": 1280, "8473-1": 0, "8465-1": floor_from_raw, "8464-1": 314}
        mgr.on_elevator(dict(base), now=at(start - 1.0), mono=start - 1.0)
        mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 900},
                        now=at(start), mono=start)
        mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 1400, "8465-1": floor_to_raw},
                        now=at(start + 2.0), mono=start + 2.0)
        stopped = {**base, "8465-1": floor_to_raw}
        mgr.on_elevator(stopped, now=at(stop), mono=stop)
        return stopped

    def test_new_trip_during_settling_finalizes_previous(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 17, 10, 10, 0))
            stopped = self._run_one_trip(mgr, at, start=1.0, stop=6.0)
            mgr.tick(now=at(9.0), mono=9.0)
            self.assertEqual(mgr.state, esl.SETTLING)
            # chuyến mới lúc 10 s (< stop + FLOOR_SETTLE_S = 11 s): phiên cũ chốt ngay, phiên mới mở
            self.assertLess(10.0, 6.0 + esl.FLOOR_SETTLE_S)
            mgr.on_elevator({**stopped, "8480-1": 1286, "8473-1": 500, "8465-1": 4},
                            now=at(10.0), mono=10.0)
            self.assertEqual(mgr.state, esl.RUNNING)
            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["end_ms"], int(at(6.0).timestamp() * 1000))
            self.assertEqual(sessions[0]["floor_to"], 4)
            # phiên mới: tầng xuất phát lấy từ mẫu đứng yên lúc 6 s (raw 5 -> 4), không phải raw 4
            self.assertEqual(mgr.session["floor_from"], 4)
            self.assertEqual(mgr.session["start_uncertainty_s"], 4.0)

    def test_resume_within_post_roll_merges_trip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 17, 10, 20, 0))
            stopped = self._run_one_trip(mgr, at, start=1.0, stop=6.0)
            mgr.on_vibration({"1-3": 4, "0-3": 350}, now=at(6.5), mono=6.5)
            mgr.on_elevator({**stopped, "8480-1": 1285, "8473-1": 300}, now=at(7.0), mono=7.0)
            self.assertEqual(mgr.state, esl.RUNNING)
            self.assertIsNone(mgr.session["stop_uncertainty_s"])
            self.assertEqual([v["phase"] for v in mgr.session["vibration"]], ["run"])
            mgr.on_elevator(stopped, now=at(9.0), mono=9.0)
            mgr.tick(now=at(20.0), mono=20.0)
            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["duration_s"], 8.0)
            self.assertEqual(sessions[0]["stop_uncertainty_s"], 2.0)

    def test_fast_reversal_in_closing_splits_into_two_sessions(self):
        """Đảo chiều nhanh (< POST_ROLL_S) trong pha CLOSING phải chốt phiên cũ và mở phiên mới."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 30, 13, 58, 0))

            def vib(sec, a):
                mgr.on_vibration({"10-3": a, "0-3": 420, "TS": "2026-11-30T06:58:00.000Z"},
                                 now=at(sec), mono=sec)

            # Đứng yên ở tầng 3 (raw 4)
            base = {"8480-1": 1280, "8473-1": 0, "8465-1": 4, "8464-1": 1194,
                    "8448-1": 519986 & 0xFFFF, "8449-1": 519986 >> 16}
            mgr.on_elevator(dict(base), now=at(0.0), mono=0.0)
            vib(0.5, 1)

            # Chuyến 1: chạy LÊN tầng 3 -> 6 (rn=519987)
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 236}, now=at(2.0), mono=2.0)
            vib(4.0, 3)
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 1506, "8465-1": 7, "8464-1": 2322,
                             "8448-1": 519987 & 0xFFFF, "8449-1": 519987 >> 16},
                            now=at(10.0), mono=10.0)
            vib(11.0, 2)

            # Dừng ở tầng 6 lúc t=12.0s (bit1=down, bit2=0) -> CLOSING
            stopped_f6 = {**base, "8480-1": 1282, "8473-1": 0, "8465-1": 7, "8464-1": 2322,
                          "8448-1": 519987 & 0xFFFF, "8449-1": 519987 >> 16}
            mgr.on_elevator(stopped_f6, now=at(12.0), mono=12.0)
            self.assertEqual(mgr.state, esl.CLOSING)
            vib(12.8, 1)

            # 1.7s sau (< POST_ROLL_S=2.0s): đảo chiều chạy XUỐNG 6 -> 3
            mgr.on_elevator({**stopped_f6, "8480-1": 1286, "8473-1": 30}, now=at(13.7), mono=13.7)
            self.assertEqual(mgr.state, esl.RUNNING)
            vib(16.0, 4)
            mgr.on_elevator({**stopped_f6, "8480-1": 1286, "8473-1": 1506, "8465-1": 4, "8464-1": 1194,
                             "8448-1": 519988 & 0xFFFF, "8449-1": 519988 >> 16},
                            now=at(20.0), mono=20.0)
            mgr.on_elevator({**base, "8480-1": 1280, "8473-1": 0, "8465-1": 4, "8464-1": 1194,
                             "8448-1": 519988 & 0xFFFF, "8449-1": 519988 >> 16},
                            now=at(24.0), mono=24.0)
            mgr.tick(now=at(35.0), mono=35.0)

            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 2)
            s1, s2 = sessions
            self.assertEqual((s1["direction"], s1["floor_from"], s1["floor_to"]), ("up", 3, 6))
            self.assertEqual((s2["direction"], s2["floor_from"], s2["floor_to"]), ("down", 6, 3))
            self.assertEqual(s1["run_number"], 519987)
            self.assertEqual(s2["run_number"], 519988)
            self.assertEqual(s2["run_counter_delta"], 1)
            self.assertAlmostEqual(s1["duration_s"], 10.0, places=2)
            self.assertAlmostEqual(s2["duration_s"], 10.3, places=2)
            self.assertAlmostEqual(s2["start_uncertainty_s"], 1.7, places=2)
            allowed = ["pre", "start_window", "run", "stop_window", "post"]
            for s in sessions:
                phases = [v["phase"] for v in s["vibration"]]
                self.assertEqual(phases, sorted(phases, key=allowed.index))

    def test_run_number_increment_in_closing_splits_same_direction_trips(self):
        """Cùng chiều nhưng run_number đã tăng trong CLOSING cũng phải tách phiên mới."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 30, 14, 0, 0))
            base = {"8480-1": 1280, "8473-1": 0, "8465-1": 2, "8464-1": 314,
                    "8448-1": 100, "8449-1": 1}
            mgr.on_elevator(dict(base), now=at(0.0), mono=0.0)
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 900, "8448-1": 101}, now=at(1.0), mono=1.0)
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 1400, "8465-1": 5, "8448-1": 101},
                            now=at(4.0), mono=4.0)
            mgr.on_elevator({**base, "8480-1": 1280, "8473-1": 0, "8465-1": 5, "8448-1": 101},
                            now=at(6.0), mono=6.0)
            self.assertEqual(mgr.state, esl.CLOSING)
            # 1.2s sau: chạy tiếp cùng chiều LÊN nhưng run_number đã tăng lên 102
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 600, "8465-1": 5, "8448-1": 102},
                            now=at(7.2), mono=7.2)
            mgr.on_elevator({**base, "8480-1": 1285, "8473-1": 1400, "8465-1": 8, "8448-1": 102},
                            now=at(10.0), mono=10.0)
            mgr.on_elevator({**base, "8480-1": 1280, "8473-1": 0, "8465-1": 8, "8448-1": 102},
                            now=at(12.0), mono=12.0)
            mgr.tick(now=at(25.0), mono=25.0)
            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 2)
            self.assertEqual((sessions[0]["floor_from"], sessions[0]["floor_to"]), (1, 4))
            self.assertEqual((sessions[1]["floor_from"], sessions[1]["floor_to"]), (4, 7))
            self.assertEqual(sessions[1]["run_counter_delta"], 1)

    def test_disconnect_during_settling_keeps_trip_complete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 17, 10, 30, 0))
            self._run_one_trip(mgr, at, start=1.0, stop=6.0)
            mgr.tick(now=at(9.0), mono=9.0)
            self.assertEqual(mgr.state, esl.SETTLING)
            mgr.on_disconnect(RuntimeError("socket dropped"), now=at(10.0))
            self.assertEqual(mgr.state, esl.IDLE)
            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 1)
            self.assertFalse(sessions[0]["incomplete"])
            self.assertFalse(sessions[0]["traffic_flags"] & esl.TrafficFlag.REGISTER_GAP)
            self.assertEqual(sessions[0]["end_ms"], int(at(6.0).timestamp() * 1000))

    def test_run_counter_rollover_with_split_packets(self):
        """8448 tràn 65535 -> 0 trong khi 8449 tới ở gói sau: run_counter_delta vẫn = 1."""
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 17, 11, 0, 0))
            merged = {"8480-1": 1280, "8473-1": 0, "8465-1": 2, "8448-1": 65533, "8449-1": 7}
            t = 0.0

            def send(delta, dt=1.0):
                nonlocal t
                t += dt
                merged.update(delta)
                mgr.on_elevator(dict(merged), now=at(t), mono=t,
                                packet_data={"ADDR": 1, **delta})

            send({})
            # ba chuyến: 65534, 65535, rồi tràn (8448=0 tới trước, 8449=8 tới ở gói sau)
            for lo, hi_late in ((65534, None), (65535, None), (0, 8)):
                send({"8480-1": 1285, "8473-1": 900})
                send({"8448-1": lo})
                if hi_late is not None:
                    send({"8473-1": 1400})          # gói có 8448 mới nhưng 8449 còn cũ
                    send({"8449-1": hi_late})
                send({"8480-1": 1280, "8473-1": 0}, dt=3.0)
                send({}, dt=esl.FLOOR_SETTLE_S + 1.0)
            mgr.tick(now=at(t + 20), mono=t + 20)
            sessions = read_sessions(tmpdir)
            self.assertEqual([s["run_number"] for s in sessions],
                             [(7 << 16) | 65534, (7 << 16) | 65535, 8 << 16])
            self.assertEqual([s["run_counter_delta"] for s in sessions], [None, 1, 1])
            # mẫu controller trong phiên cũng không có giá trị lệch 65536
            rns = [c["run_number"] for c in sessions[2]["controller"]]
            self.assertTrue(all(abs(x - (8 << 16)) <= 1 for x in rns), rns)

    def test_shutdown_flushes_open_sessions(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            at = at_factory(datetime(2026, 11, 17, 11, 30, 0))
            # đang chạy -> incomplete
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            mgr.on_elevator({"8480-1": 1280, "8465-1": 2}, now=at(0.0), mono=0.0)
            mgr.on_elevator({"8480-1": 1285, "8465-1": 2}, now=at(1.0), mono=1.0)
            mgr.shutdown(now=at(4.0))
            self.assertEqual(mgr.state, esl.IDLE)
            # đã dừng, đang chờ tầng -> trọn vẹn
            self._run_one_trip(mgr, at, start=11.0, stop=16.0)
            self.assertEqual(mgr.state, esl.CLOSING)
            mgr.shutdown(now=at(17.0))
            sessions = read_sessions(tmpdir)
            self.assertEqual(len(sessions), 2)
            self.assertTrue(sessions[0]["incomplete"])
            self.assertTrue(sessions[0]["traffic_flags"] & esl.TrafficFlag.REGISTER_GAP)
            self.assertEqual(sessions[0]["duration_s"], 3.0)
            self.assertFalse(sessions[1]["incomplete"])
            self.assertEqual(sessions[1]["duration_s"], 5.0)
            mgr.shutdown()  # gọi lại khi không có phiên: không làm gì
            self.assertEqual(len(read_sessions(tmpdir)), 2)

    def test_fault_fields_tracked_when_published(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            at = at_factory(datetime(2026, 11, 17, 10, 40, 0))
            base = {"8480-1": 1280, "8473-1": 0, "8465-1": 2, "12288-1": 15, "12290-1": 30}
            mgr.on_elevator(dict(base), now=at(0.0), mono=0.0)
            mgr.on_elevator({**base, "8480-1": 1285}, now=at(1.0), mono=1.0)
            mgr.on_elevator({**base, "8480-1": 1285 | (1 << 5), "12288-1": (1 << 8) | 16,
                             "12290-1": 42}, now=at(3.0), mono=3.0)
            mgr.on_elevator({**base, "12288-1": (1 << 8) | 16, "12290-1": 42},
                            now=at(5.0), mono=5.0)
            mgr.tick(now=at(20.0), mono=20.0)
            s = read_sessions(tmpdir)[0]
            self.assertEqual(s["fault"], {"total_start": 15, "total_end": 16,
                                          "current_end": 1, "latest_code_end": 42})
            self.assertTrue(s["flags"]["fault"])
            self.assertTrue(s["traffic_flags"] & esl.TrafficFlag.FAULT)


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
            # đủ dài để phiên cuối qua hết post-roll + floor-settle
            mgr.tick(now=datetime.fromtimestamp(last_wall + 15.0), mono=last_t + 15.0)
            with open(os.path.join(tmpdir, "index.csv"), newline="") as f:
                rows = list(csv.DictReader(f))
            return rows, read_sessions(tmpdir)

    def assert_floors_chain(self, sessions):
        """Cabin không di chuyển giữa hai chuyến: tầng đến chuyến trước = tầng đi chuyến sau."""
        for prev, cur in zip(sessions, sessions[1:]):
            self.assertEqual(prev["floor_to"], cur["floor_from"],
                             f"{prev['session_id']} -> {cur['session_id']}")

    def assert_timing_quality(self, sessions):
        for s in sessions:
            if s["incomplete"]:
                continue
            self.assertIsNotNone(s["start_uncertainty_s"], s["session_id"])
            self.assertGreater(s["start_uncertainty_s"], 0)
            self.assertIsNotNone(s["stop_uncertainty_s"], s["session_id"])
            self.assertGreater(s["stop_uncertainty_s"], 0)
            self.assertGreaterEqual(s["n_ctrl_run"], 1)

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
        self.assert_floors_chain(sessions)
        self.assert_timing_quality(sessions)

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
        self.assert_floors_chain(sessions)
        self.assert_timing_quality(sessions)
        # Ba chuyến trước đây sai tầng vì mốc phát hiện trễ / tầng cập nhật sau khi dừng:
        #   1->1 (thật 1->3), 4->6 (thật 3->6), 5->5 (thật 6->5)
        self.assertEqual((sessions[2]["floor_from"], sessions[2]["floor_to"]), (1, 3))
        self.assertEqual((sessions[3]["floor_from"], sessions[3]["floor_to"]), (3, 6))
        self.assertEqual((sessions[8]["floor_from"], sessions[8]["floor_to"]), (6, 5))

    def test_replay_live_car1_with_vibration(self):
        self.assertTrue(os.path.exists(LIVE_FIXTURE_PATH), f"Missing fixture: {LIVE_FIXTURE_PATH}")
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = esl.SessionManager(make_cfg(tmpdir, car=1))
            mgr.on_connect()
            state = {}
            last = None
            with open(LIVE_FIXTURE_PATH) as f:
                for line in f:
                    rec = json.loads(line)
                    if not rec.get("data"):
                        continue
                    last = rec
                    now = datetime.fromtimestamp(rec["wall"])
                    mgr.tick(now=now, mono=rec["t"])
                    merged = state.setdefault(rec["sn"], {})
                    merged.update(rec["data"])
                    if rec["sn"] == esl.VIB_SN:
                        mgr.on_vibration(merged, now=now, mono=rec["t"])
                    else:
                        mgr.on_elevator(merged, now=now, mono=rec["t"], packet_data=rec["data"])
            mgr.tick(now=datetime.fromtimestamp(last["wall"] + 15.0), mono=last["t"] + 15.0)
            sessions = read_sessions(tmpdir)
        # 10 lần bit2 bật trong bản ghi; lần cuối (t=580.7 s) còn đang chạy khi bản ghi kết thúc
        self.assertEqual(len(sessions), 9)
        self.assertTrue(all(not s["incomplete"] for s in sessions))
        self.assertEqual(sessions[0]["run_number"], (7 << 16) | 53485)
        self.assertTrue(all(s["run_counter_delta"] == 1 for s in sessions[1:]))
        self.assert_floors_chain(sessions)
        self.assert_timing_quality(sessions)
        allowed = ["pre", "start_window", "run", "stop_window", "post"]
        for s in sessions:
            phases = [v["phase"] for v in s["vibration"]]
            self.assertIn("run", phases, s["session_id"])
            # pha luôn theo đúng thứ tự thời gian
            self.assertEqual(phases, sorted(phases, key=allowed.index), s["session_id"])
            t = [v["t_ms"] for v in s["vibration"]]
            self.assertEqual(t, sorted(t))
            for v in s["vibration"]:
                if v["phase"] == "run":
                    self.assertGreaterEqual(v["t_ms"], s["start_ms"])
                    self.assertLessEqual(v["t_ms"], s["end_ms"])

    def test_logger_app_two_cars_one_connection(self):
        """Hai cabin trên một kết nối: VS01 chỉ vào car 1, mỗi cabin một thư mục."""
        with tempfile.TemporaryDirectory() as tmpdir:
            args = SimpleNamespace(**vars(make_cfg(tmpdir)))
            args.cars = [1, 2]
            args.vib_car = 1
            args.vib_sn, args.vib_level = esl.VIB_SN, esl.VIB_LEVEL
            args.elev_sn, args.elev_level = esl.ELEV_SN, esl.ELEV_LEVEL
            app = esl.LoggerApp(args)
            self.assertEqual([s["sn"] for s in app.subscriptions()], [esl.VIB_SN, esl.ELEV_SN])
            app.on_connect()
            state = {}
            last = None
            with open(LIVE_FIXTURE_PATH) as f:
                for line in f:
                    rec = json.loads(line)
                    if not rec.get("data"):
                        continue
                    last = rec
                    now = datetime.fromtimestamp(rec["wall"])
                    app.tick(now=now, mono=rec["t"])
                    merged = state.setdefault(rec["sn"], {})
                    merged.update(rec["data"])
                    app.on_data(rec["sn"], merged, packet_data=rec["data"], now=now, mono=rec["t"])
            app.tick(now=datetime.fromtimestamp(last["wall"] + 15.0), mono=last["t"] + 15.0)
            car1 = read_sessions(os.path.join(tmpdir, "car1"))
            car2 = read_sessions(os.path.join(tmpdir, "car2"))
            self.assertTrue(os.path.exists(os.path.join(tmpdir, "car2", "index.csv")))
        self.assertEqual(len(car1), 9)
        self.assertEqual(len(car2), 9)
        self.assertTrue(all(s["car"] == 1 and s["vibration"] for s in car1))
        self.assertTrue(all(s["car"] == 2 and not s["vibration"] for s in car2))
        self.assertTrue(all(s["run_counter_delta"] == 1 for s in car2[1:]))
        self.assert_floors_chain(car2)

    def test_logger_app_without_vibration(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args = SimpleNamespace(**vars(make_cfg(tmpdir)))
            args.cars, args.vib_car = [2], 1      # VS01 không thuộc cabin nào được theo dõi
            args.vib_sn, args.vib_level = esl.VIB_SN, esl.VIB_LEVEL
            args.elev_sn, args.elev_level = esl.ELEV_SN, esl.ELEV_LEVEL
            app = esl.LoggerApp(args)
            self.assertIsNone(app.vib_manager)
            self.assertEqual([s["sn"] for s in app.subscriptions()], [esl.ELEV_SN])
            app.on_data(esl.VIB_SN, {"1-3": 5})  # bị bỏ qua, không lỗi


if __name__ == "__main__":
    unittest.main()
