#!/usr/bin/env python3
"""Thu thập dữ liệu cảm biến rung ES-VS-01 cắt theo từng phiên chạy của thang máy.

Thiết kế theo elevator-session-vibration-plan.md, đồng bộ quy ước thanh ghi
với face_recog_app (src/elevator_registers.h, src/elevator_state.cpp, db/traffic_schema.sql).

Hai nguồn, cùng một kết nối Socket.IO tới iot_core:
  * Rung  : sn=VS01 (gắn trên car 1). Key "<reg>-3", thô ÷10, xem es_vs_01_ws.
  * Thang : sn=2026010900100098 ("SmartCabin", gộp 2 cabin). Key "<reg thập phân>-<cabin>".
            Thanh ghi chính theo <car>:
              8211-<car>  gọi tầng trong cabin (bitmask tầng 0-based)
              8448/8449   tổng số lần chạy (32-bit = cao<<16 | thấp)
              8464-<car>  chiều cao cabin (cm, /100 -> m)
              8465-<car>  tầng thô 1-based (1=B -> floor_index = raw - 1)
              8467-<car>  bằng tầng (bit 14)
              8471-<car>  CTB input (bit2=overload, bit3=door_fully_open, bit4=door_fully_closed)
              8472-<car>  đầu ra cửa (bit5=opening, bit6=closing, bit12=up, bit13=down)
              8473-<car>  tốc độ chạy (mm/s, không chia)
              8480-<car>  trạng thái (bit0=lên, bit1=xuống, bit2=chạy, bit3=bảo trì,
                                      bit5=lỗi, bit6=khóa, bit7=cháy, bit11=độc lập)
              8481-<car>  dòng điện (signed 16-bit bù hai)
              8482-<car>  điện áp (unsigned 16-bit)
              12288/12290 thống kê lỗi và mã lỗi gần nhất (nếu có)

Phát hiện phiên (máy trạng thái):
  - Mặc định NGUONG_CHAY=0.0: mở khi bit2=1, đóng khi bit2=0 (khớp CabinTimeline).
  - Nếu đặt --nguong-chay > 0: đòi hỏi thêm speed > nguong_chay.
  - Lọc rác: thời lượng < MIN_DURATION thì bỏ (trừ forced=True khi mất kết nối).
  - Pre-roll/post-roll: giữ thêm vài giây mẫu rung trước/sau phiên.

Lưu: mỗi phiên một JSON + một index.csv tổng hợp. Chỉ ghi phiên chạy.

Ví dụ:
    python3 elevator_session_logger.py
    python3 elevator_session_logger.py --url https://orangepi.local --insecure
    python3 elevator_session_logger.py --outdir data/sessions --pre-roll 2 --post-roll 2
"""

import argparse
import csv
import json
import os
import sys
import threading
import time
from collections import deque
from datetime import datetime

from socketio_client import SocketIOClient
from es_vs_01_ws import decode as decode_vibration, to_signed16

# ---- Mặc định ----
DEFAULT_URL = "http://127.0.0.1:3000"
SOCKETIO_PATH = "/socket.io/"

VIB_SN = "VS01"
VIB_LEVEL = "2026010900100098"
ELEV_SN = "2026010900100098"
ELEV_LEVEL = "2026010900100098"
CAR = 1  # VS01 gắn trên car 1

FLOOR_MIN = 0
FLOOR_MAX = 9

NGUONG_CHAY = 0.0      # mm/s — <= 0: bám bit2 (8480) khớp CabinTimeline; > 0: lọc theo tốc độ
SPEED_ZERO = 5.0       # mm/s — dùng khi nguong_chay > 0
MIN_DURATION = 1.5     # s — phiên ngắn hơn bị loại (jog/releveling)
T_DEBOUNCE = 0.8       # s — gộp khoảng dừng ngắn trong post-roll
PRE_ROLL_S = 2.0
POST_ROLL_S = 2.0

TICK_INTERVAL = 0.2    # s — nhịp kiểm tra deadline đóng phiên

# Key thanh ghi thang (đồng bộ với face_recog_app/src/elevator_registers.h)
REG_CAR_CALLS = 8211      # 0x2013
REG_RUN_LO = 8448         # 0x2100
REG_RUN_HI = 8449         # 0x2101
REG_HEIGHT = 8464         # 0x2110 (cm)
REG_FLOOR = 8465          # 0x2111 (1-based: 1 = B)
REG_LEVELING = 8467       # 0x2113 (bit 14)
REG_CTB_INPUT = 8471      # 0x2117
REG_DOOR_OUTPUT = 8472    # 0x2118
REG_SPEED = 8473          # 0x2119 (mm/s)
REG_STATUS = 8480         # 0x2120
REG_CURRENT = 8481        # 0x2121 (signed 16-bit)
REG_VOLTAGE = 8482        # 0x2122 (unsigned 16-bit)
REG_FAULT_INFO = 12288    # 0x3000
REG_FAULT_CODE_1 = 12290  # 0x3002


class TrafficFlag:
    """Bitmask cờ trạng thái đồng bộ với face_recog_app/src/elevator_registers.h."""

    REGISTER_GAP = 1 << 5
    SHUTDOWN = 1 << 8
    MAINTENANCE = 1 << 9
    FAULT = 1 << 10
    FIRE = 1 << 11
    INDEPENDENT = 1 << 12
    PARKING = 1 << 13
    OVERLOAD = 1 << 14


INDEX_FIELDS = [
    "session_id", "car", "start_ms", "end_ms", "start_local", "end_local",
    "duration_s", "direction", "speed_max_mm_s", "current_max_abs",
    "floor_from", "floor_to", "height_from_cm", "height_to_cm",
    "run_number", "traffic_flags", "n_vib", "incomplete",
]


# ---------------------------------------------------------------------------
# Giải mã trạng thái thang (một cabin)
# ---------------------------------------------------------------------------

def _get_int(state, key):
    v = state.get(key)
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def decode_floor_8465(raw_value, floor_min: int = FLOOR_MIN, floor_max: int = FLOOR_MAX):
    """Quy đổi INVT 8465 (1-based, 1 = B) sang chỉ số tầng 0-based trong [floor_min, floor_max]."""
    if raw_value is None or raw_value <= 0:
        return None
    idx = raw_value - 1
    if idx < floor_min or idx > floor_max:
        return None
    return idx


def format_floor_label(floor_idx):
    """Hiển thị tầng 0-based: 0 -> 'B', ngược lại str(floor_idx)."""
    if floor_idx is None:
        return None
    if floor_idx == 0:
        return "B"
    return str(floor_idx)


def filter_floor_mask(raw_mask, floor_min: int = FLOOR_MIN, floor_max: int = FLOOR_MAX):
    """Chỉ giữ các bit tầng hợp lệ trong [floor_min, floor_max]."""
    if raw_mask is None:
        return None
    valid = 0
    for bit in range(16):
        if (raw_mask & (1 << bit)) and floor_min <= bit <= floor_max:
            valid |= (1 << bit)
    return valid


def packet_touches_car(packet_data, car: int) -> bool:
    """Kiểm tra gói CONN_DATA delta có liên quan tới cabin `car` hay không."""
    if packet_data is None:
        return True
    if _get_int(packet_data, "ADDR") == car:
        return True
    suffix = f"-{car}"
    return any(isinstance(k, str) and k.endswith(suffix) for k in packet_data)


def decode_elevator(state: dict, car: int, floor_min: int = FLOOR_MIN,
                    floor_max: int = FLOOR_MAX):
    """Rút trạng thái car `car` từ state thô đã gộp. Trả None nếu thiếu 8480."""
    status = _get_int(state, f"{REG_STATUS}-{car}")
    if status is None:
        return None

    up = bool(status & (1 << 0))
    down = bool(status & (1 << 1))
    if up and not down:
        direction = "up"
    elif down and not up:
        direction = "down"
    else:
        direction = None

    ctb = _get_int(state, f"{REG_CTB_INPUT}-{car}")
    overload = bool(ctb & (1 << 2)) if ctb is not None else False
    door_fully_open = bool(ctb & (1 << 3)) if ctb is not None else False
    door_fully_closed = bool(ctb & (1 << 4)) if ctb is not None else False

    door_out = _get_int(state, f"{REG_DOOR_OUTPUT}-{car}")
    door_opening = bool(door_out & (1 << 5)) if door_out is not None else False
    door_closing = bool(door_out & (1 << 6)) if door_out is not None else False

    leveling_raw = _get_int(state, f"{REG_LEVELING}-{car}")
    leveling = bool(leveling_raw & (1 << 14)) if leveling_raw is not None else False

    speed = _get_int(state, f"{REG_SPEED}-{car}")
    current_u16 = _get_int(state, f"{REG_CURRENT}-{car}")
    current_raw = to_signed16(current_u16) if current_u16 is not None else None
    voltage_raw = _get_int(state, f"{REG_VOLTAGE}-{car}")

    raw_floor = _get_int(state, f"{REG_FLOOR}-{car}")
    floor = decode_floor_8465(raw_floor, floor_min=floor_min, floor_max=floor_max)
    floor_label = format_floor_label(floor)

    height_cm = _get_int(state, f"{REG_HEIGHT}-{car}")
    height_m = round(height_cm / 100.0, 2) if height_cm is not None else None

    car_calls_raw = _get_int(state, f"{REG_CAR_CALLS}-{car}")
    car_calls_mask = filter_floor_mask(car_calls_raw, floor_min=floor_min, floor_max=floor_max)

    run_lo = _get_int(state, f"{REG_RUN_LO}-{car}")
    run_hi = _get_int(state, f"{REG_RUN_HI}-{car}")
    run_number = (((run_hi or 0) << 16) | run_lo) if run_lo is not None else None

    fault_info = _get_int(state, f"{REG_FAULT_INFO}-{car}")
    fault_total = (fault_info & 0xFF) if fault_info is not None else None
    fault_current = ((fault_info >> 8) & 0xFF) if fault_info is not None else None
    latest_fault_code = _get_int(state, f"{REG_FAULT_CODE_1}-{car}")

    return {
        "raw_2120": status,
        "running": bool(status & (1 << 2)),
        "dir": direction,
        "maintenance": bool(status & (1 << 3)),
        "fault": bool(status & (1 << 5)),
        "parking": bool(status & (1 << 6)),
        "fire": bool(status & (1 << 7)),
        "independent": bool(status & (1 << 11)),
        "overload": overload,
        "door_fully_open": door_fully_open,
        "door_fully_closed": door_fully_closed,
        "door_opening": door_opening,
        "door_closing": door_closing,
        "door_open": door_fully_open or door_opening,
        "door_closed": door_fully_closed or door_closing,
        "leveling": leveling,
        "speed_mm_s": speed if speed is not None else 0,
        "current_raw": current_raw,
        "voltage_raw": voltage_raw,
        "raw_floor": raw_floor,
        "floor": floor,
        "floor_label": floor_label,
        "height_cm": height_cm,
        "height_m": height_m,
        "car_calls_mask": car_calls_mask,
        "run_number": run_number,
        "fault_total": fault_total,
        "fault_current": fault_current,
        "latest_fault_code": latest_fault_code,
    }


def _ctrl_traffic_flags(ctrl: dict) -> int:
    flags = 0
    if ctrl.get("maintenance"):
        flags |= TrafficFlag.MAINTENANCE
    if ctrl.get("fault"):
        flags |= TrafficFlag.FAULT
    if ctrl.get("fire"):
        flags |= TrafficFlag.FIRE
    if ctrl.get("independent"):
        flags |= TrafficFlag.INDEPENDENT
    if ctrl.get("parking"):
        flags |= TrafficFlag.PARKING
    if ctrl.get("overload"):
        flags |= TrafficFlag.OVERLOAD
    return flags


def _vib_sample(t_iso, t_ms, ts_utc, decoded, phase):
    return {
        "t": t_iso, "t_ms": t_ms, "ts_utc": ts_utc, "phase": phase,
        "temp": decoded.get("temperature"),
        "vx": decoded.get("speed_x"), "vy": decoded.get("speed_y"), "vz": decoded.get("speed_z"),
        "px": decoded.get("pos_x"), "py": decoded.get("pos_y"), "pz": decoded.get("pos_z"),
        "ax": decoded.get("accel_x"), "ay": decoded.get("accel_y"), "az": decoded.get("accel_z"),
    }


# ---------------------------------------------------------------------------
# Quản lý phiên
# ---------------------------------------------------------------------------

IDLE, RUNNING, CLOSING = "IDLE", "RUNNING", "CLOSING"


class SessionManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.state = IDLE
        self.session = None
        self.start_dt = None
        self.stop_dt = None
        self.close_deadline = None  # time.monotonic()
        self.vib_ring = deque()     # (recv_monotonic, t_iso, t_ms, ts_utc, decoded) cho pre-roll
        self.seen_stopped = False   # đã thấy trạng thái dừng kể từ khi kết nối?
        self.last_run_number = None
        os.makedirs(cfg.outdir, exist_ok=True)
        self.index_path = os.path.join(cfg.outdir, "index.csv")
        self._ensure_index()

    def _ensure_index(self):
        is_new = not os.path.exists(self.index_path) or os.path.getsize(self.index_path) == 0
        if is_new:
            with open(self.index_path, "a", newline="") as f:
                csv.DictWriter(f, fieldnames=INDEX_FIELDS).writeheader()

    # ---- callbacks từ SocketIOClient (chạy ở thread client) ----

    def on_vibration(self, merged, now=None, mono=None):
        now_dt = now if now is not None else datetime.now()
        t_iso = now_dt.isoformat(timespec="milliseconds")
        t_ms = int(now_dt.timestamp() * 1000)
        decoded = decode_vibration(merged)
        ts_utc = merged.get("TS")
        with self.lock:
            mono_now = mono if mono is not None else time.monotonic()
            # luôn nạp ring cho pre-roll, cắt theo PRE_ROLL_S
            self.vib_ring.append((mono_now, t_iso, t_ms, ts_utc, decoded))
            cutoff = mono_now - self.cfg.pre_roll
            while self.vib_ring and self.vib_ring[0][0] < cutoff:
                self.vib_ring.popleft()
            if self.session is not None and self.state in (RUNNING, CLOSING):
                if self.state == CLOSING and self.close_deadline is not None \
                        and mono_now > self.close_deadline:
                    return
                phase = "run" if self.state == RUNNING else "post"
                self.session["vibration"].append(
                    _vib_sample(t_iso, t_ms, ts_utc, decoded, phase))

    def on_elevator(self, merged, now=None, mono=None, packet_data=None):
        if packet_data is not None and not packet_touches_car(packet_data, self.cfg.car):
            return
        now_dt = now if now is not None else datetime.now()
        mono_now = mono if mono is not None else time.monotonic()
        floor_min = getattr(self.cfg, "floor_min", FLOOR_MIN)
        floor_max = getattr(self.cfg, "floor_max", FLOOR_MAX)
        ctrl = decode_elevator(merged, self.cfg.car, floor_min=floor_min, floor_max=floor_max)
        if ctrl is None:
            return
        with self.lock:
            if self.state == CLOSING and self.close_deadline is not None \
                    and mono_now >= self.close_deadline:
                self._finalize(self.stop_dt or now_dt)

            if self.cfg.nguong_chay <= 0:
                is_moving = ctrl["running"]
                is_stopped = not ctrl["running"]
            else:
                is_moving = ctrl["running"] and ctrl["speed_mm_s"] > self.cfg.nguong_chay
                is_stopped = (not ctrl["running"]) and ctrl["speed_mm_s"] <= SPEED_ZERO
            if is_stopped:
                self.seen_stopped = True

            if self.state == IDLE:
                if is_moving:
                    self._open(now_dt, ctrl)
            elif self.state == RUNNING:
                self._track(ctrl)
                if is_stopped:
                    self.state = CLOSING
                    self.stop_dt = now_dt
                    self.close_deadline = mono_now + max(
                        self.cfg.post_roll, T_DEBOUNCE)
            elif self.state == CLOSING:
                self._track(ctrl)
                if is_moving:  # chạy tiếp -> gộp lại, hủy đóng
                    self.state = RUNNING
                    self.stop_dt = None
                    self.close_deadline = None

            # ghi mẫu trạng thái vào phiên (sau khi máy trạng thái có thể vừa mở phiên,
            # để điểm mở phiên cũng được lưu)
            if self.session is not None:
                self.session["controller"].append({
                    "t": now_dt.isoformat(timespec="milliseconds"),
                    "t_ms": int(now_dt.timestamp() * 1000),
                    "raw_2120": ctrl["raw_2120"],
                    "running": ctrl["running"],
                    "dir": ctrl["dir"],
                    "speed_mm_s": ctrl["speed_mm_s"],
                    "floor": ctrl["floor"],
                    "floor_label": ctrl["floor_label"],
                    "height_cm": ctrl["height_cm"],
                    "current_raw": ctrl["current_raw"],
                    "voltage_raw": ctrl["voltage_raw"],
                    "leveling": ctrl["leveling"],
                    "door_open": ctrl["door_open"],
                    "door_closed": ctrl["door_closed"],
                    "overload": ctrl["overload"],
                    "car_calls_mask": ctrl["car_calls_mask"],
                    "run_number": ctrl["run_number"],
                })

    def on_connect(self):
        with self.lock:
            self.seen_stopped = False

    def on_disconnect(self, exc, now=None):
        with self.lock:
            print(f"Mất kết nối: {exc}", file=sys.stderr, flush=True)
            if self.session is not None:
                # đóng phiên dở, đánh dấu incomplete và gắn cờ REGISTER_GAP
                self.session["incomplete"] = True
                self.session["traffic_flags"] |= TrafficFlag.REGISTER_GAP
                end = self.stop_dt or (now if now is not None else datetime.now())
                self._finalize(end, forced=True)

    # ---- nhịp kiểm tra deadline (chạy ở thread ticker) ----

    def tick(self, now=None, mono=None):
        with self.lock:
            mono_now = mono if mono is not None else time.monotonic()
            if self.state == CLOSING and self.close_deadline is not None \
                    and mono_now >= self.close_deadline:
                now_dt = now if now is not None else datetime.now()
                self._finalize(self.stop_dt or now_dt)

    # ---- nội bộ (gọi khi đã giữ lock) ----

    def _open(self, now_dt, ctrl):
        sid = now_dt.strftime("%Y-%m-%dT%H-%M-%S")
        start_ms = int(now_dt.timestamp() * 1000)
        self.start_dt = now_dt
        self.session = {
            "session_id": sid,
            "car": self.cfg.car,
            "direction": ctrl["dir"],
            "start_ms": start_ms,
            "end_ms": None,
            "start_local": now_dt.isoformat(timespec="milliseconds"),
            "end_local": None,
            "duration_s": None,
            "speed_max_mm_s": ctrl["speed_mm_s"],
            "current_max_abs": (
                abs(ctrl["current_raw"]) if ctrl["current_raw"] is not None else None
            ),
            "voltage_max": ctrl["voltage_raw"],
            "floor_from": ctrl["floor"],
            "floor_from_label": ctrl["floor_label"],
            "floor_to": ctrl["floor"],
            "floor_to_label": ctrl["floor_label"],
            "height_from_cm": ctrl["height_cm"],
            "height_to_cm": ctrl["height_cm"],
            "run_number_start": ctrl["run_number"],
            "run_number": ctrl["run_number"],
            "run_counter_delta": None,
            "pre_roll_s": self.cfg.pre_roll,
            "post_roll_s": self.cfg.post_roll,
            "flags": {
                "maintenance": ctrl["maintenance"],
                "fault": ctrl["fault"],
                "parking": ctrl["parking"],
                "fire": ctrl["fire"],
                "independent": ctrl["independent"],
                "overload": ctrl["overload"],
            },
            "traffic_flags": _ctrl_traffic_flags(ctrl),
            "incomplete": not self.seen_stopped,  # vào giữa chuyến lúc khởi động
            "vibration": [],
            "controller": [],
        }
        # nạp pre-roll từ ring
        for _mono, t_iso, t_ms, ts_utc, decoded in self.vib_ring:
            self.session["vibration"].append(
                _vib_sample(t_iso, t_ms, ts_utc, decoded, "pre"))
        self.state = RUNNING

    def _track(self, ctrl):
        s = self.session
        if s is None:
            return
        if ctrl["speed_mm_s"] > s["speed_max_mm_s"]:
            s["speed_max_mm_s"] = ctrl["speed_mm_s"]
        if ctrl["current_raw"] is not None:
            cur_abs = abs(ctrl["current_raw"])
            if s["current_max_abs"] is None or cur_abs > s["current_max_abs"]:
                s["current_max_abs"] = cur_abs
        if ctrl["voltage_raw"] is not None:
            if s["voltage_max"] is None or ctrl["voltage_raw"] > s["voltage_max"]:
                s["voltage_max"] = ctrl["voltage_raw"]
        if ctrl["floor"] is not None:
            s["floor_to"] = ctrl["floor"]
            s["floor_to_label"] = ctrl["floor_label"]
        if ctrl["height_cm"] is not None:
            s["height_to_cm"] = ctrl["height_cm"]
        if ctrl["run_number"] is not None:
            # 8448 thường tăng trễ 1 chu kỳ sau khi bit2=1 -> cập nhật liên tục trong phiên
            s["run_number"] = ctrl["run_number"]
        if s["direction"] is None and ctrl["dir"]:
            s["direction"] = ctrl["dir"]
        for flag_name in ("maintenance", "fault", "parking", "fire", "independent", "overload"):
            if ctrl[flag_name]:
                s["flags"][flag_name] = True
        s["traffic_flags"] |= _ctrl_traffic_flags(ctrl)

    def _finalize(self, end_dt, forced=False):
        s = self.session
        if s is None:
            self._reset()
            return
        if forced:
            s["traffic_flags"] |= TrafficFlag.REGISTER_GAP
        duration = (end_dt - self.start_dt).total_seconds() if self.start_dt else 0.0
        s["end_ms"] = int(end_dt.timestamp() * 1000)
        s["end_local"] = end_dt.isoformat(timespec="milliseconds")
        s["duration_s"] = round(duration, 3)

        # Lọc phiên quá ngắn (jog/releveling, hoặc đuôi chuyển động bắt được lúc
        # khởi động). Chỉ bỏ qua bộ lọc khi mất kết nối giữa chừng (forced): đó là
        # một chuyến thật bị cắt cụt phía ta, nên vẫn giữ lại dù ngắn.
        if not forced and duration < self.cfg.min_duration:
            tag = " incomplete" if s["incomplete"] else ""
            print(f"Bỏ phiên rác{tag} (thời lượng {duration:.2f}s < {self.cfg.min_duration}s)",
                  file=sys.stderr, flush=True)
            self._reset()
            return

        run_counter_delta = None
        if s["run_number"] is not None:
            if self.last_run_number is not None:
                run_counter_delta = s["run_number"] - self.last_run_number
            self.last_run_number = s["run_number"]
        s["run_counter_delta"] = run_counter_delta

        self._write(s)
        fl_from = s["floor_from_label"] if s["floor_from_label"] is not None else "?"
        fl_to = s["floor_to_label"] if s["floor_to_label"] is not None else "?"
        print(f"Phiên {s['session_id']} [{s['direction']}] {duration:.2f}s "
              f"tầng {fl_from}->{fl_to} v_max={s['speed_max_mm_s']}mm/s "
              f"rn={s['run_number']} n_vib={len(s['vibration'])}"
              + ("  (INCOMPLETE)" if s["incomplete"] else ""),
              file=sys.stderr, flush=True)
        self._reset()

    def _reset(self):
        self.state = IDLE
        self.session = None
        self.start_dt = None
        self.stop_dt = None
        self.close_deadline = None

    def _write(self, s):
        direction = s["direction"] or "na"
        fname = f"{s['session_id']}_{direction}.json"
        path = os.path.join(self.cfg.outdir, fname)
        # tránh ghi đè nếu trùng id (hai phiên trong cùng một giây)
        n = 1
        while os.path.exists(path):
            path = os.path.join(self.cfg.outdir, f"{s['session_id']}_{direction}_{n}.json")
            n += 1
        with open(path, "w") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        with open(self.index_path, "a", newline="") as f:
            csv.DictWriter(f, fieldnames=INDEX_FIELDS).writerow({
                "session_id": s["session_id"],
                "car": s["car"],
                "start_ms": s["start_ms"],
                "end_ms": s["end_ms"],
                "start_local": s["start_local"],
                "end_local": s["end_local"],
                "duration_s": s["duration_s"],
                "direction": s["direction"],
                "speed_max_mm_s": s["speed_max_mm_s"],
                "current_max_abs": s["current_max_abs"],
                "floor_from": s["floor_from"],
                "floor_to": s["floor_to"],
                "height_from_cm": s["height_from_cm"],
                "height_to_cm": s["height_to_cm"],
                "run_number": s["run_number"],
                "traffic_flags": s["traffic_flags"],
                "n_vib": len(s["vibration"]),
                "incomplete": s["incomplete"],
            })


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Thu thập rung ES-VS-01 cắt theo phiên chạy thang máy (car 1)")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--path", default=SOCKETIO_PATH)
    ap.add_argument("--insecure", action="store_true",
                    help="Bỏ qua kiểm tra chứng chỉ TLS (chứng chỉ tự ký)")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--reconnect", type=float, default=3.0)
    ap.add_argument("--outdir", default="data/sessions", help="Thư mục lưu phiên")
    ap.add_argument("--car", type=int, default=CAR, help="Cabin theo dõi (mặc định 1)")
    ap.add_argument("--floor-min", type=int, default=FLOOR_MIN,
                    help=f"Chỉ số tầng thấp nhất (mặc định {FLOOR_MIN} = B)")
    ap.add_argument("--floor-max", type=int, default=FLOOR_MAX,
                    help=f"Chỉ số tầng cao nhất (mặc định {FLOOR_MAX})")
    ap.add_argument("--vib-sn", default=VIB_SN)
    ap.add_argument("--vib-level", default=VIB_LEVEL)
    ap.add_argument("--elev-sn", default=ELEV_SN)
    ap.add_argument("--elev-level", default=ELEV_LEVEL)
    ap.add_argument("--nguong-chay", type=float, default=NGUONG_CHAY,
                    help=f"Ngưỡng tốc độ coi là đang chạy, mm/s (mặc định {NGUONG_CHAY}, <=0 bám bit2)")
    ap.add_argument("--min-duration", type=float, default=MIN_DURATION,
                    help=f"Thời lượng tối thiểu của phiên, giây (mặc định {MIN_DURATION})")
    ap.add_argument("--pre-roll", type=float, default=PRE_ROLL_S,
                    help=f"Đệm trước phiên, giây (mặc định {PRE_ROLL_S})")
    ap.add_argument("--post-roll", type=float, default=POST_ROLL_S,
                    help=f"Đệm sau phiên, giây (mặc định {POST_ROLL_S})")
    args = ap.parse_args()

    mgr = SessionManager(args)
    client = None

    def on_data(sn, level, merged):
        if sn == args.vib_sn:
            mgr.on_vibration(merged)
        elif sn == args.elev_sn:
            pkt = client.last_packet if client is not None else None
            pkt_data = pkt.get("data") if isinstance(pkt, dict) else None
            mgr.on_elevator(merged, packet_data=pkt_data)

    subs = [
        {"sn": args.vib_sn, "level": args.vib_level},
        {"sn": args.elev_sn, "level": args.elev_level},
    ]
    client = SocketIOClient(
        args.url, subs, on_data, path=args.path, insecure=args.insecure,
        timeout=args.timeout,
        on_connect=lambda: (mgr.on_connect(),
                            print(f"Đã subscribe VS01 + thang (car {args.car}). "
                                  f"Đang chờ phiên chạy... Ctrl+C để dừng.",
                                  file=sys.stderr)),
        on_disconnect=mgr.on_disconnect)

    # thread nhịp kiểm tra deadline đóng phiên
    stop_flag = threading.Event()

    def ticker():
        while not stop_flag.is_set():
            time.sleep(TICK_INTERVAL)
            mgr.tick()

    t = threading.Thread(target=ticker, daemon=True)
    t.start()

    print(f"Đang kết nối {client._ws_url()} ...", file=sys.stderr)
    print(f"Lưu phiên vào: {os.path.abspath(args.outdir)}", file=sys.stderr)
    try:
        client.run_forever(reconnect=args.reconnect)
    except KeyboardInterrupt:
        print("\nĐã dừng.", file=sys.stderr)
        client.stop()
    finally:
        stop_flag.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
