# Quy ước Thanh ghi, Đồng bộ `face_recog_app` & Schema Dữ liệu

## 1. Đồng bộ quy ước với `face_recog_app`
Mọi thay đổi trong `src/elevator_pdm/collector/session_logger.py` phải giữ tương thích tuyệt đối với `face_recog_app` (`src/elevator_registers.h`, `src/elevator_state.cpp`, `db/traffic_schema.sql`):
- **Chỉ số tầng (`8465-<car>`)**: Biến tần INVT trả giá trị thô 1-based (`1 = B`). Luôn quy đổi về **0-based** qua `decode_floor_8465`: `floor = raw - 1` trong dải `[floor_min, floor_max]` (mặc định `0..9`, nhãn `0 -> "B"`, `1..9 -> "1".."9"`).
- **Phát hiện chạy/dừng (`8480-<car>`)**: Mặc định `NGUONG_CHAY = 0.0` bám theo `bit 2` của `8480` (`running = bool(status & (1 << 2))`), khớp `CabinTimeline`.
- **Tầng xuất phát & tầng đích**:
  - `floor_from` / `height_from_cm` phải lấy từ mẫu controller **đứng yên gần nhất** (`last_stopped_ctrl`) trước khi mở phiên, vì mẫu `running=True` đầu tiên có thể tới trễ khi cabin đã đi qua 1–2 tầng.
  - `floor_to` / `height_to_cm` phải được cập nhật tiếp trong giai đoạn `SETTLING` (`--floor-settle`, mặc định 5.0s) sau khi dừng vì thanh ghi `8465` có thể cập nhật trễ sau khi `bit 2` về 0.
  - Bất biến chuỗi tầng: Với các phiên hoàn chỉnh liên tiếp (`incomplete == False`), `floor_to` của chuyến trước phải khớp `floor_from` của chuyến kế tiếp.
- **Bộ đếm chuyến 32-bit (`8448-<car>` thấp, `8449-<car>` cao)**:
  - Chỉ ghép `(run_hi << 16) | run_lo` khi **cả hai** thanh ghi đều có mặt.
  - Luôn đi qua `reconcile_run_number(prev, candidate)` để chống nhảy `±65536` khi `8448` tràn `65535 -> 0` giữa hai gói delta khác nhau.
  - Cập nhật `run_number` suốt phiên (đến cả `SETTLING`) vì `8448` thường tăng trễ 1 chu kỳ sau khi `bit 2` bật.
- **Tách chuyến đảo chiều nhanh trong `CLOSING` (*fast-reversal*)**:
  - Khi đang ở pha `CLOSING` mà `bit 2` bật lại `1` trong `< POST_ROLL_S`: nếu chiều chạy đảo ngược so với phiên đang đóng **hoặc** `run_number` đã tăng thì bắt buộc chốt phiên cũ ngay và mở phiên mới; chỉ gộp phiên khi cùng chiều và chưa tăng `run_number`.
- **Bitmask `TrafficFlag`**:
  - Giữ nguyên giá trị bit: `REGISTER_GAP (1<<5)`, `SHUTDOWN (1<<8)`, `MAINTENANCE (1<<9)`, `FAULT (1<<10)`, `FIRE (1<<11)`, `INDEPENDENT (1<<12)`, `PARKING (1<<13)`, `OVERLOAD (1<<14)`.

## 2. Quy ước cảm biến rung ES-VS-01 (`VS01`, slave 3)
- Khoá trên Socket.IO có dạng `<reg>-3`: `0-3` (nhiệt độ °C, signed 16-bit bù hai, `÷10`), `1-3..3-3` (vận tốc X/Y/Z mm/s, `÷10`), `4-3..6-3` (độ dời X/Y/Z µm, `÷10`), `9-3` (firmware version, không chia), `10-3..12-3` (gia tốc X/Y/Z m/s², `÷10`).
- Chu kỳ cập nhật nội bộ của ES-VS-01 là **~1118 ms** (ngừng trả lời RS485 ~250–490 ms mỗi chu kỳ).
- Nhãn pha (`phase`) của mẫu rung trong phiên luôn phải tuân thủ đúng thứ tự thời gian:
  `pre` -> `start_window` -> `run` -> `stop_window` -> `post`.

## 3. Tương thích Schema Lưu trữ (`data/sessions/car<N>/`)
- Không tự ý đổi tên hoặc thứ tự 18 cột của `INDEX_FIELDS` trong `index.csv`:
  `session_id, car, start_ms, end_ms, start_local, end_local, duration_s, direction, speed_max_mm_s, current_max_abs, floor_from, floor_to, height_from_cm, height_to_cm, run_number, traffic_flags, n_vib, incomplete`
- Giữ nguyên các trường bắt buộc trong file JSON từng phiên (`start_uncertainty_s`, `stop_uncertainty_s`, `n_ctrl_run`, `run_number_start`, `run_number`, `run_counter_delta`, `flags`, `traffic_flags`, `fault`, `incomplete`, `vibration`, `controller`).
- Lưu ý deployment: `deploy/elevator-logger.service` bật `ProtectHome=read-only` và `ReadWritePaths=/home/orangepi/vibration/data`, nên mọi đường dẫn ghi mặc định phải nằm trong `/home/orangepi/vibration/data`.
