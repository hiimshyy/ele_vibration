---
name: session-data-analysis
description: >-
  Phân tích, thống kê và chẩn đoán dữ liệu phiên chạy thang máy và rung/nhiệt độ
  ES-VS-01 trong data/sessions/ và SQLite Feature Store data/pdm.db. Sử dụng
  skill này khi người dùng yêu cầu xem thống kê chuyến chạy, kiểm tra bất thường
  rung/nhiệt/dòng điện, đối chiếu run_number hoặc đánh giá PdM máy kéo MGX75.
---

# Phân tích Dữ liệu Phiên & Chẩn đoán PdM (`session-data-analysis`)

## 1. Nguồn dữ liệu & Tài liệu tham chiếu
- Dữ liệu thô (chỉ đọc): `data/sessions/car1/` và `data/sessions/car2/`.
- SQLite Feature Store: `data/pdm.db` (nạp tăng dần qua `elevator-pdm ingest`, cấu hình mốc cảm biến tại [`config/sensors.json`](../../../config/sensors.json)).
- Tài liệu tham chiếu:
  - [`docs/pdm-roadmap.md`](../../../docs/pdm-roadmap.md) — Kiến trúc & kế hoạch phát triển PdM.
  - [`docs/elevator-session-vibration-plan.md`](../../../docs/elevator-session-vibration-plan.md) — Độ bất định thời gian & nhật ký vị trí gắn VS01 (§8.1).
  - [`docs/es-vs-01-assessment.md`](../../../docs/es-vs-01-assessment.md) — Giới hạn băng thông 10–5000 Hz, chu kỳ 1118 ms, deadband ES-VS-01.
  - [`docs/MGX75_MANUAL.md`](../../../docs/MGX75_MANUAL.md) — Thông số Montanari MGX75 (180 rpm, 24 cực, `In = 14.5 A`, `Imax = 28 A`, puly 320 mm, cáp 2:1).

## 2. Lệnh nhanh qua CLI `elevator-pdm`
```bash
# Chạy trọn gói ingest tăng dần + phân tích bất thường & sức khỏe ngày
/home/orangepi/vibration/.venv/bin/elevator-pdm run

# Tổng quan toàn hệ thống & health score mới nhất (hỗ trợ --json)
/home/orangepi/vibration/.venv/bin/elevator-pdm status

# Xem điểm sức khỏe & xu hướng trôi từng ngày
/home/orangepi/vibration/.venv/bin/elevator-pdm health --days 14

# Xem danh sách cảnh báo bất thường & gắn phản hồi kỹ thuật viên
/home/orangepi/vibration/.venv/bin/elevator-pdm anomalies --min-severity WARNING --limit 25
/home/orangepi/vibration/.venv/bin/elevator-pdm feedback <id> --label true_positive --note "..."

# Khảo sát A/B Statistical MAD vs Isolation Forest ML
/home/orangepi/vibration/.venv/bin/elevator-pdm benchmark-ml

# Thống kê top tuyến tầng sạch & xem chi tiết 1 phiên
/home/orangepi/vibration/.venv/bin/elevator-pdm routes --car 1 --limit 10
/home/orangepi/vibration/.venv/bin/elevator-pdm trip car1/<tên_file>.json
```

## 3. Quy tắc diễn giải dữ liệu quan trọng
1. **Lọc theo pha mẫu rung (`phase == "run"`)**: Chỉ tính đặc trưng rung chạy trên mẫu `run`; không trộn `pre`/`post`/`*_window`.
2. **Tách baseline theo `sensor_epoch_id`**: Không trộn dữ liệu rung/nhiệt của vị trí gắn cũ (hộp đầu nối) với vị trí mới trên thân chịu lực.
3. **Loại phiên bất thường khỏi tập chuẩn (`is_baseline_eligible == 1`)**: Luôn loại `MAINTENANCE`, `FAULT`, `FIRE`, `OVERLOAD`, `REGISTER_GAP` và `incomplete`.
4. **Độ bất định mốc phiên**: Luôn đọc `duration_s` và `*_max` kèm `start_uncertainty_s`, `stop_uncertainty_s`, `n_ctrl_run`.
