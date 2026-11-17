# Plan: Thu thập dữ liệu cảm biến rung theo từng phiên hoạt động của thang máy

> Trạng thái: **đã đồng bộ quy ước thanh ghi với `face_recog_app` (`src/elevator_registers.h`, `db/traffic.db`).**
> Liên quan: `es_vs_01_ws.py` (nhận rung qua Socket.IO), `Address_Elevator.md` (bảng địa chỉ biến tần), `es-vs-01-assessment.md` (giới hạn của cảm biến rung).

---

## 1. Mục tiêu

Ghi lại dữ liệu cảm biến rung ES-VS-01 (VS01) **cắt theo từng phiên chạy của thang máy car 1**: mỗi lần cabin bắt đầu chạy đến khi dừng là một "phiên" (session/trip), kèm hướng chạy (lên/xuống) và tốc độ trong suốt phiên.

Mỗi phiên lưu:
- Siêu dữ liệu: id phiên, thời điểm bắt đầu/kết thúc, thời lượng, hướng, tốc độ đỉnh, tầng đi–đến, số thứ tự chuyến.
- Chuỗi mẫu rung: nhiệt độ, vận tốc X/Y/Z, độ dời X/Y/Z, gia tốc X/Y/Z.
- Chuỗi trạng thái thang: cờ `8480-1`, tốc độ `8473-1`.

Giá trị: `es-vs-01-assessment.md` kết luận cảm biến rung **không tự** phân đoạn chuyến (chu kỳ nội bộ 1118 ms). Controller cung cấp mốc bắt đầu/kết thúc chính xác, nên hợp hai nguồn cho ta trip segmentation thật.

---

## 2. Hai nguồn dữ liệu — CẢ HAI qua Socket.IO iot_core

Một kết nối Socket.IO, subscribe hai thiết bị, cùng nghe sự kiện `CONN_DATA`. Mỗi thiết bị đẩy gói full đầu tiên rồi các gói delta khi có thay đổi ⇒ giữ state gộp **riêng cho từng sn** (như `es_vs_01_ws.py` đang làm cho rung).

### 2.1 Luồng rung — VS01 (gắn trên car 1)
- `CONN_SUBSCRIBE {sn:"VS01", level:"2026010900100098"}` → `CONN_DATA`.
- Key `<reg>-3` (ADDR 3): `0-3` nhiệt độ, `1-3..3-3` vận tốc, `4-3..6-3` độ dời, `10-3..12-3` gia tốc. Thô ÷10 (trừ `9-3` firmware).
- Nhịp ~1 giá trị mới mỗi **1118 ms**. Gói kèm `TS` — **giờ UTC** (lệch +7 so với local Pi). Xem §5.

### 2.2 Luồng trạng thái thang — "SmartCabin" sn `2026010900100098` (ĐÃ xác nhận bằng gói thật 2026-11-10)
- `CONN_SUBSCRIBE {sn:"2026010900100098", level:"2026010900100098"}` → `CONN_DATA`, Name="SmartCabin".
- Thiết bị gộp **2 cabin**: key `<reg>-1` (car 1) và `<reg>-2` (car 2). **Chỉ dùng car 1** (VS01 gắn ở đó).
- Socket gửi **giá trị RAW**, scale/bit do ta tự áp.

| Thanh ghi | Key theo car (`-1`/`-2`) | Scale/đọc | Dùng để |
|---|---|---|---|
| `0x2120` Trạng thái (8480) | `8480-<car>` | đọc theo bit | **bit2=chạy; bit0=lên; bit1=xuống; bit3=bảo trì; bit5=lỗi; bit6=khóa; bit7=cháy; bit11=độc lập** |
| `0x2119` Running Speed (8473) | `8473-<car>` | **mm/s, không chia** | tốc độ hiện tại |
| `0x2111` Tầng (8465) | `8465-<car>` | **0-based: `raw - 1`** (`1 = B -> 0`) | tầng đi → tầng đến (khớp `face_recog_app`) |
| `0x2100`/`0x2101` Số lần chạy (8448/8449) | `8448-<car>`,`8449-<car>` | 32-bit `cao<<16 \| thấp` | xác nhận/đếm phiên & join `traffic.db` |
| `0x2110` Chiều cao (8464) | `8464-<car>` | cm (`/100 → m`) | vị trí/quãng đường dọc giếng thang |
| `0x2113` Bằng tầng (8467) | `8467-<car>` | bit14 | xác nhận bằng tầng |
| `0x2117` CTB input (8471) | `8471-<car>` | bit2=quá tải, bit3=mở hết, bit4=đóng hết | cờ `OVERLOAD`, trạng thái cửa |
| `0x2118` Đầu ra cửa (8472) | `8472-<car>` | bit5=mở, bit6=đóng | trạng thái đóng/mở cửa |
| `0x2013` Gọi tầng cabin (8211) | `8211-<car>` | bitmask tầng 0-based | mask gọi tầng trong cabin |
| `0x2121`/`0x2122` Dòng/Áp (8481/8482) | `8481-<car>`,`8482-<car>` | `8481` signed 16-bit bù hai; `8482` uint16 | dòng điện & điện áp motor |
| `0x3000`/`0x3002` Lỗi biến tần (12288/12290) | `12288-<car>`,`12290-<car>` | 8 bit thấp=tổng lỗi, 8 bit cao=lỗi hiện tại | đếm & mã lỗi biến tần |

Mask bit `0x2120`: `RUNNING = v&0x0004`, `UP = v&0x0001`, `DOWN = v&0x0002`, `MAINTENANCE = v&0x0008`, `FAULT = v&0x0020`, `PARKING = v&0x0040`, `FIRE = v&0x0080`, `INDEPENDENT = v&0x0800`.
Cờ `traffic_flags` tổng hợp bitmask khớp `TrafficFlag` trong `face_recog_app/src/elevator_registers.h`: `REGISTER_GAP (1<<5)`, `SHUTDOWN (1<<8)`, `MAINTENANCE (1<<9)`, `FAULT (1<<10)`, `FIRE (1<<11)`, `INDEPENDENT (1<<12)`, `PARKING (1<<13)`, `OVERLOAD (1<<14)`.

> Kiểm chứng lúc đứng yên: `8480-1`=1280 (bit2=0), `8473-1`=0, `8465-1`=3 (tầng 3), `8464-1`=817 (8.17 m), `8448/8449-1` ≈ 507.793 chuyến. Tên sự kiện vẫn `CONN_DATA`; `Mode` chỉ là nhãn thông tin.

---

## 3. Máy trạng thái phát hiện phiên (event-driven, không poll)

Mỗi khi `8480-1`/`8473-1` đổi, gói delta tự đến; cập nhật state rồi chạy:

```
IDLE:
    khi RUNNING(8480-<car> bit2)==1 (và speed > NGUONG_CHAY nếu NGUONG_CHAY > 0):
        mở phiên; ghi start_ms/start_local, hướng (bit0/bit1), floor_from (8465-1),
                  height_from_cm (8464), run_number_start (8448/8449)
        -> RUNNING

RUNNING:
    gắn mọi mẫu rung + mẫu trạng thái thuộc đúng <car> vào phiên hiện tại
    cập nhật speed_max_mm_s, current_max_abs, voltage_max, floor_to, height_to_cm, run_number, traffic_flags
    khi RUNNING(bit2)==0 (và speed <= SPEED_ZERO nếu NGUONG_CHAY > 0):
        -> CLOSING (đặt hẹn giờ post-roll / T_DEBOUNCE)

CLOSING:
    tiếp tục nhận mẫu rung hậu kiểm ("post") tới close_deadline
    nếu RUNNING(bit2)==1 trở lại -> hủy đóng, quay lại RUNNING
    hết hạn close_deadline:
        nếu duration < MIN_DURATION -> loại (phiên rác); ngược lại chốt run_counter_delta, ghi JSON + index.csv
        -> IDLE
```

Chống nhiễu & đồng bộ với `CabinTimeline` (`face_recog_app`):
- Mặc định `NGUONG_CHAY = 0.0` (bám `bit2` của `8480`) vì thực tế gói `CONN_DATA` đầu tiên khi cabin khởi hành thường có `bit2=1` nhưng `8473` mới đạt `0–20 mm/s`; đặt `--nguong-chay > 0` nếu muốn lọc thêm theo tốc độ.
- Lọc gói `CONN_DATA` delta theo cabin (`packet_touches_car`) để bỏ qua các gói chỉ cập nhật cabin kia, tránh nhân bản mẫu giả.
- `8448` thường tăng **trễ 1 chu kỳ** sau khi `bit2` bật lên `1`, nên lưu `run_number_start` lúc mở phiên và cập nhật liên tục `run_number` trong suốt phiên để chốt đúng số chuyến lúc đóng phiên, kèm `run_counter_delta`.

---

## 4. Kiến trúc chương trình

Một tiến trình, một kết nối Socket.IO, subscribe 2 sn. Router theo sn:

```
                     +--(sn=VS01)-------------> giải mã rung ------------+
 [Socket.IO] --------+                                                    +--> [Session Manager] --> [ghi đĩa]
   CONN_DATA         +--(sn=2026...098, car1)--> giải mã 8480-1/8473-1 ---+          |
                                                 + máy trạng thái §3 ---------------+
```

- Tái dùng tầng WebSocket/Engine.IO/Socket.IO trong `es_vs_01_ws.py`; tách phần nhận/giải mã thành module dùng chung, hỗ trợ subscribe nhiều sn, giữ state theo sn.
- Máy trạng thái §3 chạy trên state của thang (car 1); mỗi mẫu rung tới được gắn vào phiên đang mở (nếu có).
- Tự kết nối lại khi rớt. Socket rớt giữa phiên → đánh dấu phiên `incomplete`.

### 4.1 Pre-roll / post-roll (BẬT, mặc định 2 s mỗi bên)
Giữ vòng đệm các mẫu rung **2 s trước** khi mở phiên và tiếp tục ghi **2 s sau** khi đóng phiên, để bắt transient nhả phanh/hãm phanh và bù độ trễ cảm biến. Chỉnh/tắt bằng tham số `PRE_ROLL_S`, `POST_ROLL_S`.

---

## 5. Đồng bộ thời gian

- Cùng chạy trên một Orange Pi → dùng **đồng hồ local** (thời điểm nhận gói) làm trục chung ghép hai luồng.
- Vẫn lưu `TS` gốc (UTC) của gói rung để truy vết. **Lệch múi giờ**: `TS` là UTC, local UTC+7 — so trực tiếp sẽ lệch 7 giờ.
- Trần độ phân giải: chuyến 3–10 s mà rung ~1 mẫu/1.1 s ⇒ chỉ **~3–9 mẫu rung/phiên** (đúng `es-vs-01-assessment.md`). Giới hạn vật lý của cảm biến, pre/post-roll chỉ thêm ~1–2 mẫu mỗi đầu.

---

## 6. Định dạng lưu — Phương án A (đã chọn)

Mỗi phiên một file JSON + một `index.csv` tổng hợp. **Chỉ ghi phiên chạy** (kèm pre/post-roll); không ghi lúc đứng yên.

```
data/sessions/index.csv
session_id,car,start_ms,end_ms,start_local,end_local,duration_s,direction,speed_max_mm_s,current_max_abs,floor_from,floor_to,height_from_cm,height_to_cm,run_number,traffic_flags,n_vib,incomplete
2026-11-09T14-25-03,1,1794209103512,1794209109740,2026-11-09T14:25:03.512,2026-11-09T14:25:09.740,6.23,up,1021,137,0,4,314,1818,507793,0,6,False
```
```jsonc
// data/sessions/2026-11-09T14-25-03_up.json
{
  "session_id": "2026-11-09T14-25-03",
  "car": 1,
  "direction": "up",
  "start_ms": 1794209103512,
  "end_ms": 1794209109740,
  "start_local": "2026-11-09T14:25:03.512",
  "end_local":   "2026-11-09T14:25:09.740",
  "duration_s": 6.23,
  "speed_max_mm_s": 1021,
  "current_max_abs": 137,
  "voltage_max": 200,
  "floor_from": 0, "floor_from_label": "B",
  "floor_to": 4, "floor_to_label": "4",
  "height_from_cm": 314, "height_to_cm": 1818,
  "run_number_start": 507792, "run_number": 507793, "run_counter_delta": 1,
  "pre_roll_s": 2.0, "post_roll_s": 2.0,
  "flags": {"maintenance": false, "fault": false, "parking": false, "fire": false, "independent": false, "overload": false},
  "traffic_flags": 0,
  "incomplete": false,
  "vibration": [
    {"t":"2026-11-09T14:25:01.600","t_ms":1794209101600,"ts_utc":"2026-11-09T07:25:01.580Z","phase":"pre","temp":40.8,"vx":0.0,"vy":0.0,"vz":0.0,"px":0.0,"py":0.0,"pz":0.0,"ax":0.0,"ay":0.0,"az":0.0},
    {"t":"2026-11-09T14:25:03.600","t_ms":1794209103600,"ts_utc":"2026-11-09T07:25:03.580Z","phase":"run","temp":40.8,"vx":0.3,"vy":0.1,"vz":0.5,"px":1.0,"py":0.5,"pz":1.2,"ax":11.0,"ay":9.5,"az":20.0}
  ],
  "controller": [
    {"t":"2026-11-09T14:25:03.512","t_ms":1794209103512,"raw_2120":1285,"running":true,"dir":"up","speed_mm_s":120,"floor":0,"floor_label":"B","height_cm":314,"current_raw":80,"voltage_raw":120,"leveling":false,"door_open":false,"door_closed":true,"overload":false,"car_calls_mask":16,"run_number":507792},
    {"t":"2026-11-09T14:25:09.740","t_ms":1794209109740,"raw_2120":1280,"running":false,"dir":null,"speed_mm_s":0,"floor":4,"floor_label":"4","height_cm":1818,"current_raw":0,"voltage_raw":0,"leveling":true,"door_open":false,"door_closed":true,"overload":false,"car_calls_mask":0,"run_number":507793}
  ]
}
```
`phase` phân biệt mẫu rung thuộc vùng pre-roll / run / post-roll. Tên file gồm thời điểm bắt đầu + hướng.

---

## 7. Trường hợp biên

- Khởi động khi car 1 **đang chạy** (`bit2=1` lúc start): đánh dấu `incomplete=true` (thiếu mốc bắt đầu thật + pre-roll).
- Phiên rác: lọc bằng `NGUONG_CHAY` và `MIN_DURATION` (1.5 s).
- Chế độ **bảo trì/lỗi** (`8480-1` bit3/bit5): gắn nhãn vào `flags` của phiên, vẫn ghi.
- Socket rớt giữa phiên: vẫn đóng phiên, `incomplete=true`, đánh dấu khoảng trống.
- Đổi hướng giữa chuyến (hiếm): ghi nhận trong `controller`, không tách phiên.

---

## 8. Tham số & quyết định đã chốt

| Mục | Giá trị |
|---|---|
| sn/level thang | `2026010900100098` / `2026010900100098` (Name "SmartCabin") |
| sn/level rung | `VS01` / `2026010900100098` |
| Cabin theo dõi | **car 1** (VS01 gắn ở đó); dùng key `8480-1`, `8473-1`, `8465-1`, `8448-1`, `8449-1` |
| Lấy thêm tầng + đếm chuyến | **Có** |
| Pre-roll / post-roll | **Bật**, mặc định `PRE_ROLL_S=2.0`, `POST_ROLL_S=2.0` |
| Định dạng lưu | **A** — JSON mỗi phiên + `index.csv` |
| `NGUONG_CHAY` | `0.0` mm/s (`<=0`: bám `bit2` khớp `CabinTimeline`; có thể chỉnh `--nguong-chay`) |
| `FLOOR_MIN` / `FLOOR_MAX` | `0` (`B`) .. `9` (tầng 9), chỉnh qua `--floor-min` / `--floor-max` |
| `MIN_DURATION` | 1.5 s |
| `T_DEBOUNCE` | 0.8 s |
| Ghi lúc đứng yên | **Không** — chỉ ghi phiên chạy (kèm pre/post-roll) |
| URL / vận chuyển | `http://127.0.0.1:3000` (mặc định tại chỗ); hoặc `https://orangepi.local` từ máy khác |

---

## 9. Các bước hiện thực (sau khi review plan)

1. Tách phần nhận/giải mã Socket.IO trong `es_vs_01_ws.py` thành module tái dùng; hỗ trợ subscribe nhiều sn và giữ state theo sn.
2. Bộ giải mã rung (sẵn có) + bộ giải mã trạng thái thang từ `8480-1`/`8473-1`/`8465-1`/`8448-1`/`8449-1` → `{running, dir, speed, floor, run_number, flags}`.
3. Máy trạng thái phát hiện phiên (§3) + debounce + lọc `NGUONG_CHAY`/`MIN_DURATION`.
4. Vòng đệm pre-roll + ghi tiếp post-roll (§4.1).
5. Session Manager: mở/đóng phiên, gom mẫu rung + trạng thái, ghi JSON + cập nhật `index.csv` (§6).
6. Xử lý biên (§7) + log + tự kết nối lại.
7. Kiểm thử: mock `CONN_DATA` cho cả hai sn (bật/tắt bit2 của `8480-1`, đổi `8473-1`) kiểm tra cắt phiên, lọc rác, pre/post-roll đúng; rồi chạy thực tế vài chuyến car 1, đối chiếu số phiên với bộ đếm `8448/8449-1`.
```

---

## 10. Hiện thực & chạy bằng uv

Đã hiện thực (2026-11-10) và đồng bộ với `face_recog_app` (2026-11-17). Các file:

| File | Vai trò |
|---|---|
| `socketio_client.py` | Tầng truyền dùng chung: WebSocket (RFC 6455) + Engine.IO v4 + Socket.IO v5, lớp `SocketIOClient` subscribe nhiều thiết bị, gộp delta theo sn, lưu `last_packet`, tự kết nối lại. Chỉ stdlib. |
| `es_vs_01_ws.py` | Nhận rung VS01 qua Socket.IO (dùng lại `SocketIOClient`). |
| `elevator_session_logger.py` | Chương trình chính: cắt rung theo phiên chạy thang theo plan này. |
| `test_elevator_session_logger.py` | Unit test & replay fixture (`conn_data_20261103.jsonl`). |
| `es_vs_01.py` | (sẵn có) đọc cảm biến trực tiếp qua Modbus RTU. |

Project quản lý bằng **uv** (`pyproject.toml`), **không có dependency ngoài** (toàn bộ dùng thư viện chuẩn). Thiết lập một lần:

```bash
uv sync          # tạo .venv + uv.lock, dùng Python hệ thống, gần như tức thì (không có dep)
```

Chạy (entry points khai báo trong `[project.scripts]`):

```bash
uv run elevator-logger                 # cắt rung theo phiên chạy thang (car 1)
uv run elevator-logger --outdir data/sessions --pre-roll 2 --post-roll 2
uv run es-vs-01-ws                      # nhận rung qua Socket.IO iot_core
uv run es-vs-01                         # đọc cảm biến trực tiếp qua Modbus RTU

# từ máy khác trong LAN (orangepi.local có mDNS):
uv run elevator-logger --url https://orangepi.local --insecure

# hoặc chạy thẳng file:
uv run python elevator_session_logger.py
```

Tham số chính của `elevator-logger`: `--nguong-chay` (mm/s, mặc định `0.0`), `--min-duration` (s), `--pre-roll`/`--post-roll` (s), `--car`, `--floor-min`/`--floor-max`, `--outdir`, `--url`/`--insecure`.

### Điểm đã xác nhận từ dữ liệu thật (`conn_data_20261103.jsonl`)
1. **Scale tốc độ `8473`**: đơn vị `mm/s` không chia (chạy bình thường ~1000–1506 mm/s; lúc mới khởi hành bit2=1 có thể mới ở `0–20 mm/s`, nên mặc định `NGUONG_CHAY=0.0` để bám `bit2` giống `CabinTimeline`).
2. **Tầng `8465`**: là chỉ số **1-based** (`1 = B`), đã quy đổi `floor = raw - 1` (`0..9`) khớp `face_recog_app`.
3. **`run_number` (`8448/8449`)**: thường tăng trễ 1 chu kỳ sau `bit2=1`, nên lưu `run_number_start` lúc mở phiên và cập nhật `run_number` tới khi đóng phiên, kèm `run_counter_delta`.
