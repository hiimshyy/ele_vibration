# Elevator Vibration & Predictive Maintenance (`vibration`)

Hệ thống thu thập dữ liệu điều khiển thang máy (**SmartCabin**, `car 1` + `car 2`, máy kéo gearless **Fuji `FJ01-B`** `15.9 kW`) kết hợp cảm biến rung/nhiệt **ES-VS-01** (`VS01`, gắn cổ trụ gối ổ bi NDE máy kéo `car 1`) và nền tảng **Predictive Maintenance (Edge PdM)** chạy nền 24/7 trên Orange Pi.

## Cấu trúc thư mục

```text
vibration/
├── config/sensors.json                     # Cấu hình máy kéo Fuji FJ01-B, mount_epoch VS01 (v1/v2), ngưỡng
├── src/elevator_pdm/
│   ├── collector/                          # Thuần Python stdlib — thu thập sống qua Socket.IO iot_core
│   │   ├── socketio_client.py
│   │   ├── es_vs_01_ws.py
│   │   └── session_logger.py               # Cắt phiên (hỗ trợ fast-reversal), ghi JSON atomic + index.csv
│   ├── hardware/                           # Thuần Python stdlib — đọc trực tiếp RS485 Modbus RTU
│   │   └── es_vs_01.py
│   ├── features/                           # Trích xuất đặc trưng mỗi chuyến (TripFeature)
│   ├── store/                              # SQLite Feature/Anomaly Store (WAL) + process_lock + reconcile epoch + archive
│   ├── anomaly/                            # Engine 3 tầng (rules, statistical MAD + rush-hour gating, drift) + Isolation Forest ML
│   └── api/                                # PdmService, CLI `elevator-pdm` & Read-only HTTP JSON API
├── scripts/
│   └── generate_report_images.py           # Sinh tự động bộ 3 ảnh PNG 3200×1800px báo cáo Pilot từ data/pdm.db
├── tests/                                  # 40 unit tests, fixture replay, synthetic fault injection & Phase 3 ops/ML
├── fixtures/                               # Bản ghi thực tế dùng cho replay test
├── deploy/                                 # systemd units (`elevator-logger.service`, `elevator-pdm.{service,timer}`)
├── docs/                                   # Kiến trúc, roadmap PdM (v1.0), đánh giá cảm biến, ảnh báo cáo Pilot
│   └── report_images/                      # Bộ 3 hình PNG báo cáo tổng quan, dashboard 14 ngày & tối ưu v1→v2
└── data/                                   # (gitignored) sessions/car1, car2, pdm.db, archives/
```

## Kết quả Pilot thực tế (18/11 – 01/12/2026)

Hệ thống đã vận hành ổn định 24/7 trên Orange Pi trong 14 ngày (**13.700+ chuyến** trên 2 cabin, `97%` chuyến sạch, `970+` tuyến baseline tự học) và hoàn tất tối ưu vị trí lắp cảm biến `VS01` từ hộp đầu nối sang cổ trụ gối ổ bi NDE (`-83%` nhiễu vận tốc rung vỏ).

![Kiến trúc Hệ thống Edge PdM & Kết quả Tổng quan Pilot](docs/report_images/01_architecture_pilot_overview.png)
![Dashboard Kết quả Vận hành Thực tế 14 Ngày (Car 1 & Car 2)](docs/report_images/02_operational_dashboard_14d.png)
![Tối ưu Vị trí Cảm biến, Phân tích Cảnh báo & Đề xuất Feedback Loop](docs/report_images/03_sensor_optimization_feedback_loop.png)

Để tự cập nhật lại 3 hình báo cáo trên theo số liệu mới nhất trong `data/pdm.db` (thuần stdlib + Chromium headless, mở DB ở chế độ chỉ đọc):

```bash
.venv/bin/python scripts/generate_report_images.py
```

## Cài đặt & Chạy nhanh

```bash
# Cài đặt tối thiểu (thuần stdlib cho collector & PdM thống kê)
uv sync

# Hoặc cài thêm nhóm thư viện phân tích & ML (numpy, scipy, scikit-learn)
uv sync --extra pdm --extra ml

# 1. Thu thập sống (thường chạy qua deploy/elevator-logger.service)
.venv/bin/elevator-logger --car 1 2 --vib-car 1 --outdir data/sessions

# 2. Chạy trọn gói một chu kỳ PdM (ingest tăng dần + đối chiếu epoch + phát hiện bất thường + sức khỏe ngày)
.venv/bin/elevator-pdm run

# 3. Kiểm tra trạng thái, điểm sức khỏe ngày & danh sách cảnh báo
.venv/bin/elevator-pdm status
.venv/bin/elevator-pdm health --days 14
.venv/bin/elevator-pdm anomalies --min-severity WARNING --limit 25

# 4. Khảo sát A/B Tầng 2 thống kê vs Isolation Forest ML
.venv/bin/elevator-pdm benchmark-ml

# 5. Gắn nhãn phản hồi bảo trì cho cảnh báo & nén archive dữ liệu cũ (mặc định dry-run)
.venv/bin/elevator-pdm feedback <anomaly_id> --label true_positive --note "kiểm tra thực tế"
.venv/bin/elevator-pdm archive --before 2026-11-01

# 6. (Tùy chọn khi tích hợp dashboard) Bật Read-only HTTP JSON API nội bộ
.venv/bin/elevator-pdm serve --host 127.0.0.1 --port 8765

# 7. Chạy toàn bộ bộ kiểm thử (40 tests)
.venv/bin/python -m unittest discover -s tests -v
```

## Vận hành nền bằng systemd (Orange Pi)
- Thu thập live: `deploy/elevator-logger.service`
- Phân tích PdM định kỳ mỗi 3 phút (ưu tiên thấp `Nice=10`, giới hạn `MemoryMax=256M`):
  ```bash
  sudo cp deploy/elevator-pdm.service deploy/elevator-pdm.timer /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now elevator-pdm.timer
  systemctl list-timers elevator-pdm.timer
  ```

## Tài liệu kỹ thuật
- [docs/pdm-roadmap.md](docs/pdm-roadmap.md) — Kiến trúc, hiện trạng Pilot 14 ngày & lộ trình phát triển PdM (v1.0, Phase 1–3 hoàn tất → Phase 4).
- [docs/elevator-session-vibration-plan.md](docs/elevator-session-vibration-plan.md) — Đặc tả cắt phiên chạy thang máy, máy trạng thái (kể cả fast-reversal) & nhật ký vị trí cảm biến (§8.1).
- [docs/es-vs-01-assessment.md](docs/es-vs-01-assessment.md) — Đánh giá phần cứng cảm biến ES-VS-01 & kết quả thực đo sau khi dời lên gối ổ bi Fuji `FJ01-B`.
- [docs/Address_Elevator.md](docs/Address_Elevator.md) — Bảng thanh ghi biến tần INVT.
- [docs/MGX75_MANUAL.md](docs/MGX75_MANUAL.md) — *(Tham chiếu lịch sử)* Tài liệu kỹ thuật Montanari MGX75; máy kéo thực tế của cả 2 cabin đã xác nhận từ nhãn máy là **Fuji `FJ01-B`** (xem `config/sensors.json`).
