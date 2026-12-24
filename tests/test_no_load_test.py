#!/usr/bin/env python3
"""Unit tests cơ bản cho `scripts/no_load_test.py` (73 thanh ghi, không ghi data/sessions/)."""

import csv
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "scripts" / "no_load_test.py"

_SPEC = importlib.util.spec_from_file_location("no_load_test", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
nlt = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(nlt)


def _make_73_merged(
    car1_vals: dict[int, int],
    car2_vals: dict[int, int],
) -> dict[str, int]:
    """Tạo snapshot đủ 73 thanh ghi cho cả Car 1 (-1) và Car 2 (-2)."""
    base_regs = [
        7, 513, 514, 515, 516, 517, 778, 1025, 1028, 1029, 1032, 1033, 1045, 1047, 1048, 1057,
        8193, 8211, 8215, 8225, 8448, 8449, 8450, 8451, 8464, 8465, 8467, 8468, 8471, 8472, 8473,
        8480, 8481, 8482,
    ]
    while len(base_regs) < 73:
        cand = 1100 + len(base_regs)
        if cand not in base_regs:
            base_regs.append(cand)
    merged: dict[str, int] = {}
    for r in base_regs:
        merged[f"{r}-1"] = car1_vals.get(r, 100 if r == 7 else 0)
        merged[f"{r}-2"] = car2_vals.get(r, 60 if r == 7 else 0)
    return merged


class TestNoLoadTestScript(unittest.TestCase):
    def test_to_signed16_and_compare_all_73_registers(self):
        self.assertIsNone(nlt.to_signed16(None))
        self.assertEqual(nlt.to_signed16(200), 200)
        self.assertEqual(nlt.to_signed16(65420), -116)
        self.assertEqual(nlt.to_signed16(32768), -32768)

        p1 = _make_73_merged({7: 80, 8481: 65420, 8473: 1506}, {7: 60, 8481: 28, 8473: 1506})
        p2 = _make_73_merged({7: 80, 8481: 65400, 8473: 1506}, {7: 60, 8481: 35, 8473: 1506})
        packets = [
            {"t_ms": 1000, "sn": nlt.DEFAULT_ELEV_SN, "merged": p1},
            {"t_ms": 2000, "sn": nlt.DEFAULT_ELEV_SN, "merged": p2},
        ]
        rows, reg_nums = nlt.compare_all_73_registers(packets)
        self.assertEqual(len(reg_nums), 73)
        self.assertEqual(len(rows), 73)

        by_reg = {r["reg"]: r for r in rows}
        self.assertTrue(by_reg[7]["differs"])
        self.assertFalse(by_reg[7]["is_dynamic"])
        self.assertTrue(by_reg[8481]["is_dynamic"])
        self.assertEqual(by_reg[8481]["c1_init"], -116)
        self.assertEqual(by_reg[8481]["c2_init"], 28)

    def test_replay_summarize_and_export_without_touching_data_sessions(self):
        sessions_dir = ROOT / "data" / "sessions"
        existed_before = sessions_dir.exists()

        packets = []
        base_ms = 1797542000000  # 2026-12-17 mock timestamps

        def add_sc(offset_s: float, c1: dict[int, int], c2: dict[int, int]) -> None:
            t_ms = base_ms + int(offset_s * 1000)
            from datetime import datetime
            t_wall = datetime.fromtimestamp(t_ms / 1000.0).isoformat(timespec="milliseconds")
            packets.append({
                "t_ms": t_ms,
                "t_wall": t_wall,
                "t_mono": 100.0 + offset_s,
                "sn": nlt.DEFAULT_ELEV_SN,
                "delta": None,
                "merged": _make_73_merged(c1, c2),
            })

        def add_vs01(offset_s: float, temp: float = 43.0, vy: float = 0.2, ay: float = 0.4) -> None:
            t_ms = base_ms + int(offset_s * 1000)
            from datetime import datetime
            t_wall = datetime.fromtimestamp(t_ms / 1000.0).isoformat(timespec="milliseconds")
            packets.append({
                "t_ms": t_ms,
                "t_wall": t_wall,
                "t_mono": 100.0 + offset_s,
                "sn": nlt.DEFAULT_VIB_SN,
                "delta": None,
                "merged": {
                    "temp": int(temp * 10),
                    "vx": 1, "vy": int(vy * 10), "vz": 1,
                    "ax": 2, "ay": int(ay * 10), "az": 1,
                    "px": 3, "py": 4, "pz": 2,
                },
            })

        # Chuyến Car 1 B->9 (up, regen âm -116 raw) và Car 2 B->9 (up, dương +28 raw)
        # bit0=Up(1), bit1=Down(2), bit2=Run(4) -> Up+Run=5, Down+Run=6, Idle=0
        c1_idle = {8448: 100, 8449: 8, 8464: 0, 8465: 1, 8473: 0, 8480: 0, 8481: 0, 8482: 0}
        c2_idle = {8448: 200, 8449: 2, 8464: 0, 8465: 1, 8473: 0, 8480: 0, 8481: 0, 8482: 0}
        add_sc(0.0, c1_idle, c2_idle)
        add_vs01(0.5)

        for step in range(1, 7):
            h = step * 550
            fl = 1 + step if step < 6 else 10  # 10 = tầng 9
            add_sc(
                step * 1.0,
                {8448: 101, 8449: 8, 8464: h, 8465: fl, 8473: 1506, 8480: 5, 8481: 65420, 8482: 185},
                {8448: 201, 8449: 2, 8464: h, 8465: fl, 8473: 1506, 8480: 5, 8481: 28, 8482: 191},
            )
            add_vs01(step * 1.0 + 0.3)

        add_sc(
            7.5,
            {8448: 101, 8449: 8, 8464: 3449, 8465: 10, 8473: 0, 8480: 0, 8481: 0, 8482: 0},
            {8448: 201, 8449: 2, 8464: 3449, 8465: 10, 8473: 0, 8480: 0, 8481: 0, 8482: 0},
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out = Path(tmpdir)
            raw_path = out / "raw_packets.jsonl"
            raw_path.write_text(
                "\n".join(json.dumps(p) for p in packets) + "\n",
                encoding="utf-8",
            )
            loaded = nlt.load_raw_packets(raw_path)
            self.assertEqual(len(loaded), len(packets))

            trips, merged_by_tms = nlt.replay_sessions_from_raw(loaded)
            self.assertEqual(len(trips), 2)
            selected = nlt.select_target_trips(trips)
            self.assertIsNotNone(selected[(1, "up")])
            self.assertIsNotNone(selected[(2, "up")])

            sm1 = nlt.summarize_trip(selected[(1, "up")])
            sm2 = nlt.summarize_trip(selected[(2, "up")])
            self.assertLess(sm1["curr_cruise_signed_mean"], 0.0)
            self.assertGreater(sm2["curr_cruise_signed_mean"], 0.0)
            self.assertGreater(sm1["n_vib_run"], 0)

            reg_rows, reg_nums = nlt.compare_all_73_registers(loaded)
            s_csv, k_csv, a73_csv = nlt.write_csv_files(out, trips, selected, merged_by_tms, reg_nums)
            md_path = nlt.write_markdown_report(out, trips, selected, reg_rows, len(loaded))

            self.assertTrue(s_csv.exists() and k_csv.exists() and a73_csv.exists() and md_path.exists())
            with a73_csv.open("r", encoding="utf-8-sig") as f:
                header = next(csv.reader(f))
            reg_cols = [c for c in header if c.startswith("reg_")]
            self.assertEqual(len(reg_cols), 73)
            self.assertIn("Báo cáo Thử nghiệm Chạy Không tải", md_path.read_text(encoding="utf-8"))

        if not existed_before:
            self.assertFalse(sessions_dir.exists())


if __name__ == "__main__":
    unittest.main()
