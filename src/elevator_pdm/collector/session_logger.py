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
              8472-<car>  đầu ra cửa (bit5=opening, bit6=closing)
              8473-<car>  tốc độ chạy (mm/s, không chia)
              8480-<car>  trạng thái (bit0=lên, bit1=xuống, bit2=chạy, bit3=bảo trì,
                                      bit5=lỗi, bit6=khóa, bit7=cháy, bit11=độc lập)
              8481-<car>  dòng điện (signed 16-bit bù hai)
              8482-<car>  điện áp (unsigned 16-bit)
              12288/12290 thống kê lỗi và mã lỗi gần nhất. iot_core hiện KHÔNG publish
                          khối 0x3000+ (kiểm gói full 2026-11-17), nên các trường này là null.

Nhịp dữ liệu controller (iot_core đã ở mức tối đa; đo live 2026-11-17, 10 phút):
  gói ~0.9 s/lần (trung vị); khi chạy mỗi cabin có mẫu mới ~1 s/lần, tối đa ~4.7 s.
  Khi đứng yên iot_core chỉ gửi lúc có thay đổi, có thể im lặng hàng phút.
  Vì vậy mốc mở/đóng phiên là mốc *phát hiện*, trễ hơn mốc thật tối đa một khoảng
  start_uncertainty_s / stop_uncertainty_s; các trường *_max là max trên các mẫu đã lấy,
  không phải đỉnh thật.

Phát hiện phiên (máy trạng thái IDLE -> RUNNING -> CLOSING -> SETTLING -> IDLE):
  - Mặc định NGUONG_CHAY=0.0: mở khi bit2=1, dừng khi bit2=0 (khớp CabinTimeline).
  - Nếu đặt --nguong-chay > 0: đòi hỏi thêm speed > nguong_chay.
  - CLOSING (post-roll): còn nhận mẫu rung "post"; bit2=1 trở lại thì gộp vào chuyến.
  - SETTLING (--floor-settle): chỉ đọc tiếp tầng/chiều cao vì 8465 có thể đổi sau khi dừng;
    chuyến mới bắt đầu thì chốt phiên cũ ngay.
  - floor_from/height_from lấy từ mẫu controller "đứng yên" gần nhất trước chuyến.
  - Lọc rác: thời lượng < MIN_DURATION thì bỏ (trừ forced=True khi mất kết nối).
  - Pha mẫu rung: pre | start_window | run | stop_window | post. *_window là vùng không
    chắc cabin đang chạy hay đứng (giữa hai mẫu controller có trạng thái khác nhau).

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
import signal
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime

from elevator_pdm.collector.socketio_client import SocketIOClient
from elevator_pdm.collector.es_vs_01_ws import decode as decode_vibration, to_signed16

# ---- Mặc định ----
DEFAULT_URL = "http://127.0.0.1:3000"
SOCKETIO_PATH = "/socket.io/"

VIB_SN = "VS01"
VIB_LEVEL = "2026010900100098"
ELEV_SN = "2026010900100098"
ELEV_LEVEL = "2026010900100098"
CARS = (1, 2)  # SmartCabin gộp 2 cabin
VIB_CAR = 1    # VS01 gắn ở máy kéo car 1

FLOOR_MIN = 0
FLOOR_MAX = 9

NGUONG_CHAY = 0.0      # mm/s — <= 0: bám bit2 (8480) khớp CabinTimeline; > 0: lọc theo tốc độ
SPEED_ZERO = 5.0       # mm/s — dùng khi nguong_chay > 0
MIN_DURATION = 1.5     # s — phiên ngắn hơn bị loại (jog/releveling)
T_DEBOUNCE = 0.8       # s — gộp khoảng dừng ngắn trong post-roll
PRE_ROLL_S = 2.0
POST_ROLL_S = 2.0
# Hai giá trị dưới theo khoảng cách lớn nhất giữa hai mẫu controller khi đang chạy, đo live
# 2026-11-17: 4.3 s (car 1) / 4.7 s (car 2).
FLOOR_SETTLE_S = 5.0      # s — sau khi dừng, đọc tiếp 8465/8464 để chốt tầng đến
START_WINDOW_MAX_S = 5.0  # s — giới hạn vùng start_window giữ thêm trong pre-roll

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
    # Thiếu một trong hai word thì không đoán (giá trị 16-bit sẽ lệch k*65536 so với thật).
    run_number = ((run_hi << 16) | run_lo) if run_lo is not None and run_hi is not None else None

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


RUN_WORD = 1 << 16
RUN_MAX_STEP = 10000  # chuyến — bước nhảy hợp lý tối đa giữa hai lần đọc (mất kết nối lâu)


def reconcile_run_number(prev, candidate):
    """Chống đọc lệch word khi 8448 tràn 65535 -> 0.

    8448 (thấp) và 8449 (cao) là hai key riêng trong gói delta. Nếu chúng tới ở hai gói khác
    nhau đúng lúc tràn, giá trị ghép tạm thời lệch đúng ±65536. Chọn trong {c, c±65536} giá
    trị gần `prev` nhất; nếu vẫn xa hơn RUN_MAX_STEP (bộ đếm bị reset, mất kết nối rất lâu)
    thì nhận `candidate` làm mốc mới.
    """
    if candidate is None or prev is None:
        return candidate
    best = min((candidate, candidate + RUN_WORD, candidate - RUN_WORD),
               key=lambda x: abs(x - prev))
    if abs(best - prev) <= RUN_MAX_STEP:
        return best
    return candidate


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

IDLE, RUNNING, CLOSING, SETTLING = "IDLE", "RUNNING", "CLOSING", "SETTLING"

SESSION_FLAG_NAMES = ("maintenance", "fault", "parking", "fire", "independent", "overload")


def _ms(dt) -> int:
    return int(dt.timestamp() * 1000)


def _first_not_none(*values):
    for v in values:
        if v is not None:
            return v
    return None


class SessionManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.floor_min = getattr(cfg, "floor_min", FLOOR_MIN)
        self.floor_max = getattr(cfg, "floor_max", FLOOR_MAX)
        self.floor_settle = float(getattr(cfg, "floor_settle", FLOOR_SETTLE_S))
        self.start_window_max = float(getattr(cfg, "start_window_max", START_WINDOW_MAX_S))
        self.lock = threading.Lock()
        self.state = IDLE
        self.session = None
        self.start_dt = None
        self.stop_dt = None
        self.post_deadline = None    # time.monotonic(): hết post-roll / cửa sổ gộp chuyến
        self.settle_deadline = None  # time.monotonic(): hết chờ tầng ổn định -> chốt phiên
        self.vib_ring = deque()      # (recv_monotonic, t_iso, t_ms, ts_utc, decoded) cho pre-roll
        self.seen_stopped = False    # đã thấy trạng thái dừng kể từ khi kết nối?
        self.last_stopped_ms = None  # t_ms của mẫu controller "đứng yên" gần nhất
        self.last_stopped_ctrl = None
        self.last_running_ms = None  # t_ms của mẫu controller "đang chạy" gần nhất trong phiên
        self.last_run_number = None       # run_number của phiên đã ghi gần nhất
        self.last_seen_run_number = None  # run_number đọc gần nhất (mốc cho reconcile)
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
        t_ms = _ms(now_dt)
        decoded = decode_vibration(merged)
        ts_utc = merged.get("TS")
        with self.lock:
            mono_now = mono if mono is not None else time.monotonic()
            self._advance(mono_now, now_dt)
            # ring giữ đủ cho pre-roll + vùng start_window tối đa
            self.vib_ring.append((mono_now, t_iso, t_ms, ts_utc, decoded))
            cutoff = mono_now - (self.cfg.pre_roll + self.start_window_max)
            while self.vib_ring and self.vib_ring[0][0] < cutoff:
                self.vib_ring.popleft()
            if self.state == RUNNING:
                phase = "run"
            elif self.state == CLOSING:
                phase = "post"
            else:  # IDLE hoặc SETTLING (đã hết post-roll): không gắn vào phiên
                return
            self.session["vibration"].append(
                _vib_sample(t_iso, t_ms, ts_utc, decoded, phase))

    def on_elevator(self, merged, now=None, mono=None, packet_data=None):
        if packet_data is not None and not packet_touches_car(packet_data, self.cfg.car):
            return
        now_dt = now if now is not None else datetime.now()
        mono_now = mono if mono is not None else time.monotonic()
        t_ms = _ms(now_dt)
        ctrl = decode_elevator(merged, self.cfg.car,
                               floor_min=self.floor_min, floor_max=self.floor_max)
        if ctrl is None:
            return
        with self.lock:
            ctrl["run_number"] = reconcile_run_number(self.last_seen_run_number,
                                                      ctrl["run_number"])
            if ctrl["run_number"] is not None:
                self.last_seen_run_number = ctrl["run_number"]
            self._advance(mono_now, now_dt)

            if self.cfg.nguong_chay <= 0:
                is_moving = ctrl["running"]
                is_stopped = not ctrl["running"]
            else:
                is_moving = ctrl["running"] and ctrl["speed_mm_s"] > self.cfg.nguong_chay
                is_stopped = (not ctrl["running"]) and ctrl["speed_mm_s"] <= SPEED_ZERO

            if self.state == SETTLING and is_moving:
                # chuyến mới bắt đầu trước khi hết thời gian chờ tầng: chốt phiên cũ trước
                self._finalize(self.stop_dt)
            elif self.state == CLOSING and is_moving and self._is_new_trip_in_closing(ctrl):
                # Đảo chiều nhanh hoặc bộ đếm chuyến đã tăng trong cửa sổ post-roll:
                # chốt phiên cũ tại mốc dừng để không gộp 2 chuyến liên tiếp thành 1.
                self._finalize(self.stop_dt)

            if self.state == IDLE:
                if is_moving:
                    self._open(now_dt, t_ms, ctrl)
            elif self.state == RUNNING:
                self._track(ctrl)
                if is_stopped:
                    self._begin_close(now_dt, t_ms, mono_now)
            elif self.state == CLOSING:
                self._track(ctrl)
                if is_moving:  # chạy tiếp trong cửa sổ gộp -> cùng một chuyến
                    self._resume()
            elif self.state == SETTLING:
                self._track_position(ctrl)

            # ghi mẫu trạng thái vào phiên (sau máy trạng thái để điểm mở phiên cũng được lưu)
            if self.session is not None:
                if is_moving:
                    self.last_running_ms = t_ms
                    self.session["n_ctrl_run"] += 1
                self.session["controller"].append({
                    "t": now_dt.isoformat(timespec="milliseconds"),
                    "t_ms": t_ms,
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

            if is_stopped:
                self.seen_stopped = True
                self.last_stopped_ms = t_ms
                self.last_stopped_ctrl = ctrl

    def on_connect(self):
        with self.lock:
            # cabin có thể đã di chuyển trong lúc mất kết nối
            self.seen_stopped = False
            self.last_stopped_ms = None
            self.last_stopped_ctrl = None

    def on_disconnect(self, exc, now=None):
        with self.lock:
            print(f"Mất kết nối (car {self.cfg.car}): {exc}", file=sys.stderr, flush=True)
            self._flush_open(now)

    def shutdown(self, now=None):
        """Chương trình dừng (Ctrl+C / SIGTERM của systemd): ghi nốt phiên đang mở."""
        with self.lock:
            self._flush_open(now)

    def _flush_open(self, now):
        if self.session is None:
            return
        if self.state == RUNNING:
            # chưa thấy dừng: chuyến bị cắt cụt -> incomplete + REGISTER_GAP
            self.session["incomplete"] = True
            self.session["traffic_flags"] |= TrafficFlag.REGISTER_GAP
            self._finalize(now if now is not None else datetime.now(), forced=True)
        else:
            # CLOSING/SETTLING: đã thấy dừng nên chuyến trọn vẹn, chỉ mất phần chờ tầng
            self._finalize(self.stop_dt)

    # ---- nhịp kiểm tra deadline (chạy ở thread ticker) ----

    def tick(self, now=None, mono=None):
        with self.lock:
            mono_now = mono if mono is not None else time.monotonic()
            self._advance(mono_now, now if now is not None else datetime.now())

    # ---- nội bộ (gọi khi đã giữ lock) ----

    def _advance(self, mono_now, now_dt):
        """Theo thời gian: CLOSING -> SETTLING khi hết post-roll, SETTLING -> chốt phiên."""
        if self.state == CLOSING and mono_now >= self.post_deadline:
            self.state = SETTLING
        if self.state == SETTLING and mono_now >= self.settle_deadline:
            self._finalize(self.stop_dt or now_dt)

    def _open(self, now_dt, t_ms, ctrl):
        sid = now_dt.strftime("%Y-%m-%dT%H-%M-%S")
        self.start_dt = now_dt
        # Tầng/chiều cao xuất phát lấy từ mẫu đứng yên gần nhất: mẫu "đang chạy" đầu tiên
        # có thể tới khi cabin đã qua 1-2 tầng (mỗi cabin chỉ có mẫu mới ~5-6 s/lần).
        ref = self.last_stopped_ctrl or {}
        floor_from = _first_not_none(ref.get("floor"), ctrl["floor"])
        height_from = _first_not_none(ref.get("height_cm"), ctrl["height_cm"])

        # Vùng start_window = (mẫu đứng yên gần nhất, mốc phát hiện chạy], tối đa START_WINDOW_MAX.
        pre_ms = int(self.cfg.pre_roll * 1000)
        if self.last_stopped_ms is not None:
            window_lo = max(self.last_stopped_ms, t_ms - int(self.start_window_max * 1000))
            start_uncertainty = round((t_ms - self.last_stopped_ms) / 1000.0, 3)
        else:
            window_lo = None
            start_uncertainty = None

        self.session = {
            "session_id": sid,
            "car": self.cfg.car,
            "direction": ctrl["dir"],
            "start_ms": t_ms,
            "end_ms": None,
            "start_local": now_dt.isoformat(timespec="milliseconds"),
            "end_local": None,
            "duration_s": None,
            "start_uncertainty_s": start_uncertainty,
            "stop_uncertainty_s": None,
            "n_ctrl_run": 0,
            "speed_max_mm_s": ctrl["speed_mm_s"],
            "current_max_abs": (
                abs(ctrl["current_raw"]) if ctrl["current_raw"] is not None else None
            ),
            "voltage_max": ctrl["voltage_raw"],
            "floor_from": floor_from,
            "floor_from_label": format_floor_label(floor_from),
            "floor_to": ctrl["floor"],
            "floor_to_label": ctrl["floor_label"],
            "height_from_cm": height_from,
            "height_to_cm": ctrl["height_cm"],
            "run_number_start": ctrl["run_number"],
            "run_number": ctrl["run_number"],
            "run_counter_delta": None,
            "pre_roll_s": self.cfg.pre_roll,
            "post_roll_s": self.cfg.post_roll,
            "floor_settle_s": self.floor_settle,
            "flags": {name: ctrl[name] for name in SESSION_FLAG_NAMES},
            "traffic_flags": _ctrl_traffic_flags(ctrl),
            # 12288/12290: iot_core hiện không publish -> null; tự có giá trị nếu được bổ sung
            "fault": {
                "total_start": ctrl["fault_total"],
                "total_end": ctrl["fault_total"],
                "current_end": ctrl["fault_current"],
                "latest_code_end": ctrl["latest_fault_code"],
            },
            "incomplete": not self.seen_stopped,  # vào giữa chuyến lúc khởi động
            "vibration": [],
            "controller": [],
        }
        # nạp pre-roll / start_window từ ring
        for _mono, v_iso, v_ms, ts_utc, decoded in self.vib_ring:
            if window_lo is None:
                # không biết lúc nào còn đứng yên -> cả pre-roll là vùng không chắc
                if v_ms < t_ms - pre_ms:
                    continue
                phase = "start_window"
            else:
                if v_ms < window_lo - pre_ms:
                    continue
                phase = "pre" if v_ms <= window_lo else "start_window"
            self.session["vibration"].append(_vib_sample(v_iso, v_ms, ts_utc, decoded, phase))
        self.state = RUNNING

    def _begin_close(self, now_dt, t_ms, mono_now):
        s = self.session
        self.state = CLOSING
        self.stop_dt = now_dt
        post = max(self.cfg.post_roll, T_DEBOUNCE)
        self.post_deadline = mono_now + post
        self.settle_deadline = mono_now + max(post, self.floor_settle)
        if self.last_running_ms is not None:
            # mốc dừng thật nằm trong (mẫu "đang chạy" cuối, mốc phát hiện dừng]
            s["stop_uncertainty_s"] = round((t_ms - self.last_running_ms) / 1000.0, 3)
            for v in s["vibration"]:
                if v["phase"] == "run" and v["t_ms"] > self.last_running_ms:
                    v["phase"] = "stop_window"

    def _is_new_trip_in_closing(self, ctrl) -> bool:
        """Nhận diện chuyến mới bắt đầu ngay trong pha CLOSING (đảo chiều hoặc tăng run_number)."""
        s = self.session
        if s is None:
            return False
        prev_dir = s.get("direction")
        new_dir = ctrl.get("dir")
        if prev_dir in ("up", "down") and new_dir in ("up", "down") and new_dir != prev_dir:
            return True
        prev_rn = s.get("run_number")
        new_rn = ctrl.get("run_number")
        if prev_rn is not None and new_rn is not None and new_rn > prev_rn:
            return True
        return False

    def _resume(self):
        s = self.session
        for v in s["vibration"]:
            if v["phase"] in ("stop_window", "post"):
                v["phase"] = "run"
        s["stop_uncertainty_s"] = None
        self.state = RUNNING
        self.stop_dt = None
        self.post_deadline = None
        self.settle_deadline = None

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
        if s["direction"] is None and ctrl["dir"]:
            s["direction"] = ctrl["dir"]
        for flag_name in SESSION_FLAG_NAMES:
            if ctrl[flag_name]:
                s["flags"][flag_name] = True
        s["traffic_flags"] |= _ctrl_traffic_flags(ctrl)
        self._track_position(ctrl)

    def _track_position(self, ctrl):
        """Tầng, chiều cao, bộ đếm chuyến, lỗi: cập nhật cả trong lúc chờ tầng ổn định."""
        s = self.session
        if s is None:
            return
        if ctrl["floor"] is not None:
            s["floor_to"] = ctrl["floor"]
            s["floor_to_label"] = ctrl["floor_label"]
        if ctrl["height_cm"] is not None:
            s["height_to_cm"] = ctrl["height_cm"]
        if ctrl["run_number"] is not None:
            # 8448 thường tăng trễ 1 chu kỳ sau khi bit2=1 -> cập nhật liên tục trong phiên
            s["run_number"] = ctrl["run_number"]
        fault = s["fault"]
        if ctrl["fault_total"] is not None:
            if fault["total_start"] is None:
                fault["total_start"] = ctrl["fault_total"]
            fault["total_end"] = ctrl["fault_total"]
        if ctrl["fault_current"] is not None:
            fault["current_end"] = ctrl["fault_current"]
        if ctrl["latest_fault_code"] is not None:
            fault["latest_code_end"] = ctrl["latest_fault_code"]

    def _finalize(self, end_dt, forced=False):
        s = self.session
        if s is None:
            self._reset()
            return
        if forced:
            s["traffic_flags"] |= TrafficFlag.REGISTER_GAP
        duration = (end_dt - self.start_dt).total_seconds() if self.start_dt else 0.0
        s["end_ms"] = _ms(end_dt)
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
        self.post_deadline = None
        self.settle_deadline = None
        self.last_running_ms = None

    def _write(self, s):
        direction = s["direction"] or "na"
        fname = f"{s['session_id']}_{direction}.json"
        path = os.path.join(self.cfg.outdir, fname)
        # tránh ghi đè nếu trùng id (hai phiên trong cùng một giây)
        n = 1
        while os.path.exists(path):
            path = os.path.join(self.cfg.outdir, f"{s['session_id']}_{direction}_{n}.json")
            n += 1
        # Ghi JSON atomic qua file tạm cùng thư mục để tránh file cụt khi mất điện
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=self.cfg.outdir,
                prefix=".tmp_",
                suffix=".json",
                delete=False,
            ) as tmp_f:
                tmp_path = tmp_f.name
                json.dump(s, tmp_f, ensure_ascii=False, indent=2)
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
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
# Nhiều cabin trên một kết nối
# ---------------------------------------------------------------------------

def car_config(args, car):
    """Cấu hình cho một cabin: cùng tham số, thư mục riêng <outdir>/car<N>."""
    cfg = argparse.Namespace(**vars(args))
    cfg.car = car
    cfg.outdir = os.path.join(args.outdir, f"car{car}")
    return cfg


class LoggerApp:
    """Một kết nối Socket.IO, một SessionManager cho mỗi cabin.

    Mẫu VS01 chỉ gắn vào phiên của cabin `vib_car` (cảm biến nằm ở máy kéo cabin đó);
    phiên của cabin khác chỉ có dữ liệu controller.
    """

    def __init__(self, args):
        self.args = args
        self.managers = {car: SessionManager(car_config(args, car)) for car in args.cars}
        self.vib_manager = self.managers.get(args.vib_car)

    def subscriptions(self):
        subs = [{"sn": self.args.elev_sn, "level": self.args.elev_level}]
        if self.vib_manager is not None:
            subs.insert(0, {"sn": self.args.vib_sn, "level": self.args.vib_level})
        return subs

    def on_data(self, sn, merged, packet_data=None, now=None, mono=None):
        if sn == self.args.vib_sn:
            if self.vib_manager is not None:
                self.vib_manager.on_vibration(merged, now=now, mono=mono)
        elif sn == self.args.elev_sn:
            for mgr in self.managers.values():
                mgr.on_elevator(merged, now=now, mono=mono, packet_data=packet_data)

    def on_connect(self):
        for mgr in self.managers.values():
            mgr.on_connect()

    def on_disconnect(self, exc):
        for mgr in self.managers.values():
            mgr.on_disconnect(exc)

    def tick(self, now=None, mono=None):
        for mgr in self.managers.values():
            mgr.tick(now=now, mono=mono)

    def shutdown(self, now=None):
        for mgr in self.managers.values():
            mgr.shutdown(now=now)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Thu thập dữ liệu controller (+ rung ES-VS-01) cắt theo phiên chạy thang máy")
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--path", default=SOCKETIO_PATH)
    ap.add_argument("--insecure", action="store_true",
                    help="Bỏ qua kiểm tra chứng chỉ TLS (chứng chỉ tự ký)")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--reconnect", type=float, default=3.0)
    ap.add_argument("--outdir", default="data/sessions",
                    help="Thư mục lưu phiên; mỗi cabin một thư mục con car<N>")
    ap.add_argument("--car", dest="cars", type=int, nargs="+", default=list(CARS),
                    help=f"Các cabin theo dõi (mặc định {' '.join(map(str, CARS))})")
    ap.add_argument("--vib-car", type=int, default=VIB_CAR,
                    help=f"Cabin có cảm biến VS01, nhận mẫu rung (mặc định {VIB_CAR}; 0 = bỏ rung)")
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
    ap.add_argument("--floor-settle", type=float, default=FLOOR_SETTLE_S,
                    help="Sau khi dừng, đọc tiếp tầng/chiều cao bao lâu để chốt tầng đến, giây "
                         f"(mặc định {FLOOR_SETTLE_S}; chuyến mới bắt đầu thì chốt sớm)")
    ap.add_argument("--start-window-max", type=float, default=START_WINDOW_MAX_S,
                    help="Giới hạn vùng start_window giữ thêm trước mốc phát hiện chạy, giây "
                         f"(mặc định {START_WINDOW_MAX_S})")
    args = ap.parse_args()
    args.cars = sorted(set(args.cars))
    if args.vib_car and args.vib_car not in args.cars:
        print(f"Cảnh báo: --vib-car {args.vib_car} không nằm trong --car {args.cars}, "
              f"bỏ qua dữ liệu VS01.", file=sys.stderr)

    app = LoggerApp(args)
    client = None

    def on_data(sn, level, merged):
        pkt = client.last_packet if client is not None else None
        pkt_data = pkt.get("data") if isinstance(pkt, dict) else None
        app.on_data(sn, merged, packet_data=pkt_data)

    def on_connect():
        app.on_connect()
        vib = f"VS01 -> car {args.vib_car}" if app.vib_manager is not None else "không có rung"
        print(f"Đã subscribe thang (car {', '.join(map(str, args.cars))}; {vib}). "
              f"Đang chờ phiên chạy... Ctrl+C để dừng.", file=sys.stderr, flush=True)

    stopping = threading.Event()

    def on_disconnect(exc):
        # lúc đang dừng, socket bị đóng chủ động: không phải mất kết nối, shutdown() ghi phiên
        if not stopping.is_set():
            app.on_disconnect(exc)

    client = SocketIOClient(
        args.url, app.subscriptions(), on_data, path=args.path, insecure=args.insecure,
        timeout=args.timeout, on_connect=on_connect, on_disconnect=on_disconnect)

    def request_stop(signum=None, frame=None):
        stopping.set()
        client.stop()

    # SIGTERM (systemctl stop/restart): đóng socket để run_forever thoát, không ném
    # exception giữa lúc đang giữ lock của SessionManager.
    signal.signal(signal.SIGTERM, request_stop)

    # thread nhịp kiểm tra deadline đóng phiên
    stop_flag = threading.Event()

    def ticker():
        while not stop_flag.is_set():
            time.sleep(TICK_INTERVAL)
            app.tick()

    t = threading.Thread(target=ticker, daemon=True)
    t.start()

    print(f"Đang kết nối {client._ws_url()} ...", file=sys.stderr)
    for car, mgr in app.managers.items():
        print(f"Lưu phiên car {car} vào: {os.path.abspath(mgr.cfg.outdir)}", file=sys.stderr)
    try:
        client.run_forever(reconnect=args.reconnect)
    except KeyboardInterrupt:
        request_stop()
    finally:
        stop_flag.set()
        t.join(timeout=2 * TICK_INTERVAL)
        app.shutdown()  # ghi nốt phiên đang mở
        print("Đã dừng.", file=sys.stderr, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
