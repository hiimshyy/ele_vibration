# Elevator Vibration & Predictive Maintenance (`vibration`)

Hệ thống thu thập dữ liệu điều khiển thang máy (**SmartCabin**, `car 1` + `car 2`) kết hợp cảm biến rung/nhiệt **ES-VS-01** (`VS01`, gắn máy kéo `car 1`) và xây dựng nền tảng **Predictive Maintenance (PdM)** trên Orange Pi.

## Cấu trúc thư mục

```text
vibration/
├── config/sensors.json                     # Cấu hình cabin, mốc lắp đặt cảm biến (mount_epoch), ngưỡng
├── src/elevator_pdm/
│   ├── collector/                          # Thuần Python stdlib — thu thập sống qua Socket.IO iot_core
│   │   ├── socketio_client.py
│   │   ├── es_vs_01_ws.py
│   │   └── session_logger.py
│   ├── hardware/                           # Thuần Python stdlib — đọc trực tiếp RS485 Modbus RTU
│   │   └── es_vs_01.py
│   ├── features/                           # Trích xuất đặc trưng mỗi chuyến (TripFeature)
│   ├── store/                              # SQLite Feature & Anomaly Store (data/pdm.db, WAL)
│   ├── anomaly/                            # Engine phát hiện bất thường (Phase 2)
│   └── api/                                # Tầng dịch vụ truy vấn JSON DTO & CLI `elevator-pdm`
├── tests/                                  # Unit tests & replay fixtures
├── fixtures/                               # Bản ghi thực tế dùng cho replay test
├── deploy/                                 # Unit systemd (`elevator-logger.service`)
├── docs/                                   # Kiến trúc, roadmap PdM, đánh giá cảm biến, manual MGX75
└── data/                                   # (gitignored) sessions/car1, car2 & pdm.db
```

## Cài đặt & Chạy nhanh

```bash
# Đồng bộ môi trường ảo (dùng Python hệ thống 3.11 trên Orange Pi)
uv sync

# Chạy thu thập phiên chạy thang máy (car 1 + car 2, rung VS01 vào car 1)
.venv/bin/elevator-logger --car 1 2 --vib-car 1 --outdir data/sessions

# Nạp tăng dần các phiên JSON vào SQLite Feature Store (data/pdm.db)
.venv/bin/elevator-pdm ingest

# Xem tổng quan DB & các tuyến tầng phổ biến (hỗ trợ --json)
.venv/bin/elevator-pdm status
.venv/bin/elevator-pdm routes --car 1 --limit 10

# Chạy toàn bộ bộ kiểm thử
.venv/bin/python -m unittest discover -s tests -v
```

## Tài liệu kỹ thuật
- [docs/pdm-roadmap.md](docs/pdm-roadmap.md) — Kiến trúc & kế hoạch phát triển PdM (Phase 0 → Phase 4).
- [docs/elevator-session-vibration-plan.md](docs/elevator-session-vibration-plan.md) — Đặc tả cắt phiên chạy thang máy & máy trạng thái.
- [docs/es-vs-01-assessment.md](docs/es-vs-01-assessment.md) — Đánh giá phần cứng cảm biến ES-VS-01.
- [docs/Address_Elevator.md](docs/Address_Elevator.md) — Bảng thanh ghi biến tần INVT.
- [docs/MGX75_MANUAL.md](docs/MGX75_MANUAL.md) — Tài liệu kỹ thuật máy kéo gearless Montanari MGX75.
