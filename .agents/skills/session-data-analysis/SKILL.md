---
name: session-data-analysis
description: >-
  Phân tích, thống kê và chẩn đoán dữ liệu phiên chạy thang máy và rung/nhiệt độ
  ES-VS-01 trong data/sessions/ và SQLite Feature Store data/pdm.db. Sử dụng
  skill này khi người dùng yêu cầu xem thống kê chuyến chạy, kiểm tra bất thường
  rung/nhiệt/dòng điện, đối chiếu run_number hoặc đánh giá PdM máy kéo Fuji FJ01-B.
---

# Phân tích Dữ liệu Phiên & Chẩn đoán PdM (`session-data-analysis`)

## 1. Nguồn dữ liệu & Tài liệu tham chiếu
- Dữ liệu thô (chỉ đọc): `data/sessions/car1/` và `data/sessions/car2/`.
- SQLite Feature Store: `data/pdm.db` (nạp tăng dần qua `elevator-pdm ingest`, cấu hình thông số máy kéo **Fuji `FJ01-B`** và mốc cảm biến tại [`config/sensors.json`](../../../config/sensors.json)).
- Tài liệu tham chiếu:
  - [`config/sensors.json`](../../../config/sensors.json) — Thông số chuẩn máy kéo gearless **Fuji `FJ01-B`** (`15.9 kW`, `380 V`, `In = 37 A`, `30 cực`, puly `Ø400 mm`, cáp `2:1`, `191 rpm` @ `2.0 m/s`, thực chạy `~1.506 m/s` → `1X ≈ 2.40 Hz`, điện từ `36/72 Hz`), mốc lắp cảm biến (`v1` hộp đầu nối vs `v2` cổ trụ gối ổ bi NDE từ `2026-11-27T15:00:00`) và ngưỡng cảnh báo.
  - [`docs/pdm-roadmap.md`](../../../docs/pdm-roadmap.md) — Kiến trúc, số liệu thực tế 14 ngày & lộ trình PdM (v1.0).
  - [`docs/elevator-session-vibration-plan.md`](../../../docs/elevator-session-vibration-plan.md) — Độ bất định thời gian, tách chuyến fast-reversal & nhật ký vị trí gắn VS01 (§8.1).
  - [`docs/es-vs-01-assessment.md`](../../../docs/es-vs-01-assessment.md) — Giới hạn băng thông 10–5000 Hz, chu kỳ 1118 ms, deadband & kết quả thực đo sau khi dời lên gối ổ bi.
  - [`docs/MGX75_MANUAL.md`](../../../docs/MGX75_MANUAL.md) — *(Chỉ tham chiếu lịch sử; không dùng thông số định mức của MGX75 cho máy kéo thực tế Fuji `FJ01-B`.)*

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

# Xuất lại bộ 3 ảnh PNG báo cáo Pilot (3200x1800px) vào docs/report_images/
/home/orangepi/vibration/.venv/bin/python /home/orangepi/vibration/scripts/generate_report_images.py
```

## 3. Quy tắc diễn giải dữ liệu quan trọng
1. **Lọc theo pha mẫu rung (`phase == "run"`)**: Chỉ tính đặc trưng rung chạy trên mẫu `run`; không trộn `pre`/`post`/`*_window`.
2. **Tách baseline theo `sensor_epoch_id`**: Không trộn dữ liệu rung/nhiệt của vị trí gắn cũ (`car1_vs01_junction_box_v1`) với vị trí cổ trụ gối ổ bi NDE từ `2026-11-27T15:00:00` (`car1_vs01_nde_bearing_hub_v2`).
3. **Loại phiên bất thường khỏi tập chuẩn (`is_baseline_eligible == 1`)**: Luôn loại `MAINTENANCE`, `FAULT`, `FIRE`, `OVERLOAD`, `REGISTER_GAP` và `incomplete`.
4. **Độ bất định mốc phiên**: Luôn đọc `duration_s` và `*_max` kèm `start_uncertainty_s`, `stop_uncertainty_s`, `n_ctrl_run`.
5. **Hiệu chuẩn dòng giờ cao điểm**: Tầng thống kê áp dụng rush-hour current gating (`current_max_warn_raw=380`, `current_mean_warn_raw=240` trong `config/sensors.json`) phù hợp định mức `In = 37 A` của Fuji `FJ01-B`.
