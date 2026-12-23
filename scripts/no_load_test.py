#!/usr/bin/env python3
"""Thu thập live toàn bộ 73 thanh ghi SmartCabin (+ ES-VS-01) và xuất báo cáo chạy thử không tải B<->9.

Thuần Python stdlib (tái dùng `SocketIOClient` và `LoggerApp` của dự án) + Chromium headless
để xuất ảnh PNG so sánh waveform. Hoàn toàn tách biệt, không ảnh hưởng `elevator-logger.service`
và không ghi vào `data/sessions/`.

Cách dùng:
  1) Ghi live nền (mở trước khi ra thang chạy thử):
     .venv/bin/python scripts/no_load_test.py record --outdir data/no_load_tests/2026-12-17_no_load

  2) Sau khi chạy xong 2 thang B->9 & 9->B, dừng ghi (SIGTERM/Ctrl+C) rồi xuất trọn bộ báo cáo + zip:
     .venv/bin/python scripts/no_load_test.py export --outdir data/no_load_tests/2026-12-17_no_load
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from elevator_pdm.collector.es_vs_01_ws import decode as decode_vib
from elevator_pdm.collector.session_logger import (
    DEFAULT_URL,
    ELEV_LEVEL as DEFAULT_ELEV_LEVEL,
    ELEV_SN as DEFAULT_ELEV_SN,
    VIB_LEVEL as DEFAULT_VIB_LEVEL,
    VIB_SN as DEFAULT_VIB_SN,
    LoggerApp,
    TrafficFlag,
    decode_elevator,
    format_floor_label,
    packet_touches_car,
)
from elevator_pdm.collector.socketio_client import SocketIOClient


# Bản đồ ý nghĩa các thanh ghi SmartCabin đã biết từ docs/Address_Elevator.md & đối chiếu nhãn máy Fuji FJ01-B
KNOWN_REG_INFO: dict[int, tuple[str, str]] = {
    513: ("0x0201", "Công suất định mức motor (÷10 -> 15.9 kW)"),
    514: ("0x0202", "Tần số định mức motor (÷100 -> 47.80 Hz)"),
    515: ("0x0203", "Tốc độ vòng quay định mức motor (191 rpm)"),
    516: ("0x0204", "Điện áp định mức motor (380 V)"),
    517: ("0x0205", "Dòng điện định mức motor In (÷10 -> 37.0 A)"),
    8211: ("U0.13", "Gọi tầng trong cabin (1..16 bitmask)"),
    8215: ("U0.17", "Gọi tầng ngoài chiều lên (1..16 bitmask)"),
    8225: ("U0.21", "Gọi tầng ngoài chiều xuống (1..16 bitmask)"),
    8448: ("U1.00", "Bộ đếm chuyến - word thấp (Run number low)"),
    8449: ("U1.01", "Bộ đếm chuyến - word cao (Run number high)"),
    8464: ("U1.10", "Chiều cao cabin (cm, ÷100 -> m)"),
    8465: ("U1.11", "Tầng hiện tại (1-based: 1=B, 2=1..10=9)"),
    8467: ("U1.13", "Trạng thái bằng tầng (bit 14 = leveling)"),
    8468: ("U1.14", "Đầu vào an toàn (bit7 Safety, bit8 Hall, bit9 Car door)"),
    8471: ("U1.17", "Đầu vào CTB (bit2 Overload, bit3 OpenLimit, bit4 CloseLimit)"),
    8472: ("U1.18", "Đầu ra cửa (bit5 OpenCmd, bit6 CloseCmd)"),
    8473: ("U1.19", "Tốc độ chạy hiện tại (mm/s)"),
    8480: ("U1.20", "Trạng thái hoạt động (bit0 Up, bit1 Down, bit2 Run, bit3 Maint, bit5 Fault, bit6 Park, bit7 Fire, bit11 Indep)"),
    8481: ("U1.21", "Dòng điện hiện tại (signed int16 raw; nghi scale 0.1 A)"),
    8482: ("U1.22", "Điện áp hiện tại (uint16 raw)"),
}


def to_signed16(val: Any) -> int | None:
    if val is None:
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv - 65536 if iv >= 32768 else iv


def _make_logger_args(outdir: Path, url: str = DEFAULT_URL) -> argparse.Namespace:
    return argparse.Namespace(
        url=url,
        path="/socket.io/",
        insecure=False,
        timeout=30.0,
        reconnect=3.0,
        elev_sn=DEFAULT_ELEV_SN,
        elev_level=DEFAULT_ELEV_LEVEL,
        vib_sn=DEFAULT_VIB_SN,
        vib_level=DEFAULT_VIB_LEVEL,
        cars=[1, 2],
        vib_car=1,
        nguong_chay=0.0,
        min_duration=1.5,
        debounce=0.8,
        pre_roll=2.0,
        post_roll=2.0,
        start_window_max=5.0,
        floor_settle=5.0,
        floor_min=0,
        floor_max=9,
        outdir=str(outdir),
    )


def _flag_names(flags_dict: dict[str, Any] | None) -> str:
    if not flags_dict:
        return "NORMAL"
    active = [k.upper() for k, v in flags_dict.items() if v]
    return ",".join(active) if active else "NORMAL"


def cmd_record(args: argparse.Namespace) -> int:
    """Ghi live toàn bộ gói Socket.IO (delta + full 73 thanh ghi merged) vào raw_packets.jsonl."""
    outdir = Path(args.outdir).resolve()
    outdir.mkdir(parents=True, exist_ok=True)
    raw_path = outdir / "raw_packets.jsonl"
    sess_dir = outdir / "live_sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)

    app = LoggerApp(_make_logger_args(sess_dir, url=args.url))
    subs = app.subscriptions()

    lock = threading.Lock()
    stop_event = threading.Event()
    pkt_counts = {DEFAULT_ELEV_SN: 0, DEFAULT_VIB_SN: 0}
    raw_f = open(raw_path, "a", encoding="utf-8")

    # Theo dõi danh sách chuyến đã chốt trong live_sessions để in tiến độ rõ ràng
    seen_files: set[str] = set()
    targets_done = {
        (1, "up"): False,
        (1, "down"): False,
        (2, "up"): False,
        (2, "down"): False,
    }

    def check_new_sessions() -> None:
        for car in (1, 2):
            cdir = sess_dir / f"car{car}"
            if not cdir.exists():
                continue
            for p in sorted(cdir.glob("*.json")):
                if p.name.startswith(".tmp_") or str(p) in seen_files:
                    continue
                seen_files.add(str(p))
                try:
                    s = json.loads(p.read_text(encoding="utf-8"))
                except Exception:
                    continue
                ff = s.get("floor_from_label")
                ft = s.get("floor_to_label")
                d = s.get("direction")
                dur = s.get("duration_s")
                imax = s.get("current_max_abs")
                inc = s.get("incomplete")
                fl = _flag_names(s.get("flags"))
                tag = ""
                if ff == "B" and ft == "9" and d == "up" and not inc:
                    targets_done[(car, "up")] = True
                    tag = "  <== [OK TARGET B->9]"
                elif ff == "9" and ft == "B" and d == "down" and not inc:
                    targets_done[(car, "down")] = True
                    tag = "  <== [OK TARGET 9->B]"
                print(
                    f"[TRIP] Car {car} {ff}->{ft} [{d}] dur={dur}s "
                    f"I_max={imax} flags={fl} inc={inc}{tag}",
                    flush=True,
                )
                status_str = " | ".join(
                    f"C{c} {'B->9' if dr=='up' else '9->B'}:{'OK' if ok else '..'}"
                    for (c, dr), ok in targets_done.items()
                )
                print(f"[STATUS] {status_str}", flush=True)

    client_holder: dict[str, SocketIOClient | None] = {"client": None}

    def on_connect() -> None:
        print(
            f"[CONNECTED] {args.url} | đã subscribe SmartCabin ({DEFAULT_ELEV_SN}) + VS01 ({DEFAULT_VIB_SN})",
            flush=True,
        )
        app.on_connect()

    def on_disconnect(exc: Exception) -> None:
        print(f"[DISCONNECT] {exc}", flush=True)
        app.on_disconnect(exc)

    def on_data(sn: str, level: str, merged: dict[str, Any]) -> None:
        now_dt = datetime.now()
        mono = time.monotonic()
        t_ms = int(now_dt.timestamp() * 1000)
        cli = client_holder["client"]
        pkt = cli.last_packet if cli is not None else None
        delta = pkt.get("data") if isinstance(pkt, dict) else None
        merged_copy = dict(merged)

        rec = {
            "t_ms": t_ms,
            "t_wall": now_dt.isoformat(timespec="milliseconds"),
            "t_mono": round(mono, 4),
            "sn": sn,
            "level": level,
            "delta": delta,
            "merged": merged_copy,
        }
        with lock:
            raw_f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            raw_f.flush()
            pkt_counts[sn] = pkt_counts.get(sn, 0) + 1
            if pkt_counts[sn] == 1:
                if sn == DEFAULT_ELEV_SN:
                    n_c1 = sum(1 for k in merged_copy if k.endswith("-1"))
                    n_c2 = sum(1 for k in merged_copy if k.endswith("-2"))
                    c1 = decode_elevator(merged_copy, 1)
                    c2 = decode_elevator(merged_copy, 2)
                    print(
                        f"[INIT SmartCabin] {n_c1} thanh ghi Car 1 (tầng {c1['floor_label']}, rn={c1['run_number']}), "
                        f"{n_c2} thanh ghi Car 2 (tầng {c2['floor_label']}, rn={c2['run_number']})",
                        flush=True,
                    )
                elif sn == DEFAULT_VIB_SN:
                    vb = decode_vib(merged_copy)
                    print(
                        f"[INIT VS01] temp={vb.get('temp')}°C, vx={vb.get('vx')}, vy={vb.get('vy')}, vz={vb.get('vz')}",
                        flush=True,
                    )

        app.on_data(sn, merged_copy, packet_data=delta, now=now_dt, mono=mono)
        check_new_sessions()

    client = SocketIOClient(
        url=args.url,
        subscriptions=subs,
        on_data=on_data,
        insecure=args.insecure,
        timeout=30.0,
        on_connect=on_connect,
        on_disconnect=on_disconnect,
    )
    client_holder["client"] = client

    def ticker() -> None:
        while not stop_event.wait(0.25):
            app.tick()
            check_new_sessions()

    t_tick = threading.Thread(target=ticker, daemon=True)
    t_tick.start()

    def handle_stop(signum: int, _frame: Any) -> None:
        print(f"\n[STOP] Nhận tín hiệu {signum}, đang chốt phiên & đóng file...", flush=True)
        stop_event.set()
        client.stop()

    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    print(f"[RECORD] Đang lưu dữ liệu thô tại: {raw_path}", flush=True)
    try:
        client.run_forever(reconnect=3.0)
    finally:
        stop_event.set()
        app.shutdown()
        check_new_sessions()
        with lock:
            raw_f.flush()
            os.fsync(raw_f.fileno())
            raw_f.close()
        print(
            f"[DONE] Đã đóng ghi an toàn. Gói SmartCabin={pkt_counts.get(DEFAULT_ELEV_SN, 0)}, "
            f"VS01={pkt_counts.get(DEFAULT_VIB_SN, 0)}",
            flush=True,
        )
    return 0


# ---------------------------------------------------------------------------
# Replay & Phân tích xuất báo cáo
# ---------------------------------------------------------------------------


def load_raw_packets(raw_path: Path) -> list[dict[str, Any]]:
    packets: list[dict[str, Any]] = []
    with open(raw_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            packets.append(json.loads(line))
    return packets


def replay_sessions_from_raw(
    packets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Replay toàn bộ raw_packets.jsonl qua LoggerApp để tách phiên chuẩn & giữ snapshot 73 thanh ghi."""
    with tempfile.TemporaryDirectory(prefix="noload_replay_") as tmpdir:
        tmp_path = Path(tmpdir)
        app = LoggerApp(_make_logger_args(tmp_path))

        # Lưu ánh xạ t_ms -> merged dict để gán đủ 73 thanh ghi cho từng mẫu trong chuyến
        merged_by_tms: dict[int, dict[str, Any]] = {}
        fallback_state: dict[str, dict[str, Any]] = {}
        first_smartcabin_merged: dict[str, Any] = {}
        last_mono: float | None = None
        last_dt: datetime | None = None

        for idx, rec in enumerate(packets):
            sn = rec["sn"]
            if "merged" in rec and isinstance(rec["merged"], dict):
                merged = rec["merged"]
                delta = rec.get("delta")
            else:
                delta = rec.get("data") or {}
                st = fallback_state.setdefault(sn, {})
                st.update(delta)
                merged = dict(st)
            if "t_wall" in rec and isinstance(rec["t_wall"], str):
                dt = datetime.fromisoformat(rec["t_wall"])
            elif "wall" in rec:
                w = rec["wall"]
                dt = datetime.fromisoformat(w) if isinstance(w, str) else datetime.fromtimestamp(float(w))
            else:
                dt = datetime.fromtimestamp(rec["t_ms"] / 1000.0)
            mono = float(rec.get("t_mono", rec.get("t", idx * 0.5)))
            t_ms = int(rec.get("t_ms", int(dt.timestamp() * 1000)))

            # Đẩy tick theo từng bước 0.5s nếu khoảng cách thời gian dài để CLOSING/SETTLING chốt đúng lúc
            if last_mono is not None and mono - last_mono > 0.5:
                step = last_mono + 0.5
                while step < mono:
                    app.tick(now=dt, mono=step)
                    step += 0.5

            if sn == DEFAULT_ELEV_SN:
                if not first_smartcabin_merged:
                    first_smartcabin_merged = dict(merged)
                merged_by_tms[t_ms] = dict(merged)

            app.on_data(sn, merged, packet_data=delta, now=dt, mono=mono)
            last_mono = mono
            last_dt = dt

        if last_mono is not None and last_dt is not None:
            for extra in (1.0, 2.5, 4.0, 6.0, 8.0):
                app.tick(now=last_dt, mono=last_mono + extra)
            app.shutdown(now=last_dt)

        trips: list[dict[str, Any]] = []
        for car in (1, 2):
            cdir = tmp_path / f"car{car}"
            if not cdir.exists():
                continue
            for p in sorted(cdir.glob("*.json")):
                if p.name.startswith(".tmp_"):
                    continue
                s = json.loads(p.read_text(encoding="utf-8"))
                s["_filename"] = p.name
                trips.append(s)

    trips.sort(key=lambda x: (x.get("start_ms") or 0, x.get("car") or 0))
    return trips, merged_by_tms


def _mean(vals: list[float]) -> float | None:
    return (sum(vals) / len(vals)) if vals else None


def _median(vals: list[float]) -> float | None:
    if not vals:
        return None
    sv = sorted(vals)
    m = len(sv) // 2
    return sv[m] if len(sv) % 2 == 1 else (sv[m - 1] + sv[m]) / 2.0


def _rms(vals: list[float]) -> float | None:
    if not vals:
        return None
    return math.sqrt(sum(v * v for v in vals) / len(vals))


def summarize_trip(s: dict[str, Any]) -> dict[str, Any]:
    """Tính đầy đủ các chỉ số kỹ thuật cho một phiên chạy."""
    ctrl = s.get("controller") or []
    run_ctrl = [c for c in ctrl if c.get("running")]

    speeds = [float(c["speed_mm_s"]) for c in run_ctrl if c.get("speed_mm_s") is not None]
    speed_max = max(speeds) if speeds else (float(s["speed_max_mm_s"]) if s.get("speed_max_mm_s") is not None else None)

    currs_signed = [float(c["current_raw"]) for c in run_ctrl if c.get("current_raw") is not None]
    currs_abs = [abs(v) for v in currs_signed]

    # Dòng điện pha chạy ổn định tốc độ (cruise: speed >= 85% speed_max, >= 500 mm/s)
    cruise_signed: list[float] = []
    cruise_volt: list[float] = []
    if speed_max is not None and speed_max >= 500.0:
        v_thr = 0.85 * speed_max
        for c in run_ctrl:
            sp = c.get("speed_mm_s")
            if sp is not None and float(sp) >= v_thr:
                if c.get("current_raw") is not None:
                    cruise_signed.append(float(c["current_raw"]))
                if c.get("voltage_raw") is not None:
                    cruise_volt.append(float(c["voltage_raw"]))

    volts = [float(c["voltage_raw"]) for c in run_ctrl if c.get("voltage_raw") is not None]

    # Rung & nhiệt độ ES-VS-01 (chỉ lọc phase == "run" cho rung chạy; nhiệt lấy toàn chuyến)
    vib_all = s.get("vibration") or []
    vib_run = [v for v in vib_all if v.get("phase") == "run"]

    def _v_list(arr: list[dict[str, Any]], key: str) -> list[float]:
        return [float(x[key]) for x in arr if x.get(key) is not None]

    temps = _v_list(vib_all, "temp")
    v_mags = [
        math.sqrt((v.get("vx") or 0.0) ** 2 + (v.get("vy") or 0.0) ** 2 + (v.get("vz") or 0.0) ** 2)
        for v in vib_run
        if v.get("vx") is not None or v.get("vy") is not None or v.get("vz") is not None
    ]
    a_mags = [
        math.sqrt((v.get("ax") or 0.0) ** 2 + (v.get("ay") or 0.0) ** 2 + (v.get("az") or 0.0) ** 2)
        for v in vib_run
        if v.get("ax") is not None or v.get("ay") is not None or v.get("az") is not None
    ]
    p_mags = [
        math.sqrt((v.get("px") or 0.0) ** 2 + (v.get("py") or 0.0) ** 2 + (v.get("pz") or 0.0) ** 2)
        for v in vib_run
        if v.get("px") is not None or v.get("py") is not None or v.get("pz") is not None
    ]

    ff = s.get("floor_from_label") or format_floor_label(s.get("floor_from"))
    ft = s.get("floor_to_label") or format_floor_label(s.get("floor_to"))
    h_from = s.get("height_from_cm")
    h_to = s.get("height_to_cm")
    h_delta = (h_to - h_from) if (h_from is not None and h_to is not None) else None

    return {
        "session_id": s["session_id"],
        "car": int(s["car"]),
        "direction": s.get("direction"),
        "route": f"{ff}->{ft}",
        "floor_from": ff,
        "floor_to": ft,
        "start_local": s.get("start_local"),
        "end_local": s.get("end_local"),
        "duration_s": s.get("duration_s"),
        "start_uncertainty_s": s.get("start_uncertainty_s"),
        "stop_uncertainty_s": s.get("stop_uncertainty_s"),
        "height_from_cm": h_from,
        "height_to_cm": h_to,
        "height_delta_cm": h_delta,
        "run_number": s.get("run_number"),
        "n_ctrl_run": len(run_ctrl),
        "n_vib_run": len(vib_run),
        "flags": _flag_names(s.get("flags")),
        "traffic_flags": s.get("traffic_flags", 0),
        "incomplete": bool(s.get("incomplete")),
        "speed_max_mm_s": speed_max,
        "speed_mean_mm_s": _mean(speeds),
        "curr_signed_min": min(currs_signed) if currs_signed else None,
        "curr_signed_mean": _mean(currs_signed),
        "curr_signed_median": _median(currs_signed),
        "curr_signed_max": max(currs_signed) if currs_signed else None,
        "curr_cruise_signed_mean": _mean(cruise_signed),
        "curr_cruise_abs_mean": _mean([abs(v) for v in cruise_signed]),
        "curr_abs_mean": _mean(currs_abs),
        "curr_rms": _rms(currs_signed),
        "curr_abs_max": max(currs_abs) if currs_abs else None,
        "n_cruise_samples": len(cruise_signed),
        "volt_mean": _mean(volts),
        "volt_cruise_mean": _mean(cruise_volt),
        "volt_max": max(volts) if volts else None,
        "temp_mean": _mean(temps),
        "temp_max": max(temps) if temps else None,
        "vx_max": max(_v_list(vib_run, "vx"), default=None),
        "vy_max": max(_v_list(vib_run, "vy"), default=None),
        "vz_max": max(_v_list(vib_run, "vz"), default=None),
        "vib_v_mag_max": max(v_mags) if v_mags else None,
        "ax_max": max(_v_list(vib_run, "ax"), default=None),
        "ay_max": max(_v_list(vib_run, "ay"), default=None),
        "az_max": max(_v_list(vib_run, "az"), default=None),
        "vib_a_mag_max": max(a_mags) if a_mags else None,
        "vib_p_mag_max": max(p_mags) if p_mags else None,
    }


def select_target_trips(
    trips: list[dict[str, Any]],
) -> dict[tuple[int, str], dict[str, Any] | None]:
    """Chọn 4 chuyến chạy dài không tải đại diện (ưu tiên B->9 / 9->B; fallback chuyến dài nhất từ/tới B)."""
    selected: dict[tuple[int, str], dict[str, Any] | None] = {
        (1, "up"): None,
        (1, "down"): None,
        (2, "up"): None,
        (2, "down"): None,
    }
    for car in (1, 2):
        for direction, f_from, f_to in (("up", 0, 9), ("down", 9, 0)):
            exact = [
                s
                for s in trips
                if int(s["car"]) == car
                and s.get("direction") == direction
                and s.get("floor_from") == f_from
                and s.get("floor_to") == f_to
                and not s.get("incomplete")
            ]
            clean_exact = [s for s in exact if int(s.get("traffic_flags") or 0) == 0]
            pool = clean_exact if clean_exact else exact
            if pool:
                selected[(car, direction)] = pool[-1]
                continue

            # Fallback: nếu thang dừng chuyển tiếp (vd. Car 2 dừng tầng 8 -> B->8 / 8->B),
            # chọn chuyến sạch dài nhất cùng chiều (ưu tiên đi từ B khi lên, về B khi xuống)
            same_dir = [
                s
                for s in trips
                if int(s["car"]) == car
                and s.get("direction") == direction
                and not s.get("incomplete")
                and s.get("floor_from") is not None
                and s.get("floor_to") is not None
                and abs(int(s["floor_to"]) - int(s["floor_from"])) >= 5
            ]
            clean_dir = [s for s in same_dir if int(s.get("traffic_flags") or 0) == 0]
            fb_pool = clean_dir if clean_dir else same_dir
            if fb_pool:
                # Ưu tiên quãng đường tầng lớn nhất, cùng quãng đường lấy chuyến mới nhất
                best_span = max(abs(int(s["floor_to"]) - int(s["floor_from"])) for s in fb_pool)
                best_trips = [s for s in fb_pool if abs(int(s["floor_to"]) - int(s["floor_from"])) == best_span]
                selected[(car, direction)] = best_trips[-1]
    return selected


def compare_all_73_registers(
    packets: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[int]]:
    """So sánh toàn bộ 73 thanh ghi SmartCabin giữa Car 1 (-1) và Car 2 (-2) trong suốt đợt đo."""
    sc_packets = [
        rec.get("merged") or rec.get("data") or {}
        for rec in packets
        if rec.get("sn") == DEFAULT_ELEV_SN
    ]
    if not sc_packets:
        return [], []

    reg_nums = sorted(
        {
            int(k.split("-")[0])
            for m in sc_packets
            for k in m.keys()
            if k.endswith("-1") or k.endswith("-2")
        }
    )

    first_m = sc_packets[0]
    rows: list[dict[str, Any]] = []
    for reg in reg_nums:
        k1, k2 = f"{reg}-1", f"{reg}-2"
        vals1 = [m[k1] for m in sc_packets if k1 in m and m[k1] is not None]
        vals2 = [m[k2] for m in sc_packets if k2 in m and m[k2] is not None]

        def _stats(vals: list[Any], is_signed: bool = False) -> tuple[Any, Any, Any, bool]:
            if not vals:
                return None, None, None, False
            conv = [to_signed16(v) if is_signed else v for v in vals]
            nums = [v for v in conv if isinstance(v, (int, float))]
            init_v = conv[0]
            changed = len(set(conv)) > 1
            if nums:
                return init_v, min(nums), max(nums), changed
            return init_v, init_v, init_v, changed

        is_signed = reg == 8481
        i1, mn1, mx1, ch1 = _stats(vals1, is_signed=is_signed)
        i2, mn2, mx2, ch2 = _stats(vals2, is_signed=is_signed)
        is_dynamic = ch1 or ch2
        differs = (i1 != i2) or (mn1 != mn2) or (mx1 != mx2)
        code, desc = KNOWN_REG_INFO.get(reg, ("", ""))

        rows.append(
            {
                "reg": reg,
                "hex": f"0x{reg:04X}",
                "code": code,
                "desc": desc,
                "c1_init": i1,
                "c1_min": mn1,
                "c1_max": mx1,
                "c2_init": i2,
                "c2_min": mn2,
                "c2_max": mx2,
                "is_dynamic": is_dynamic,
                "differs": differs,
            }
        )
    return rows, reg_nums


def _fmt(v: Any, digits: int = 1, suffix: str = "") -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        return f"{v:.{digits}f}{suffix}"
    return f"{v}{suffix}"


def _ratio_str(v1: float | None, v2: float | None) -> str:
    if v1 is None or v2 is None or abs(v2) < 1e-6:
        return "—"
    return f"{v1 / v2:.2f}×"


def write_csv_files(
    outdir: Path,
    trips: list[dict[str, Any]],
    selected: dict[tuple[int, str], dict[str, Any] | None],
    merged_by_tms: dict[int, dict[str, Any]],
    reg_nums: list[int],
) -> tuple[Path, Path, Path]:
    """Xuất 3 file CSV chuẩn UTF-8 BOM (mở thẳng bằng Excel không lỗi tiếng Việt)."""
    # 1. trips_summary.csv
    summary_path = outdir / "trips_summary.csv"
    selected_ids = {
        (int(s["car"]), s["session_id"])
        for s in selected.values()
        if s is not None
    }
    summaries = [summarize_trip(s) for s in trips]
    for sm in summaries:
        sm["is_selected_target"] = (sm["car"], sm["session_id"]) in selected_ids
    if summaries:
        cols = ["is_selected_target"] + [k for k in summaries[0].keys() if k != "is_selected_target"]
        with open(summary_path, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(summaries)

    # 2. telemetry_key_samples.csv (chỉ 4 chuyến mục tiêu, từng giây kèm rung/nhiệt gần nhất)
    key_samples_path = outdir / "telemetry_key_samples.csv"
    key_cols = [
        "trip_tag", "car", "direction", "session_id", "t_local", "elapsed_s",
        "running", "dir_sample", "floor", "floor_label", "height_cm",
        "speed_mm_s", "current_raw_signed", "current_abs", "voltage_raw",
        "leveling", "door_open", "door_closed", "overload", "raw_8480", "run_number",
        "vib_phase", "temp_c", "vx", "vy", "vz", "ax", "ay", "az", "px", "py", "pz",
    ]
    with open(key_samples_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=key_cols)
        w.writeheader()
        for (car, direction), s in selected.items():
            if s is None:
                continue
            tag = f"Car{car}_{s.get('floor_from_label','?')}_to_{s.get('floor_to_label','?')}"
            start_ms = int(s["start_ms"])
            vibs = s.get("vibration") or []

            def nearest_vib(t_ms: int) -> dict[str, Any]:
                if not vibs:
                    return {}
                best = min(vibs, key=lambda v: abs(int(v["t_ms"]) - t_ms))
                if abs(int(best["t_ms"]) - t_ms) <= 2500:
                    return best
                return {}

            for c in s.get("controller") or []:
                t_ms = int(c["t_ms"])
                vb = nearest_vib(t_ms)
                curr = c.get("current_raw")
                w.writerow({
                    "trip_tag": tag,
                    "car": car,
                    "direction": direction,
                    "session_id": s["session_id"],
                    "t_local": c.get("t"),
                    "elapsed_s": round((t_ms - start_ms) / 1000.0, 3),
                    "running": c.get("running"),
                    "dir_sample": c.get("dir"),
                    "floor": c.get("floor"),
                    "floor_label": c.get("floor_label"),
                    "height_cm": c.get("height_cm"),
                    "speed_mm_s": c.get("speed_mm_s"),
                    "current_raw_signed": curr,
                    "current_abs": abs(curr) if curr is not None else None,
                    "voltage_raw": c.get("voltage_raw"),
                    "leveling": c.get("leveling"),
                    "door_open": c.get("door_open"),
                    "door_closed": c.get("door_closed"),
                    "overload": c.get("overload"),
                    "raw_8480": c.get("raw_2120"),
                    "run_number": c.get("run_number"),
                    "vib_phase": vb.get("phase"),
                    "temp_c": vb.get("temp"),
                    "vx": vb.get("vx"),
                    "vy": vb.get("vy"),
                    "vz": vb.get("vz"),
                    "ax": vb.get("ax"),
                    "ay": vb.get("ay"),
                    "az": vb.get("az"),
                    "px": vb.get("px"),
                    "py": vb.get("py"),
                    "pz": vb.get("pz"),
                })

    # 3. all_73_registers_samples.csv (full 73 thanh ghi raw cho từng mẫu của 4 chuyến mục tiêu)
    all73_path = outdir / "all_73_registers_samples.csv"
    reg_cols = [f"reg_{r}" for r in reg_nums]
    all73_cols = [
        "trip_tag", "car", "direction", "session_id", "t_local", "elapsed_s",
        "running", "floor_label", "height_cm", "speed_mm_s", "current_8481_signed", "voltage_8482",
    ] + reg_cols
    with open(all73_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=all73_cols)
        w.writeheader()
        for (car, direction), s in selected.items():
            if s is None:
                continue
            tag = f"Car{car}_{s.get('floor_from_label','?')}_to_{s.get('floor_to_label','?')}"
            start_ms = int(s["start_ms"])
            for c in s.get("controller") or []:
                t_ms = int(c["t_ms"])
                snap = merged_by_tms.get(t_ms, {})
                row: dict[str, Any] = {
                    "trip_tag": tag,
                    "car": car,
                    "direction": direction,
                    "session_id": s["session_id"],
                    "t_local": c.get("t"),
                    "elapsed_s": round((t_ms - start_ms) / 1000.0, 3),
                    "running": c.get("running"),
                    "floor_label": c.get("floor_label"),
                    "height_cm": c.get("height_cm"),
                    "speed_mm_s": c.get("speed_mm_s"),
                    "current_8481_signed": c.get("current_raw"),
                    "voltage_8482": c.get("voltage_raw"),
                }
                for r in reg_nums:
                    row[f"reg_{r}"] = snap.get(f"{r}-{car}")
                w.writerow(row)

    return summary_path, key_samples_path, all73_path


def write_markdown_report(
    outdir: Path,
    trips: list[dict[str, Any]],
    selected: dict[tuple[int, str], dict[str, Any] | None],
    reg_rows: list[dict[str, Any]],
    packets_count: int,
) -> Path:
    """Xuất báo cáo tổng hợp kỹ thuật (.md) so sánh Car 1 vs Car 2 không tải B<->9 & 73 thanh ghi."""
    report_path = outdir / "report_no_load_B_to_9.md"
    now_str = datetime.now().strftime("%d/%m/%Y %H:%M:%S")

    sm = {k: (summarize_trip(v) if v is not None else None) for k, v in selected.items()}
    c1_up, c1_dn = sm[(1, "up")], sm[(1, "down")]
    c2_up, c2_dn = sm[(2, "up")], sm[(2, "down")]

    lines: list[str] = []
    lines.append("# Báo cáo Thử nghiệm Chạy Không tải Thang máy (B ↔ 9) — Car 1 vs Car 2")
    lines.append("")
    lines.append(f"- **Thời điểm xuất báo cáo:** `{now_str}`")
    lines.append("- **Thiết bị:** 2 cabin máy kéo gearless **FUJI ML ELEVATOR SDN.BHD — `FJ01-B`** (`15.9 kW / 380 V / In = 37 A / 30 cực / puly Ø400 mm / treo 2:1 / 191 rpm @ 2.0 m/s / tải 1150 kg`)")
    lines.append("- **Điều kiện đo:** Chạy **không tải** chế độ bình thường (`NORMAL`), toàn hành trình **B → 9** và **9 → B**, ghi đồng thời toàn bộ **73 thanh ghi raw SmartCabin** (`car 1` + `car 2`) và cảm biến rung/nhiệt **ES-VS-01** (gắn cổ trụ gối ổ bi NDE máy kéo `car 1`).")
    lines.append(f"- **Tổng số gói Socket.IO ghi được:** `{packets_count}` gói | **Tổng số phiên chạy ghi nhận trong khung đo:** `{len(trips)}` phiên.")
    lines.append("")

    # 1. Bảng so sánh 4 chuyến mục tiêu
    r1u = c1_up["route"] if c1_up else "B->9"
    r2u = c2_up["route"] if c2_up else "B->9"
    r1d = c1_dn["route"] if c1_dn else "9->B"
    r2d = c2_dn["route"] if c2_dn else "9->B"
    lines.append("## 1. Bảng So sánh Thông số 4 Chuyến Đại diện Không tải (Chiều Lên & Chiều Xuống)")
    lines.append("")
    lines.append(
        f"| Chỉ tiêu | Car 1: `{r1u}` (Lên) | Car 2: `{r2u}` (Lên) | Tỷ lệ C1/C2 (Lên) "
        f"| Car 1: `{r1d}` (Xuống) | Car 2: `{r2d}` (Xuống) | Tỷ lệ C1/C2 (Xuống) |"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|")

    def row4(label: str, key: str, digits: int = 1, suffix: str = "", ratio: bool = False) -> str:
        v1u = c1_up.get(key) if c1_up else None
        v2u = c2_up.get(key) if c2_up else None
        v1d = c1_dn.get(key) if c1_dn else None
        v2d = c2_dn.get(key) if c2_dn else None
        ru = _ratio_str(v1u, v2u) if ratio else "—"
        rd = _ratio_str(v1d, v2d) if ratio else "—"
        return (
            f"| {label} | {_fmt(v1u, digits, suffix)} | {_fmt(v2u, digits, suffix)} | **{ru}** "
            f"| {_fmt(v1d, digits, suffix)} | {_fmt(v2d, digits, suffix)} | **{rd}** |"
        )

    lines.append(row4("Thời điểm bắt đầu", "start_local", 0))
    lines.append(row4("Bộ đếm chuyến (`run_number`)", "run_number", 0))
    lines.append(row4("Thời gian chạy (`duration_s`)", "duration_s", 2, " s"))
    lines.append(row4("Số mẫu biến tần khi chạy (`n_ctrl_run`)", "n_ctrl_run", 0))
    lines.append(row4("Chiều cao đi -> đến (`height_delta_cm`)", "height_delta_cm", 0, " cm"))
    lines.append(row4("Tốc độ đỉnh (`8473` mm/s)", "speed_max_mm_s", 0, " mm/s"))
    lines.append(row4("**Dòng ổn định có dấu** (`8481` cruise mean)", "curr_cruise_signed_mean", 1, "", ratio=True))
    lines.append(row4("**Dòng ổn định trị tuyệt đối** (`|8481|` cruise)", "curr_cruise_abs_mean", 1, "", ratio=True))
    lines.append(row4("Dòng có dấu TB cả chuyến (`8481` mean)", "curr_signed_mean", 1, "", ratio=True))
    lines.append(row4("Dòng có dấu min / max (`min`)", "curr_signed_min", 0))
    lines.append(row4("Dòng có dấu min / max (`max`)", "curr_signed_max", 0))
    lines.append(row4("**Dòng đỉnh `|8481|` max**", "curr_abs_max", 0, "", ratio=True))
    lines.append(row4("Dòng RMS proxy (`8481`)", "curr_rms", 1, "", ratio=True))
    lines.append(row4("Điện áp ổn định TB (`8482` cruise)", "volt_cruise_mean", 1, "", ratio=True))
    lines.append(row4("Điện áp đỉnh (`8482` max)", "volt_max", 0, "", ratio=True))
    lines.append(row4("Cờ trạng thái (`flags`)", "flags", 0))
    lines.append("")
    lines.append("> **Lưu ý kỹ thuật về thanh ghi `8481`:** Giá trị lưu ở bảng trên là **số nguyên có dấu (signed 16-bit raw)** trực tiếp từ biến tần. Nếu hệ số quy đổi là `0.1 A` thì `raw = 200` tương ứng `20.0 A`. Dòng pha chạy ổn định (`cruise`) chỉ tính trên các mẫu đạt `>= 85%` tốc độ đỉnh để loại bỏ quá độ khởi động/hãm, rất thuận tiện để kỹ thuật đánh giá **cân bằng đối trọng** (không tải: chiều lên được đối trọng kéo phụ, chiều xuống phải kéo ngược đối trọng).")
    lines.append("")

    # 2. Thông số rung & nhiệt ES-VS-01 trên Car 1
    lines.append("## 2. Thông số Rung & Nhiệt độ Cảm biến ES-VS-01 (Car 1 — Gối ổ bi NDE)")
    lines.append("")
    lines.append("| Chỉ tiêu (lọc `phase == run`) | Car 1: B → 9 (Lên) | Car 1: 9 → B (Xuống) |")
    lines.append("|---|---:|---:|")
    for lbl, k, dg, sf in [
        ("Số mẫu rung trong pha chạy (`n_vib_run`)", "n_vib_run", 0, ""),
        ("Nhiệt độ TB / Đỉnh (`°C`)", "temp_mean", 1, " °C"),
        ("Nhiệt độ tối đa (`°C`)", "temp_max", 1, " °C"),
        ("Vận tốc rung X max (`mm/s`)", "vx_max", 1, " mm/s"),
        ("Vận tốc rung Y max - dọc trục (`mm/s`)", "vy_max", 1, " mm/s"),
        ("Vận tốc rung Z max (`mm/s`)", "vz_max", 1, " mm/s"),
        ("Vận tốc rung tổng hợp `|v|` max (`mm/s`)", "vib_v_mag_max", 2, " mm/s"),
        ("Gia tốc rung X / Y / Z max (`ax`)", "ax_max", 1, " m/s²"),
        ("Gia tốc rung X / Y / Z max (`ay`)", "ay_max", 1, " m/s²"),
        ("Gia tốc rung X / Y / Z max (`az`)", "az_max", 1, " m/s²"),
        ("Gia tốc rung tổng hợp `|a|` max (`m/s²`)", "vib_a_mag_max", 2, " m/s²"),
        ("Độ dịch chuyển tổng hợp `|p|` max (`µm`)", "vib_p_mag_max", 2, " µm"),
    ]:
        v_u = c1_up.get(k) if c1_up else None
        v_d = c1_dn.get(k) if c1_dn else None
        lines.append(f"| {lbl} | {_fmt(v_u, dg, sf)} | {_fmt(v_d, dg, sf)} |")
    lines.append("")

    # 3. Đối chiếu 73 thanh ghi SmartCabin giữa Car 1 và Car 2
    static_diff = [r for r in reg_rows if r["differs"] and not r["is_dynamic"]]
    dynamic_regs = [r for r in reg_rows if r["is_dynamic"]]
    static_same = [r for r in reg_rows if not r["differs"] and not r["is_dynamic"]]

    lines.append(f"## 3. Đối chiếu Toàn bộ {len(reg_rows)} Thanh ghi Raw SmartCabin (Car 1 vs Car 2)")
    lines.append("")
    lines.append(f"- Thanh ghi **tĩnh (cấu hình/tham số)** KHÁC NHAU giữa Car 1 & Car 2: **`{len(static_diff)}`**")
    lines.append(f"- Thanh ghi **động** (biến đổi trong quá trình chạy thử): **`{len(dynamic_regs)}`**")
    lines.append(f"- Thanh ghi **tĩnh** GIỐNG HỆT NHAU giữa 2 thang: **`{len(static_same)}`**")
    lines.append("")

    lines.append("### 3.1 Các thanh ghi TĨNH (cấu hình/tham số biến tần) KHÁC NHAU giữa Car 1 & Car 2")
    lines.append("")
    if static_diff:
        lines.append("| Thanh ghi (Dec) | Hex | Mã | Car 1 (`-1`) | Car 2 (`-2`) | Chênh lệch / Ghi chú |")
        lines.append("|---:|---|---|---:|---:|---|")
        for r in static_diff:
            lines.append(
                f"| `{r['reg']}` | `{r['hex']}` | `{r['code']}` | `{r['c1_init']}` | `{r['c2_init']}` | {r['desc']} |"
            )
    else:
        lines.append("_Không có thanh ghi tĩnh nào khác nhau giữa Car 1 và Car 2._")
    lines.append("")

    lines.append("### 3.2 Các thanh ghi ĐỘNG (biến đổi trong suốt phiên chạy thử)")
    lines.append("")
    if dynamic_regs:
        lines.append("| Thanh ghi (Dec) | Hex | Mã | Car 1 (`init` / `min..max`) | Car 2 (`init` / `min..max`) | Ý nghĩa |")
        lines.append("|---:|---|---|---|---|---|")
        for r in dynamic_regs:
            s1 = f"`{r['c1_init']}` (`{r['c1_min']}..{r['c1_max']}`)"
            s2 = f"`{r['c2_init']}` (`{r['c2_min']}..{r['c2_max']}`)"
            lines.append(f"| `{r['reg']}` | `{r['hex']}` | `{r['code']}` | {s1} | {s2} | {r['desc']} |")
    lines.append("")

    lines.append("### 3.3 Các thanh ghi TĨNH giống nhau giữa Car 1 & Car 2")
    lines.append("")
    if static_same:
        lines.append("| Thanh ghi (Dec) | Hex | Giá trị chung (C1 = C2) | Ý nghĩa |")
        lines.append("|---:|---|---:|---|")
        for r in static_same:
            lines.append(f"| `{r['reg']}` | `{r['hex']}` | `{r['c1_init']}` | {r['desc']} |")
    lines.append("")

    # 4. Danh sách tất cả các chuyến ghi nhận trong khung giờ đo
    lines.append("## 4. Nhật ký Toàn bộ các Chuyến Ghi nhận trong Khung giờ Đo")
    lines.append("")
    lines.append("| # | Chọn | Car | Hành trình | Chiều | Bắt đầu | Thời gian | `speed_max` | `curr_max_abs` | `volt_max` | `flags` | `incomplete` |")
    lines.append("|---:|:---:|---:|---|---|---|---:|---:|---:|---:|---|:---:|")
    selected_ids = {(int(s["car"]), s["session_id"]) for s in selected.values() if s is not None}
    for i, tr in enumerate(trips, 1):
        s_row = summarize_trip(tr)
        mark = "**✓**" if (s_row["car"], s_row["session_id"]) in selected_ids else ""
        lines.append(
            f"| {i} | {mark} | Car {s_row['car']} | `{s_row['route']}` | `{s_row['direction']}` "
            f"| `{s_row['start_local']}` | {_fmt(s_row['duration_s'], 2, 's')} "
            f"| {_fmt(s_row['speed_max_mm_s'], 0)} | {_fmt(s_row['curr_abs_max'], 0)} "
            f"| {_fmt(s_row['volt_max'], 0)} | `{s_row['flags']}` | `{s_row['incomplete']}` |"
        )
    lines.append("")
    lines.append("## 5. Danh sách File Đính kèm")
    lines.append("- `waveform_comparison_B_to_9.png`: Biểu đồ trực quan so sánh dòng điện có dấu, tốc độ, điện áp (Car 1 vs Car 2) và rung/nhiệt (Car 1).")
    lines.append("- `trips_summary.csv`: Bảng tổng hợp các chuyến chạy (mở trực tiếp bằng Excel).")
    lines.append("- `telemetry_key_samples.csv`: Bảng chi tiết từng mẫu (giây) của 4 chuyến chuẩn `B↔9`.")
    lines.append("- `all_73_registers_samples.csv`: Bảng đầy đủ toàn bộ 73 thanh ghi raw theo thời gian cho 4 chuyến chuẩn.")
    lines.append("- `raw_packets.jsonl`: File bản ghi thô nguyên gốc từ Socket.IO.")

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report_path


# ---------------------------------------------------------------------------
# Biểu đồ Waveform PNG 3200x1800px (Chromium headless)
# ---------------------------------------------------------------------------


def _svg_dual_waveform(
    title_unit: str,
    s1: dict[str, Any] | None,
    s2: dict[str, Any] | None,
    field: str,
    w: int = 735,
    h: int = 235,
    include_zero_line: bool = False,
) -> str:
    """Vẽ biểu đồ so sánh 2 đường (Car 1 xanh dương, Car 2 xanh ngọc) theo thời gian elapsed_s."""
    ml, mr, mt, mb = 58, 20, 18, 32
    pw, ph = w - ml - mr, h - mt - mb

    def extract_pts(s: dict[str, Any] | None) -> list[tuple[float, float]]:
        if s is None:
            return []
        t0 = int(s["start_ms"])
        pts: list[tuple[float, float]] = []
        for c in s.get("controller") or []:
            v = c.get(field)
            if v is not None:
                t_s = (int(c["t_ms"]) - t0) / 1000.0
                pts.append((t_s, float(v)))
        return pts

    p1 = extract_pts(s1)
    p2 = extract_pts(s2)
    all_pts = p1 + p2
    if not all_pts:
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">'
            f'<text x="{w/2}" y="{h/2}" text-anchor="middle" font-size="13" fill="#94A3B8">Chưa có dữ liệu chuyến này</text></svg>'
        )

    t_max = max(max(p[0] for p in all_pts), 5.0)
    y_vals = [p[1] for p in all_pts]
    if include_zero_line:
        y_vals.append(0.0)
    y_lo = min(y_vals)
    y_hi = max(y_vals)
    if y_hi - y_lo < 1e-6:
        y_lo -= 1.0
        y_hi += 1.0
    pad = (y_hi - y_lo) * 0.14
    y_min = y_lo - pad if y_lo < 0 else max(0.0, y_lo - pad)
    y_max = y_hi + pad

    def x_pos(t: float) -> float:
        return ml + (max(0.0, min(t_max, t)) / t_max) * pw

    def y_pos(v: float) -> float:
        return mt + ph - ((v - y_min) / (y_max - y_min)) * ph

    elems: list[str] = []
    # Grid ngang (5 mức)
    for i in range(5):
        yv = y_min + (y_max - y_min) * i / 4.0
        yp = y_pos(yv)
        elems.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml+pw}" y2="{yp:.1f}" stroke="#E2E8F0" stroke-width="1"/>'
        )
        lbl = f"{yv:.0f}" if abs(y_max - y_min) >= 10 else f"{yv:.1f}"
        elems.append(
            f'<text x="{ml-8}" y="{yp+4:.1f}" text-anchor="end" font-size="10.5" font-weight="700" fill="#64748B">{lbl}</text>'
        )

    # Đường mốc 0 đậm nét đứt nếu có giá trị âm/dương
    if include_zero_line and y_min <= 0.0 <= y_max:
        y0 = y_pos(0.0)
        elems.append(
            f'<line x1="{ml}" y1="{y0:.1f}" x2="{ml+pw}" y2="{y0:.1f}" stroke="#475569" stroke-width="1.5" stroke-dasharray="5 4"/>'
        )

    # Nhãn trục X (giây)
    step_t = 5 if t_max <= 35 else 10
    t_tick = 0
    while t_tick <= int(math.ceil(t_max)):
        xp = x_pos(float(t_tick))
        elems.append(
            f'<line x1="{xp:.1f}" y1="{mt}" x2="{xp:.1f}" y2="{mt+ph}" stroke="#F1F5F9" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{xp:.1f}" y="{h-10}" text-anchor="middle" font-size="10.5" font-weight="700" fill="#64748B">{t_tick}s</text>'
        )
        t_tick += step_t

    elems.append(
        f'<text x="14" y="{mt + ph/2:.1f}" transform="rotate(-90 14 {mt + ph/2:.1f})" '
        f'text-anchor="middle" font-size="10.5" font-weight="700" fill="#64748B">{html.escape(title_unit)}</text>'
    )

    for pts, color in ((p1, "#1D4ED8"), (p2, "#0D9488")):
        if not pts:
            continue
        path_d = " ".join(
            f"{'M' if idx == 0 else 'L'}{x_pos(t):.1f},{y_pos(v):.1f}"
            for idx, (t, v) in enumerate(pts)
        )
        elems.append(
            f'<path d="{path_d}" fill="none" stroke="{color}" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>'
        )
        for t, v in pts:
            elems.append(
                f'<circle cx="{x_pos(t):.1f}" cy="{y_pos(v):.1f}" r="3.2" fill="{color}" stroke="#FFFFFF" stroke-width="1.2"/>'
            )

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def _svg_vib_car1(s_up: dict[str, Any] | None, s_dn: dict[str, Any] | None, w: int = 735, h: int = 165) -> str:
    """Biểu đồ rung tổng hợp (v_mag, a_mag) của Car 1 trên 2 chuyến B->9 và 9->B."""
    ml, mr, mt, mb = 58, 20, 16, 28
    pw, ph = w - ml - mr, h - mt - mb

    def extract_vib(s: dict[str, Any] | None) -> list[tuple[float, float, float]]:
        if s is None:
            return []
        t0 = int(s["start_ms"])
        out: list[tuple[float, float, float]] = []
        for v in s.get("vibration") or []:
            if v.get("phase") != "run":
                continue
            t_s = (int(v["t_ms"]) - t0) / 1000.0
            vm = math.sqrt((v.get("vx") or 0.0) ** 2 + (v.get("vy") or 0.0) ** 2 + (v.get("vz") or 0.0) ** 2)
            am = math.sqrt((v.get("ax") or 0.0) ** 2 + (v.get("ay") or 0.0) ** 2 + (v.get("az") or 0.0) ** 2)
            out.append((t_s, vm, am))
        return out

    pu = extract_vib(s_up)
    pd = extract_vib(s_dn)
    all_v = pu + pd
    if not all_v:
        return (
            f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">'
            f'<text x="{w/2}" y="{h/2}" text-anchor="middle" font-size="12.5" fill="#94A3B8">Chưa có mẫu rung ES-VS-01</text></svg>'
        )

    t_max = max(max(x[0] for x in all_v), 5.0)
    y_max = max(max(max(x[1], x[2]) for x in all_v) * 1.25, 0.5)

    def xp(t: float) -> float:
        return ml + (max(0.0, min(t_max, t)) / t_max) * pw

    def yp(v: float) -> float:
        return mt + ph - (v / y_max) * ph

    elems: list[str] = []
    for i in range(4):
        yv = y_max * i / 3.0
        y = yp(yv)
        elems.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml+pw}" y2="{y:.1f}" stroke="#E2E8F0" stroke-width="1"/>')
        elems.append(f'<text x="{ml-8}" y="{y+3.5:.1f}" text-anchor="end" font-size="10" font-weight="700" fill="#64748B">{yv:.2f}</text>')

    step_t = 5 if t_max <= 35 else 10
    tt = 0
    while tt <= int(math.ceil(t_max)):
        elems.append(f'<text x="{xp(float(tt)):.1f}" y="{h-8}" text-anchor="middle" font-size="10" font-weight="700" fill="#64748B">{tt}s</text>')
        tt += step_t

    elems.append(
        f'<text x="14" y="{mt + ph/2:.1f}" transform="rotate(-90 14 {mt + ph/2:.1f})" '
        f'text-anchor="middle" font-size="10" font-weight="700" fill="#64748B">mm/s &amp; m/s²</text>'
    )

    for arr, col_v, col_a, dash in ((pu, "#1D4ED8", "#D97706", ""), (pd, "#0D9488", "#DC2626", ' stroke-dasharray="4 3"')):
        if not arr:
            continue
        pv_d = " ".join(f"{'M' if i==0 else 'L'}{xp(t):.1f},{yp(vm):.1f}" for i, (t, vm, _) in enumerate(arr))
        pa_d = " ".join(f"{'M' if i==0 else 'L'}{xp(t):.1f},{yp(am):.1f}" for i, (t, _, am) in enumerate(arr))
        elems.append(f'<path d="{pv_d}" fill="none" stroke="{col_v}" stroke-width="2.2"{dash}/>')
        elems.append(f'<path d="{pa_d}" fill="none" stroke="{col_a}" stroke-width="2.0"{dash}/>')

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def generate_waveform_png(
    outdir: Path,
    selected: dict[tuple[int, str], dict[str, Any] | None],
) -> Path:
    """Render ảnh PNG 3200x1800px so sánh waveform Car 1 vs Car 2 (B->9 & 9->B)."""
    out_png = outdir / "waveform_comparison_B_to_9.png"
    s1u, s2u = selected[(1, "up")], selected[(2, "up")]
    s1d, s2d = selected[(1, "down")], selected[(2, "down")]
    sm1u = summarize_trip(s1u) if s1u else {}
    sm2u = summarize_trip(s2u) if s2u else {}
    sm1d = summarize_trip(s1d) if s1d else {}
    sm2d = summarize_trip(s2d) if s2d else {}

    now_str = datetime.now().strftime("%d/%m/%Y %H:%M")

    doc = f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 1600px; height: 900px; overflow: hidden;
    background: #F4F7FB; color: #0F294A;
    font-family: 'Cantarell', 'DejaVu Sans', sans-serif;
  }}
  .page {{
    width: 1600px; height: 900px;
    padding: 22px 30px 18px 30px;
    display: flex; flex-direction: column; gap: 13px;
  }}
  .header {{
    display: flex; justify-content: space-between; align-items: center;
    padding-bottom: 10px; border-bottom: 2px solid #DCE5F2; flex-shrink: 0;
  }}
  .badge {{ background: #0F294A; color: #FFF; font-size: 11px; font-weight: 800; padding: 3px 10px; border-radius: 999px; letter-spacing: 0.7px; }}
  .title {{ font-size: 24px; font-weight: 800; margin-top: 4px; }}
  .sub {{ font-size: 13px; color: #475569; margin-top: 2px; }}
  .legend {{ display: flex; gap: 16px; align-items: center; font-size: 12.5px; font-weight: 800; }}
  .leg {{ display: flex; align-items: center; gap: 7px; background: #FFF; border: 1px solid #CBD5E1; padding: 6px 12px; border-radius: 999px; }}
  .sw {{ width: 14px; height: 4px; border-radius: 2px; display: inline-block; }}

  .grid2 {{ display: grid; grid-template-columns: 1fr 1fr; gap: 14px; flex: 1; min-height: 0; }}
  .col {{ display: flex; flex-direction: column; gap: 12px; min-height: 0; }}
  .card {{
    background: #FFF; border: 1px solid #E2E8F0; border-radius: 13px;
    padding: 12px 15px 8px 15px; box-shadow: 0 3px 10px rgba(15,23,42,0.04);
    display: flex; flex-direction: column;
  }}
  .ch {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }}
  .ct {{ font-size: 14.5px; font-weight: 800; color: #0F294A; }}
  .cs {{ font-size: 11.5px; font-weight: 700; color: #64748B; }}
  .kpi-strip {{
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; flex-shrink: 0;
  }}
  .kpi {{
    background: #FFF; border: 1px solid #E2E8F0; border-radius: 11px; padding: 9px 13px;
    border-top: 3.5px solid var(--ac, #1D4ED8);
  }}
  .kpi .k {{ font-size: 11px; font-weight: 800; color: #64748B; text-transform: uppercase; }}
  .kpi .v {{ font-size: 17px; font-weight: 800; color: #0F294A; margin-top: 2px; }}
  .kpi .d {{ font-size: 11.5px; color: #475569; margin-top: 2px; }}
  .footer {{
    display: flex; justify-content: space-between; font-size: 11.5px; color: #64748B;
    border-top: 1px solid #DCE5F2; padding-top: 7px; flex-shrink: 0;
  }}
</style>
</head>
<body>
<div class="page">
  <div class="header">
    <div>
      <span class="badge">THỬ NGHIỆM KHÔNG TẢI • B ↔ 9</span>
      <div class="title">So sánh Waveform Dòng điện, Tốc độ, Điện áp &amp; Rung động — Car 1 vs Car 2</div>
      <div class="sub">Máy kéo gearless Fuji FJ01-B (15.9 kW / 380 V / In = 37 A / treo 2:1) • Chạy không tải toàn hành trình B ↔ 9</div>
    </div>
    <div class="legend">
      <div class="leg"><span class="sw" style="background:#1D4ED8"></span>Car 1 (có ES-VS-01)</div>
      <div class="leg"><span class="sw" style="background:#0D9488"></span>Car 2 (chỉ biến tần)</div>
    </div>
  </div>

  <div class="kpi-strip">
    <div class="kpi" style="--ac:#1D4ED8">
      <div class="k">Dòng ổn định B → 9 (Lên)</div>
      <div class="v">C1: {_fmt(sm1u.get('curr_cruise_signed_mean'),1)} &nbsp;|&nbsp; C2: {_fmt(sm2u.get('curr_cruise_signed_mean'),1)}</div>
      <div class="d">Đỉnh |8481|: C1={_fmt(sm1u.get('curr_abs_max'),0)} vs C2={_fmt(sm2u.get('curr_abs_max'),0)} (Tỷ lệ {_ratio_str(sm1u.get('curr_cruise_abs_mean'), sm2u.get('curr_cruise_abs_mean'))})</div>
    </div>
    <div class="kpi" style="--ac:#0D9488">
      <div class="k">Dòng ổn định 9 → B (Xuống)</div>
      <div class="v">C1: {_fmt(sm1d.get('curr_cruise_signed_mean'),1)} &nbsp;|&nbsp; C2: {_fmt(sm2d.get('curr_cruise_signed_mean'),1)}</div>
      <div class="d">Đỉnh |8481|: C1={_fmt(sm1d.get('curr_abs_max'),0)} vs C2={_fmt(sm2d.get('curr_abs_max'),0)} (Tỷ lệ {_ratio_str(sm1d.get('curr_cruise_abs_mean'), sm2d.get('curr_cruise_abs_mean'))})</div>
    </div>
    <div class="kpi" style="--ac:#D97706">
      <div class="k">Thời gian &amp; Điện áp (8482 max)</div>
      <div class="v">Lên: {_fmt(sm1u.get('duration_s'),1,'s')} / {_fmt(sm2u.get('duration_s'),1,'s')}</div>
      <div class="d">Xuống: {_fmt(sm1d.get('duration_s'),1,'s')} / {_fmt(sm2d.get('duration_s'),1,'s')} • Vmax Lên: {_fmt(sm1u.get('volt_max'),0)}/{_fmt(sm2u.get('volt_max'),0)}</div>
    </div>
    <div class="kpi" style="--ac:#059669">
      <div class="k">Rung &amp; Nhiệt Car 1 (Gối ổ bi NDE)</div>
      <div class="v">T = {_fmt(sm1u.get('temp_mean'),1,'°C')} / {_fmt(sm1d.get('temp_mean'),1,'°C')}</div>
      <div class="d">|v|max: {_fmt(sm1u.get('vib_v_mag_max'),2)} / {_fmt(sm1d.get('vib_v_mag_max'),2)} mm/s • |a|max: {_fmt(sm1u.get('vib_a_mag_max'),2)} / {_fmt(sm1d.get('vib_a_mag_max'),2)} m/s²</div>
    </div>
  </div>

  <div class="grid2">
    <div class="col">
      <div class="card" style="flex:1.15; min-height:0;">
        <div class="ch">
          <div class="ct">Chiều Lên (C1: {sm1u.get('route','B->9')} • C2: {sm2u.get('route','B->9')}) — Dòng điện có dấu (8481 raw)</div>
          <div class="cs">Âm/Dương phân biệt hãm tái sinh vs kéo motor</div>
        </div>
        {_svg_dual_waveform("8481 raw", s1u, s2u, "current_raw", w=735, h=182, include_zero_line=True)}
      </div>
      <div class="card" style="flex:1; min-height:0;">
        <div class="ch">
          <div class="ct">Chiều Lên — Tốc độ chạy (8473 mm/s)</div>
          <div class="cs">C1 max={_fmt(sm1u.get('speed_max_mm_s'),0)} • C2 max={_fmt(sm2u.get('speed_max_mm_s'),0)} mm/s</div>
        </div>
        {_svg_dual_waveform("mm/s", s1u, s2u, "speed_mm_s", w=735, h=156)}
      </div>
      <div class="card" style="flex:0.92; min-height:0;">
        <div class="ch">
          <div class="ct">Chiều Lên — Điện áp motor (8482 raw)</div>
          <div class="cs">C1 cruise={_fmt(sm1u.get('volt_cruise_mean'),1)} • C2 cruise={_fmt(sm2u.get('volt_cruise_mean'),1)}</div>
        </div>
        {_svg_dual_waveform("8482 raw", s1u, s2u, "voltage_raw", w=735, h=142)}
      </div>
    </div>

    <div class="col">
      <div class="card" style="flex:1.15; min-height:0;">
        <div class="ch">
          <div class="ct">Chiều Xuống (C1: {sm1d.get('route','9->B')} • C2: {sm2d.get('route','9->B')}) — Dòng điện có dấu (8481 raw)</div>
          <div class="cs">Không tải đi xuống kéo ngược đối trọng</div>
        </div>
        {_svg_dual_waveform("8481 raw", s1d, s2d, "current_raw", w=735, h=182, include_zero_line=True)}
      </div>
      <div class="card" style="flex:1; min-height:0;">
        <div class="ch">
          <div class="ct">Chiều Xuống — Tốc độ chạy (8473 mm/s)</div>
          <div class="cs">C1 max={_fmt(sm1d.get('speed_max_mm_s'),0)} • C2 max={_fmt(sm2d.get('speed_max_mm_s'),0)} mm/s</div>
        </div>
        {_svg_dual_waveform("mm/s", s1d, s2d, "speed_mm_s", w=735, h=156)}
      </div>
      <div class="card" style="flex:0.92; min-height:0;">
        <div class="ch">
          <div class="ct">Rung động Car 1 (ES-VS-01, phase=run)</div>
          <div class="cs">Nét liền: B→9 (xanh=|v|, cam=|a|) • Nét đứt: 9→B (ngọc=|v|, đỏ=|a|)</div>
        </div>
        {_svg_vib_car1(s1u, s1d, w=735, h=142)}
      </div>
    </div>
  </div>

  <div class="footer">
    <div><strong>Thử nghiệm Không tải B ↔ 9</strong> • Thu thập trực tiếp qua Socket.IO SmartCabin (73 thanh ghi) + ES-VS-01</div>
    <div>Xuất tự động bởi <span style="font-family:monospace">scripts/no_load_test.py</span> • {now_str}</div>
  </div>
</div>
</body>
</html>
"""

    chromium_bin = None
    for cand in ("chromium", "chromium-browser", "google-chrome"):
        chromium_bin = shutil.which(cand)
        if chromium_bin:
            break
    if not chromium_bin:
        raise FileNotFoundError("Không tìm thấy Chromium để xuất ảnh PNG waveform.")

    with tempfile.TemporaryDirectory(prefix="noload_png_") as tmpdir:
        tp = Path(tmpdir)
        hf = tp / "wave.html"
        hf.write_text(doc, encoding="utf-8")
        udir = tp / "profile"
        udir.mkdir()
        env = os.environ.copy()
        env["HOME"] = str(tp)
        env["XDG_CONFIG_HOME"] = str(tp / "xdg_cfg")
        env["XDG_CACHE_HOME"] = str(tp / "xdg_cache")
        cmd = [
            chromium_bin,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--user-data-dir={udir}",
            "--window-size=1600,900",
            "--force-device-scale-factor=2",
            f"--screenshot={out_png.resolve()}",
            hf.resolve().as_uri(),
        ]
        res = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        if res.returncode != 0 or not out_png.exists():
            raise RuntimeError(f"Lỗi xuất PNG: {res.stderr}")
    return out_png


def cmd_export(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir).resolve()
    raw_path = Path(args.raw).resolve() if args.raw else (outdir / "raw_packets.jsonl")
    if not raw_path.exists():
        print(f"Lỗi: không tìm thấy file {raw_path}", file=sys.stderr)
        return 1

    outdir.mkdir(parents=True, exist_ok=True)
    packets = load_raw_packets(raw_path)
    trips, merged_by_tms = replay_sessions_from_raw(packets)
    selected = select_target_trips(trips)
    reg_rows, reg_nums = compare_all_73_registers(packets)

    summary_csv, key_csv, all73_csv = write_csv_files(outdir, trips, selected, merged_by_tms, reg_nums)
    report_md = write_markdown_report(outdir, trips, selected, reg_rows, len(packets))
    png_path = generate_waveform_png(outdir, selected)

    zip_path = outdir / f"{outdir.name}.zip"
    bundle_files = [report_md, png_path, summary_csv, key_csv, all73_csv, raw_path]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for bf in bundle_files:
            if bf.exists():
                zf.write(bf, arcname=bf.name)

    print("=== KẾT QUẢ XUẤT BÁO CÁO KHÔNG TẢI B <-> 9 ===")
    for (car, dr), s in selected.items():
        lbl = "B->9" if dr == "up" else "9->B"
        if s is None:
            print(f"  [THIẾU] Car {car} {lbl}")
        else:
            sm = summarize_trip(s)
            print(
                f"  [OK]    Car {car} {lbl}: {sm['start_local']} | dur={sm['duration_s']}s "
                f"| I_cruise={_fmt(sm['curr_cruise_signed_mean'],1)} | I_max={_fmt(sm['curr_abs_max'],0)} "
                f"| V_max={_fmt(sm['volt_max'],0)} | flags={sm['flags']}"
            )
    print(f"Đã tạo trọn bộ tại: {outdir}")
    for bf in bundle_files + [zip_path]:
        if bf.exists():
            print(f"  - {bf.name} ({bf.stat().st_size / 1024:.1f} KB)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Ghi live toàn bộ 73 thanh ghi SmartCabin (+ ES-VS-01) và xuất báo cáo chạy không tải B<->9"
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record", help="Ghi live Socket.IO vào raw_packets.jsonl")
    p_rec.add_argument("--outdir", required=True, help="Thư mục lưu dữ liệu phiên đo")
    p_rec.add_argument("--url", default=DEFAULT_URL, help=f"URL iot_core (mặc định {DEFAULT_URL})")
    p_rec.add_argument("--insecure", action="store_true", help="Bỏ kiểm tra TLS")

    p_exp = sub.add_parser("export", help="Xuất báo cáo .md, .csv, .png và .zip từ raw_packets.jsonl")
    p_exp.add_argument("--outdir", required=True, help="Thư mục chứa raw_packets.jsonl và file xuất")
    p_exp.add_argument("--raw", default=None, help="Đường dẫn raw_packets.jsonl (mặc định <outdir>/raw_packets.jsonl)")

    args = ap.parse_args(argv)
    if args.cmd == "record":
        return cmd_record(args)
    if args.cmd == "export":
        return cmd_export(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
