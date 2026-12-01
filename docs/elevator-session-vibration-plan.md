# Plan: Thu thập dữ liệu cảm biến rung theo từng phiên hoạt động của thang máy

> Trạng thái: **đã hiện thực trong `src/elevator_pdm/collector/`, vận hành nền 24/7 trên Orange Pi, đồng bộ quy ước thanh ghi với `face_recog_app` (`src/elevator_registers.h`, `db/traffic.db`); cập nhật 2026-12-01 (Fuji `FJ01-B`, dời `VS01` v2, tách chuyến fast-reversal & ghi atomic).**
> Liên quan: `src/elevator_pdm/collector/es_vs_01_ws.py` (nhận rung qua Socket.IO), `Address_Elevator.md` (bảng địa chỉ biến tần), `es-vs-01-assessment.md` (giới hạn của cảm biến rung), `pdm-roadmap.md` (kiến trúc & tiến độ PdM).

---

## 1. Mục tiêu

Ghi lại dữ liệu controller **cắt theo từng phiên chạy của cả hai cabin** (car 1 và car 2), kèm dữ liệu cảm biến rung ES-VS-01 (VS01) cho car 1: mỗi lần cabin bắt đầu chạy đến khi dừng là một "phiên" (session/trip), kèm hướng chạy (lên/xuống) và tốc độ trong suốt phiên. Car 2 không có cảm biến rung, nhưng dòng điện, tốc độ và thời gian chuyến của nó vẫn dùng được cho PdM máy kéo car 2.

**Bối cảnh thiết bị (xác nhận nhãn máy thật 2026-11-27):**
- Cả 2 cabin đều dùng máy kéo gearless **FUJI ML ELEVATOR SDN.BHD — `FJ01-B`** (`15.9 kW`, `380 V`, `In = 37 A`, **30 cực**, puly **Ø400 mm**, treo cáp **2:1**, `191 rpm` @ `2.0 m/s`, khối lượng **390 kg** — *đính chính thông tin cũ 2026-11-18 từng tạm đối chiếu với Montanari MGX75*). Ở tốc độ chạy thực tế `~1.506 m/s`, trục quay **`1X ≈ 2.40 Hz`** (~144 rpm), tần số điện từ stator **36 / 72 Hz**. ES-VS-01 chắc chắn dùng tốt cho **nhiệt độ**, còn kênh rung phù hợp làm kênh phụ (rung tổng ISO/trend), không thay thế được accelerometer thô cho phát hiện sớm lỗi ổ bi (`es-vs-01-assessment.md` §1).
- `VS01` đã được dời từ **hộp đầu nối điện / vỏ bảo vệ** (`car1_vs01_junction_box_v1`) sang **cổ trụ gang đúc gối ổ bi trung tâm phía encoder/NDE** bằng đế nam châm từ `2026-11-27T15:00:00` (`car1_vs01_nde_bearing_hub_v2`). Hai giai đoạn được tách baseline độc lập theo `sensor_epoch_id` (xem bảng §8.1).

Mỗi phiên lưu:
- Siêu dữ liệu: id phiên, thời điểm bắt đầu/kết thúc, thời lượng, hướng, tốc độ đỉnh, tầng đi–đến, số thứ tự chuyến.
- Chuỗi mẫu rung: nhiệt độ, vận tốc X/Y/Z, độ dời X/Y/Z, gia tốc X/Y/Z.
- Chuỗi trạng thái thang: cờ `8480`, tốc độ `8473`, tầng, chiều cao, dòng điện, điện áp, cửa.

Giá trị: `es-vs-01-assessment.md` kết luận cảm biến rung **không tự** phân đoạn chuyến (chu kỳ nội bộ 1118 ms). Controller cho biết lúc nào cabin chạy hay đứng, nên hợp hai nguồn cho ta trip segmentation. Độ chính xác của mốc bắt đầu/kết thúc bị giới hạn bởi nhịp gửi của iot_core (khoảng 1 s khi chạy, tối đa ~5 s). Mỗi phiên ghi kèm độ bất định này (§5.1).

---

## 2. Hai nguồn dữ liệu — CẢ HAI qua Socket.IO iot_core

Một kết nối Socket.IO, subscribe hai thiết bị, cùng nghe sự kiện `CONN_DATA`. Mỗi thiết bị đẩy gói full đầu tiên rồi các gói delta khi có thay đổi ⇒ giữ state gộp **riêng cho từng sn** (như `es_vs_01_ws.py` đang làm cho rung).

### 2.1 Luồng rung — VS01 (gắn ở máy kéo car 1, xem §8.1)
- `CONN_SUBSCRIBE {sn:"VS01", level:"2026010900100098"}` → `CONN_DATA`.
- Key `<reg>-3` (ADDR 3): `0-3` nhiệt độ, `1-3..3-3` vận tốc, `4-3..6-3` độ dời, `10-3..12-3` gia tốc. Thô ÷10 (trừ `9-3` firmware).
- Cảm biến có ~1 giá trị mới mỗi **1118 ms**, nhưng iot_core chỉ đẩy delta khi giá trị đổi: đo live 2026-11-17 được gói VS01 trung vị **2.1 s/lần**. Gói kèm `TS` — **giờ UTC** (lệch +7 so với local Pi). Xem §5.

### 2.2 Luồng trạng thái thang — "SmartCabin" sn `2026010900100098` (ĐÃ xác nhận bằng gói thật 2026-11-10)
- `CONN_SUBSCRIBE {sn:"2026010900100098", level:"2026010900100098"}` → `CONN_DATA`, Name="SmartCabin".
- Thiết bị gộp **2 cabin**: key `<reg>-1` (car 1) và `<reg>-2` (car 2). Logger theo dõi **cả hai** trên một kết nối, mỗi cabin một máy trạng thái riêng; mẫu VS01 chỉ gắn vào phiên của car 1.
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
| `0x2121`/`0x2122` Dòng/Áp (8481/8482) | `8481-<car>`,`8482-<car>` | `8481` signed 16-bit bù hai, **nhiều khả năng đơn vị 0.1 A** (đỉnh thực đo `400–502` hợp lý với `In = 37 A` của Fuji `FJ01-B`, nhưng vẫn cần RnD xác minh scale & lý do Car 1 cao hơn Car 2 ~1.7×); `8482` uint16, chưa rõ scale | dòng điện & điện áp motor. File lưu giá trị thô (`current_raw`, `voltage_raw`) |
| `0x3000`/`0x3002` Lỗi biến tần (12288/12290) | `12288-<car>`,`12290-<car>` | giả định 8 bit thấp=tổng lỗi, 8 bit cao=lỗi hiện tại (**chưa kiểm chứng**) | đếm & mã lỗi biến tần. **iot_core hiện không publish** (xem ghi chú dưới) |

Mask bit `0x2120`: `RUNNING = v&0x0004`, `UP = v&0x0001`, `DOWN = v&0x0002`, `MAINTENANCE = v&0x0008`, `FAULT = v&0x0020`, `PARKING = v&0x0040`, `FIRE = v&0x0080`, `INDEPENDENT = v&0x0800`.
Cờ `traffic_flags` tổng hợp bitmask khớp `TrafficFlag` trong `face_recog_app/src/elevator_registers.h`: `REGISTER_GAP (1<<5)`, `SHUTDOWN (1<<8)`, `MAINTENANCE (1<<9)`, `FAULT (1<<10)`, `FIRE (1<<11)`, `INDEPENDENT (1<<12)`, `PARKING (1<<13)`, `OVERLOAD (1<<14)`.

> Kiểm chứng lúc đứng yên (2026-11-10): `8480-1`=1280 (bit2=0), `8473-1`=0, `8465-1`=3 (raw; theo quy ước 0-based là tầng `2`), `8464-1`=817 (8.17 m), `8448/8449-1` ≈ 507.793 chuyến. Tên sự kiện vẫn `CONN_DATA`; `Mode` chỉ là nhãn thông tin.

> **Khối lỗi `0x3000+` không có trên socket** (kiểm gói full lúc subscribe, 2026-11-17): gói SmartCabin có 73 thanh ghi mỗi cabin, cao nhất là `8500`. Không có key nào từ `12288` trở lên, và 10 phút ghi live cũng không thấy. Logger vẫn giải mã và lưu khối `fault` trong JSON (giá trị `null`), nên sẽ tự có dữ liệu nếu iot_core bổ sung các thanh ghi này. Khi đó cần kiểm lại thứ tự byte của `12288`, vì `Address_Elevator.md` chỉ ghi "8 bit đầu tiên".

---

## 3. Máy trạng thái phát hiện phiên (event-driven, không poll)

Mỗi khi thanh ghi của `<car>` đổi, gói delta tự đến; cập nhật state rồi chạy:

```
(mọi trạng thái) mỗi mẫu controller "đứng yên" -> nhớ last_stopped (t_ms + tầng + chiều cao)

IDLE:
    khi RUNNING(8480-<car> bit2)==1 (và speed > NGUONG_CHAY nếu NGUONG_CHAY > 0):
        mở phiên; ghi start_ms/start_local, hướng (bit0/bit1), run_number_start (8448/8449)
        floor_from / height_from_cm lấy từ last_stopped (mẫu chạy đầu tiên có thể đã qua 1-2 tầng)
        start_uncertainty_s = start_ms - last_stopped.t_ms
        nạp mẫu rung từ ring: "pre" (trước last_stopped) / "start_window" (sau last_stopped)
        -> RUNNING

RUNNING:
    gắn mọi mẫu rung ("run") + mẫu trạng thái thuộc đúng <car> vào phiên hiện tại
    cập nhật speed_max_mm_s, current_max_abs, voltage_max, floor_to, height_to_cm, run_number, traffic_flags, fault
    khi RUNNING(bit2)==0 (và speed <= SPEED_ZERO nếu NGUONG_CHAY > 0):
        stop_uncertainty_s = mốc phát hiện dừng - mẫu "đang chạy" cuối
        đổi nhãn mẫu rung "run" sau mẫu "đang chạy" cuối thành "stop_window"
        -> CLOSING (hẹn giờ max(POST_ROLL_S, T_DEBOUNCE))

CLOSING:
    tiếp tục nhận mẫu rung "post"
    nếu RUNNING(bit2)==1 trở lại:
        - nếu đảo chiều so với phiên đang đóng HOẶC run_number đã tăng (fast-reversal / chuyến mới liên tiếp < POST_ROLL_S)
          -> chốt phiên cũ ngay, rồi mở phiên mới như ở IDLE (bổ sung 2026-11-30)
        - ngược lại (cùng chiều, chưa tăng run_number) -> gộp vào chuyến (nhãn stop_window/post -> run), quay lại RUNNING
    hết post-roll -> SETTLING

SETTLING (tới mốc dừng + FLOOR_SETTLE_S):
    không nhận mẫu rung; chỉ cập nhật floor_to / height_to_cm / run_number / fault
    (8465 có lúc đổi sau khi đã dừng)
    nếu RUNNING(bit2)==1 -> chốt phiên này ngay, rồi mở phiên mới như ở IDLE
    hết hạn -> chốt phiên

chốt phiên:
    nếu duration < MIN_DURATION -> loại (phiên rác); ngược lại chốt run_counter_delta, ghi JSON + index.csv
    -> IDLE
```

`end_ms`/`duration_s` luôn tính tới **mốc phát hiện dừng**, không tính phần post-roll hay SETTLING.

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
- `LoggerApp` giữ một `SessionManager` (máy trạng thái §3) cho mỗi cabin, cùng nhận state SmartCabin. Mẫu rung chỉ chuyển tới manager của `--vib-car` (mặc định car 1) và được gắn vào phiên đang mở (nếu có).
- Mỗi cabin ghi vào thư mục riêng `<outdir>/car<N>/` (JSON + `index.csv` riêng), nên hai cabin không bao giờ ghi chung một file.
- Bộ đếm chuyến: `run_number` chỉ ghép khi có cả `8448` và `8449`. Khi `8448` tràn 65535 → 0 mà hai word tới ở hai gói khác nhau, giá trị ghép tạm thời lệch ±65536; logger chọn trong `{c, c±65536}` giá trị gần lần đọc trước nhất (`reconcile_run_number`). Car 1 (≈512.960, word thấp ≈53.500) sẽ tràn sau khoảng 12.000 chuyến nữa.
- Dừng chương trình (Ctrl+C, SIGTERM của systemd): đóng socket, ghi nốt phiên đang mở (đang chạy → `incomplete` + `REGISTER_GAP`; đã dừng, đang chờ tầng → trọn vẹn).
- Tự kết nối lại khi rớt. Socket rớt khi đang RUNNING → phiên `incomplete`. Rớt lúc CLOSING/SETTLING thì đã thấy dừng, nên phiên vẫn trọn vẹn.

### 4.1 Pre-roll / post-roll và nhãn pha của mẫu rung
Vòng đệm giữ mẫu rung của `PRE_ROLL_S + START_WINDOW_MAX_S` giây gần nhất. Mỗi mẫu rung trong phiên có `phase`:

| `phase` | Khoảng thời gian | Ý nghĩa |
|---|---|---|
| `pre` | tới `PRE_ROLL_S` trước mẫu đứng yên cuối, cho tới mẫu đó | chắc chắn đứng yên |
| `start_window` | (mẫu đứng yên cuối, mốc phát hiện chạy], tối đa `START_WINDOW_MAX_S` | không chắc: có thể đã bắt đầu chạy |
| `run` | [mốc phát hiện chạy, mẫu "đang chạy" cuối] | chắc chắn đang chạy |
| `stop_window` | (mẫu "đang chạy" cuối, mốc phát hiện dừng) | không chắc: có thể đã dừng |
| `post` | `POST_ROLL_S` sau mốc phát hiện dừng | chắc chắn đứng yên |

Đặc trưng tính "trong lúc chạy" chỉ nên dùng mẫu `run`. Transient nhả phanh/hãm phanh nằm trong `start_window`/`stop_window`. Mặc định `PRE_ROLL_S = POST_ROLL_S = 2 s`, `START_WINDOW_MAX_S = 5 s`.

---

## 5. Đồng bộ thời gian

- Cùng chạy trên một Orange Pi → dùng **đồng hồ local** (thời điểm nhận gói) làm trục chung ghép hai luồng.
- Vẫn lưu `TS` gốc (UTC) của gói rung để truy vết. **Lệch múi giờ**: `TS` là UTC, local UTC+7 — so trực tiếp sẽ lệch 7 giờ.
- Trần độ phân giải: chuyến thực tế dài **11–28 s** (live 2026-11-17). Gói VS01 đến ~2.1 s/lần nên mỗi chuyến có khoảng **6–14 mẫu rung**. Mỗi mẫu là giá trị trung bình nội bộ ~1.1 s của cảm biến (`es-vs-01-assessment.md`).

### 5.1 Nhịp dữ liệu controller và độ bất định của mốc phiên

iot_core đã gửi ở mức tối đa, nên đây là giới hạn của nguồn dữ liệu, không chỉnh được ở logger.

| Đo | Fixture 2026-11-03 | Live 2026-11-17 (10 phút, 19 chuyến) |
|---|---|---|
| Khoảng giữa hai gói SmartCabin (trung vị) | 3.1 s | **0.9 s** |
| Khoảng giữa hai mẫu của một cabin khi đang chạy | trung vị 4.9–6.2 s, tối đa 11.6 s | **trung vị 1.0 s, tối đa 4.7 s** |
| Khi đứng yên | chỉ gửi khi có thay đổi, có lúc im lặng hàng phút | như trên |

Fixture 2026-11-03 thưa hơn live khoảng 5 lần. Các tham số mặc định chọn theo số đo live.

Hệ quả và cách logger xử lý:
- **Mốc phiên là mốc phát hiện.** Mốc chạy thật nằm trong `(start_ms − start_uncertainty_s, start_ms]`, mốc dừng thật nằm trong `(end_ms − stop_uncertainty_s, end_ms]`. Live: `stop_uncertainty_s` 0.7–3.3 s. `start_uncertainty_s` thường 0.8–5.8 s, nhưng có thể rất lớn (44 s, 248 s) nếu cabin đứng yên lâu không gửi gói. Khi đó đây chỉ là cận trên.
- **Thời lượng chuyến thật** nằm trong `[duration_s − stop_uncertainty_s, duration_s + start_uncertainty_s]`.
- **`speed_max_mm_s`, `current_max_abs`, `voltage_max` là giá trị lớn nhất trên các mẫu đã lấy** (`n_ctrl_run` mẫu đang chạy, live 5–17 mẫu/chuyến), không phải đỉnh thật. Đỉnh thật ≥ giá trị ghi được.
- **Tầng:** mẫu "đang chạy" đầu tiên có thể đến khi cabin đã qua 1–2 tầng, nên `floor_from` lấy từ mẫu đứng yên gần nhất. `8465` có lúc chỉ cập nhật sau khi đã dừng (fixture: 4.6 s), nên phiên chờ thêm `FLOOR_SETTLE_S` trước khi chốt `floor_to`. Kiểm bằng replay: `floor_to` của chuyến trước luôn bằng `floor_from` của chuyến sau (fixture: 21/21 cặp chuyến liên tiếp, live: 16/16). Bản trước đó cho 3 chuyến sai tầng trên fixture.

---

## 6. Định dạng lưu — Phương án A (đã chọn)

Mỗi phiên một file JSON + một `index.csv` tổng hợp. **Chỉ ghi phiên chạy** (kèm pre/post-roll); không ghi lúc đứng yên.

```
data/sessions/car1/index.csv
session_id,car,start_ms,end_ms,start_local,end_local,duration_s,direction,speed_max_mm_s,current_max_abs,floor_from,floor_to,height_from_cm,height_to_cm,run_number,traffic_flags,n_vib,incomplete
2026-11-09T14-25-03,1,1794209103512,1794209109740,2026-11-09T14:25:03.512,2026-11-09T14:25:09.740,6.23,up,1021,137,0,4,314,1818,507793,0,6,False
```
```jsonc
// data/sessions/car1/2026-11-09T14-25-03_up.json   (car 2: cùng cấu trúc, "vibration": [])
{
  "session_id": "2026-11-09T14-25-03",
  "car": 1,
  "direction": "up",
  "start_ms": 1794209103512,
  "end_ms": 1794209109740,
  "start_local": "2026-11-09T14:25:03.512",
  "end_local":   "2026-11-09T14:25:09.740",
  "duration_s": 6.23,
  "start_uncertainty_s": 0.9,      // mốc chạy thật trong (start_ms - 0.9 s, start_ms]
  "stop_uncertainty_s": 1.2,       // mốc dừng thật trong (end_ms - 1.2 s, end_ms]
  "n_ctrl_run": 6,                 // số mẫu controller "đang chạy" — các *_max tính trên chừng này mẫu
  "speed_max_mm_s": 1021,          // max trên mẫu đã lấy, không phải đỉnh thật
  "current_max_abs": 137,
  "voltage_max": 200,
  "floor_from": 0, "floor_from_label": "B",   // từ mẫu đứng yên gần nhất trước chuyến
  "floor_to": 4, "floor_to_label": "4",       // sau khi chờ FLOOR_SETTLE_S
  "height_from_cm": 314, "height_to_cm": 1818,
  "run_number_start": 507792, "run_number": 507793, "run_counter_delta": 1,
  "pre_roll_s": 2.0, "post_roll_s": 2.0, "floor_settle_s": 5.0,
  "flags": {"maintenance": false, "fault": false, "parking": false, "fire": false, "independent": false, "overload": false},
  "traffic_flags": 0,
  "fault": {"total_start": null, "total_end": null, "current_end": null, "latest_code_end": null},  // 0x3000+ chưa có trên socket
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
`phase` của mẫu rung là một trong `pre` / `start_window` / `run` / `stop_window` / `post` (§4.1). Tên file gồm thời điểm bắt đầu + hướng. `index.csv` giữ nguyên các cột như trên; các trường mới chỉ có trong JSON.

---

## 7. Trường hợp biên

- Khởi động khi car 1 **đang chạy** (`bit2=1` lúc start): đánh dấu `incomplete=true` (thiếu mốc bắt đầu thật + pre-roll). `start_uncertainty_s = null`, mẫu rung trong pre-roll đều gắn `start_window`.
- Phiên rác: lọc bằng `MIN_DURATION` (1.5 s). Chỉ khi đặt `--nguong-chay > 0` mới lọc thêm theo tốc độ.
- Chuyến mới bắt đầu khi phiên trước còn SETTLING: phiên trước chốt ngay với `floor_to` đã có.
- Chế độ **bảo trì/lỗi** (`8480-1` bit3/bit5): gắn nhãn vào `flags` của phiên, vẫn ghi.
- Socket rớt khi đang RUNNING: vẫn đóng phiên, `incomplete=true`, cờ `REGISTER_GAP`. Rớt lúc CLOSING/SETTLING: phiên vẫn trọn vẹn (đã thấy dừng), chỉ bỏ phần chờ tầng còn lại.
- Đổi hướng giữa chuyến (hiếm): ghi nhận trong `controller`, không tách phiên.

---

## 8. Tham số & quyết định đã chốt

| Mục | Giá trị |
|---|---|
| sn/level thang | `2026010900100098` / `2026010900100098` (Name "SmartCabin") |
| sn/level rung | `VS01` / `2026010900100098` |
| Cabin theo dõi | **car 1 và car 2** (`--car 1 2`, mặc định); VS01 gắn vào car 1 (`--vib-car 1`; `0` = bỏ rung) |
| Thư mục lưu | `data/sessions/car1/`, `data/sessions/car2/` |
| Lấy thêm tầng + đếm chuyến | **Có** |
| Pre-roll / post-roll | **Bật**, mặc định `PRE_ROLL_S=2.0`, `POST_ROLL_S=2.0` |
| `START_WINDOW_MAX_S` | 5.0 s (`--start-window-max`), theo khoảng tối đa giữa hai mẫu controller khi chạy đo live (4.7 s) |
| `FLOOR_SETTLE_S` | 5.0 s (`--floor-settle`), cùng cơ sở như trên; chuyến mới bắt đầu thì chốt sớm |
| Định dạng lưu | **A** — JSON mỗi phiên + `index.csv` |
| `NGUONG_CHAY` | `0.0` mm/s (`<=0`: bám `bit2` khớp `CabinTimeline`; có thể chỉnh `--nguong-chay`) |
| `FLOOR_MIN` / `FLOOR_MAX` | `0` (`B`) .. `9` (tầng 9), chỉnh qua `--floor-min` / `--floor-max` |
| `MIN_DURATION` | 1.5 s |
| `T_DEBOUNCE` | 0.8 s |
| Ghi lúc đứng yên | **Không** — chỉ ghi phiên chạy (kèm pre/post-roll) |
| URL / vận chuyển | `http://127.0.0.1:3000` (mặc định tại chỗ); hoặc `https://orangepi.local` từ máy khác |

### 8.1 Nhật ký vị trí gắn VS01

Mỗi lần chuyển cảm biến, thêm một dòng. Phân tích baseline phải tách dữ liệu theo các khoảng thời gian này; dữ liệu của hai vị trí khác nhau không so sánh được.

| Từ (giờ local) | Vị trí | Cách gắn | Trục X / Y / Z hướng về | Ghi chú |
|---|---|---|---|---|
| (trước 2026-11-18) | Hộp đầu nối điện / vỏ bảo vệ máy kéo car 1 | (chưa ghi) | (chưa ghi) | Đo vỏ/hộp, không dùng làm baseline. Nhiệt độ đọc ~39.3 °C |
| 2026-11-27T15:00:00 | Cổ trụ gang đúc gối ổ bi trung tâm (phía encoder / NDE) máy kéo Fuji FJ01-B car 1 | Đế nam châm | `Y` = dọc trục quay (Axial); thân cảm biến hướng kính gần ngang (góc 3 giờ, chếch nhẹ ~10°); trục còn lại hướng kính đứng | Mốc `car1_vs01_nde_bearing_hub_v2`; tách sạch 2 chuyến thao tác tay lúc `14:58-14:59`. Nhiệt thực trên thân đúc ~41.6–41.8 °C |

Hướng trục ghi theo máy: hướng kính đứng (theo lực cáp), hướng kính ngang, hay dọc trục.

---

## 9. Các bước hiện thực (sau khi review plan)

1. Tách phần nhận/giải mã Socket.IO trong `es_vs_01_ws.py` thành module tái dùng; hỗ trợ subscribe nhiều sn và giữ state theo sn.
2. Bộ giải mã rung (sẵn có) + bộ giải mã trạng thái thang từ `8480-1`/`8473-1`/`8465-1`/`8448-1`/`8449-1` → `{running, dir, speed, floor, run_number, flags}`.
3. Máy trạng thái phát hiện phiên (§3) + debounce + lọc `NGUONG_CHAY`/`MIN_DURATION`.
4. Vòng đệm pre-roll + ghi tiếp post-roll (§4.1).
5. Session Manager: mở/đóng phiên, gom mẫu rung + trạng thái, ghi JSON + cập nhật `index.csv` (§6).
6. Xử lý biên (§7) + log + tự kết nối lại.
7. Kiểm thử: mock `CONN_DATA` cho cả hai sn (bật/tắt bit2 của `8480-1`, đổi `8473-1`) kiểm tra cắt phiên, lọc rác, pre/post-roll đúng; rồi chạy thực tế vài chuyến car 1, đối chiếu số phiên với bộ đếm `8448/8449-1`.

---

## 10. Hiện thực & chạy bằng uv

Đã hiện thực (2026-11-10), đồng bộ `face_recog_app` (2026-11-17) và chuẩn hóa sang package `src/elevator_pdm/` (2026-11-25, bổ sung ghi atomic & tách chuyến fast-reversal ngày 2026-11-30). Các file tầng thu thập:

| File | Vai trò |
|---|---|
| `src/elevator_pdm/collector/socketio_client.py` | Tầng truyền dùng chung: WebSocket (RFC 6455) + Engine.IO v4 + Socket.IO v5, lớp `SocketIOClient` subscribe nhiều thiết bị, gộp delta theo sn, lưu `last_packet`, tự kết nối lại. Chỉ stdlib. |
| `src/elevator_pdm/collector/es_vs_01_ws.py` | Nhận rung VS01 qua Socket.IO (dùng lại `SocketIOClient`), entry point `es-vs-01-ws`. |
| `src/elevator_pdm/collector/session_logger.py` | Chương trình chính (`elevator-logger`): cắt rung theo phiên chạy thang theo plan này, tách fast-reversal, ghi JSON atomic (`.tmp_*.json` + `fsync` + `os.replace`) + `index.csv`. |
| `tests/test_elevator_session_logger.py` | Unit test & replay hai bản ghi trong `fixtures/` (cùng toàn bộ 40 tests trong `tests/`). Chạy: `.venv/bin/python -m unittest discover -s tests -v`. |
| `fixtures/conn_data_20261103.jsonl` | Bản ghi SmartCabin 2026-11-03 (~10 phút, 2 cabin, không có VS01), copy từ `face_recog_app/tests/fixtures/`. |
| `fixtures/live_20261117_cabin_vs01.jsonl` | Bản ghi live 2026-11-17 (~10 phút, SmartCabin + VS01), mỗi dòng `{t, wall, sn, data}`. |
| `src/elevator_pdm/hardware/es_vs_01.py` | Đọc/cấu hình cảm biến trực tiếp qua Modbus RTU (`es-vs-01`). |
| `deploy/elevator-logger.service` | Unit systemd để chạy logger nền (xem "Chạy nền bằng systemd"). |

Project quản lý bằng **uv** (`pyproject.toml`), tầng `collector/` và `hardware/` **không có dependency ngoài** (`dependencies = []`, chỉ dùng thư viện chuẩn). Thiết lập một lần:

```bash
uv sync          # tạo .venv + uv.lock, dùng Python hệ thống (cài thêm --extra pdm --extra ml cho tầng phân tích)
```

Chạy (entry points khai báo trong `[project.scripts]`):

```bash
.venv/bin/elevator-logger                 # cắt phiên car 1 + car 2, rung VS01 vào car 1
.venv/bin/elevator-logger --car 1 --outdir data/sessions --pre-roll 2 --post-roll 2
.venv/bin/es-vs-01-ws                     # nhận rung qua Socket.IO iot_core
.venv/bin/es-vs-01                        # đọc cảm biến trực tiếp qua Modbus RTU

# từ máy khác trong LAN (orangepi.local có mDNS):
.venv/bin/elevator-logger --url https://orangepi.local --insecure
```

Tham số chính của `elevator-logger`: `--car` (một hoặc nhiều cabin, mặc định `1 2`), `--vib-car` (mặc định `1`), `--nguong-chay` (mm/s, mặc định `0.0`), `--min-duration` (s), `--pre-roll`/`--post-roll` (s), `--start-window-max` (s), `--floor-settle` (s), `--floor-min`/`--floor-max`, `--outdir`, `--url`/`--insecure`.

### Chạy nền bằng systemd

File unit: `deploy/elevator-logger.service`. Chạy `.venv/bin/elevator-logger --car 1 2 --vib-car 1 --outdir /home/orangepi/vibration/data/sessions` dưới user `orangepi`, tự khởi động cùng máy, tự chạy lại sau 10 s nếu lỗi, log vào journald. Chỉ được ghi vào `data/`.

```bash
mkdir -p /home/orangepi/vibration/data/sessions   # bắt buộc: ReadWritePaths phải tồn tại
sudo cp /home/orangepi/vibration/deploy/elevator-logger.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now elevator-logger.service

systemctl status elevator-logger          # trạng thái
journalctl -u elevator-logger -f          # log từng phiên
sudo systemctl restart elevator-logger    # sau khi sửa code (phiên đang mở được ghi nốt)
```

Dung lượng: một phiên car 1 (có rung) ~6.8 KB, car 2 nhỏ hơn. Ở ~60 chuyến/giờ/cabin, cả hai cabin tốn khoảng 5 GB/năm.

### Điểm đã xác nhận từ dữ liệu thật (`conn_data_20261103.jsonl`, live 2026-11-17)
1. **Scale tốc độ `8473`**: đơn vị `mm/s` không chia (chạy bình thường ~1000–1506 mm/s; lúc mới khởi hành bit2=1 có thể mới ở `0–20 mm/s`, nên mặc định `NGUONG_CHAY=0.0` để bám `bit2` giống `CabinTimeline`).
2. **Tầng `8465`**: là chỉ số **1-based** (`1 = B`), đã quy đổi `floor = raw - 1` (`0..9`) khớp `face_recog_app`.
3. **`run_number` (`8448/8449`)**: thường tăng trễ 1 chu kỳ sau `bit2=1`, nên lưu `run_number_start` lúc mở phiên và cập nhật `run_number` tới khi đóng phiên, kèm `run_counter_delta`. Replay cả hai bản ghi: mọi phiên sau phiên đầu có `run_counter_delta = 1`.
4. **Nhịp controller** đã ở mức tối đa của iot_core: xem §5.1. Mốc phiên, thời lượng và các trường `*_max` phải đọc kèm `start_uncertainty_s`, `stop_uncertainty_s`, `n_ctrl_run`.
5. **Khối lỗi `0x3000+`** không có trên socket (§2.2). Khối `fault` trong JSON hiện luôn `null`.
