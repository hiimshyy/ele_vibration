# Elevator Vibration & Predictive Maintenance (`vibration`)

Hệ thống thu thập dữ liệu điều khiển thang máy (**SmartCabin**, `car 1` + `car 2`) kết hợp cảm biến rung/nhiệt **ES-VS-01** (`VS01`, gắn máy kéo `car 1`) và nền tảng **Predictive Maintenance (PdM)** trên Orange Pi.

## Cấu trúc thư mục

```text
vibration/
├── config/sensors.json                     # Cấu hình cabin, mốc lắp đặt cảm biến (mount_epoch), ngưỡng
├── src/elevator_pdm/
│   ├── collector/                          # Thuần Python stdlib — thu thập sống qua Socket.IO iot_core
│   │   ├── socketio_client.py
│   │   ├── es_vs_01_ws.py
│   │   └── session_logger.py               # Ghi JSON atomic + index.csv
│   ├── hardware/                           # Thuần Python stdlib — đọc trực tiếp RS485 Modbus RTU
│   │   └── es_vs_01.py
│   ├── features/                           # Trích xuất đặc trưng mỗi chuyến (TripFeature)
│   ├── store/                              # SQLite Feature/Anomaly Store (WAL) + process_lock + archive
│   ├── anomaly/                            # Engine 3 tầng (rules, statistical, drift) + Isolation Forest ML
│   └── api/                                # PdmService, CLI `elevator-pdm` & Read-only HTTP JSON API
├── tests/                                  # Unit tests, fixture replay & synthetic fault injection
├── fixtures/                               # Bản ghi thực tế dùng cho replay test
├── deploy/                                 # systemd units (`elevator-logger.service`, `elevator-pdm.{service,timer}`)
├── docs/                                   # Kiến trúc, roadmap PdM, đánh giá cảm biến, manual MGX75
└── data/                                   # (gitignored) sessions/car1, car2, pdm.db, archives/
```

## Cài đặt & Chạy nhanh

```bash
# Cài đặt tối thiểu (thuần stdlib cho collector & PdM thống kê)
uv sync

# Hoặc cài thêm nhóm thư viện phân tích & ML (numpy, scipy, scikit-learn)
uv sync --extra pdm --extra ml

# 1. Thu thập sống (thường chạy qua deploy/elevator-logger.service)
.venv/bin/elevator-logger --car 1 2 --vib-car 1 --outdir data/sessions

# 2. Chạy trọn gói một chu kỳ PdM (ingest tăng dần + phát hiện bất thường + sức khỏe ngày)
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

# 7. Chạy toàn bộ bộ kiểm thử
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
- [docs/pdm-roadmap.md](docs/pdm-roadmap.md) — Kiến trúc & kế hoạch phát triển PdM (Phase 0 → Phase 4).
- [docs/elevator-session-vibration-plan.md](docs/elevator-session-vibration-plan.md) — Đặc tả cắt phiên chạy thang máy & máy trạng thái.
- [docs/es-vs-01-assessment.md](docs/es-vs-01-assessment.md) — Đánh giá phần cứng cảm biến ES-VS-01.
- [docs/Address_Elevator.md](docs/Address_Elevator.md) — Bảng thanh ghi biến tần INVT.
- [docs/MGX75_MANUAL.md](docs/MGX75_MANUAL.md) — Tài liệu kỹ thuật máy kéo gearless Montanari MGX75.
