# Project Rules — Elevator Vibration & PdM (`vibration`)

## 1. Mục tiêu & Kiến trúc cốt lõi
- Project thu thập dữ liệu điều khiển thang máy (**SmartCabin**, `sn=2026010900100098`, gộp `car 1` và `car 2`, máy kéo gearless **Fuji `FJ01-B`** `15.9 kW / 380 V / In=37 A / 30 cực`) và cảm biến rung **ES-VS-01** (`sn=VS01`, slave ID 3, gắn cổ trụ gối ổ bi NDE máy kéo `car 1` từ `2026-11-27T15:00:00`), cắt thành từng phiên chạy (`data/sessions/car<N>/`), và vận hành nền tảng **Predictive Maintenance (PdM)** qua SQLite Feature Store (`data/pdm.db`).
- Cấu trúc package chuẩn `src/elevator_pdm/` (`pyproject.toml` dùng `hatchling`):
  - `src/elevator_pdm/collector/socketio_client.py`: Tầng truyền WebSocket (RFC 6455) + Engine.IO v4 + Socket.IO v5, gộp gói delta theo `sn` vào `_state[sn]` và lưu gói thô tại `last_packet`.
  - `src/elevator_pdm/collector/es_vs_01_ws.py`: Giải mã thanh ghi rung ES-VS-01 (`decode`, `to_signed16`, `parse_key`, `REG_FIELDS`) và CLI `es-vs-01-ws`.
  - `src/elevator_pdm/collector/session_logger.py`: Ứng dụng thu thập chính (`LoggerApp`, `SessionManager`, `decode_elevator`, `reconcile_run_number`, `TrafficFlag`), tách chuyến đảo chiều nhanh (*fast-reversal*), ghi JSON atomic + `index.csv`, CLI `elevator-logger`.
  - `src/elevator_pdm/hardware/es_vs_01.py`: CLI `es-vs-01` độc lập đọc/cấu hình trực tiếp ES-VS-01 qua RS485 Modbus RTU (`termios`, `fcntl.flock`, `select`).
  - `src/elevator_pdm/features/`: Trích xuất đặc trưng phiên (`schema.py`, `extractor.py`), gắn `sensor_epoch_id` theo `config/sensors.json`.
  - `src/elevator_pdm/store/`: SQLite Feature, Anomaly & Feedback Store (`migrations.py` schema v2, `sqlite_store.py` WAL mode + `reconcile_mount_epochs` + `process_lock`, `archive.py`).
  - `src/elevator_pdm/anomaly/`: Engine 3 tầng (`rules.py`, `statistical.py` + rush-hour current gating, `drift.py`, `baseline.py`, `engine.py`) và khảo sát Isolation Forest ML (`ml_detector.py`).
  - `src/elevator_pdm/api/`: Tầng dịch vụ truy vấn trung lập (`service.py`), Read-only HTTP JSON API (`http_server.py`) và CLI `elevator-pdm` (`cli.py`).
  - `scripts/generate_report_images.py`: Sinh bộ 3 ảnh PNG báo cáo Pilot (`docs/report_images/`, 3200×1800px) đọc `data/pdm.db` ở chế độ chỉ đọc.
  - `tests/`: Bộ 40 kiểm thử `unittest` (unit test, replay 2 bản ghi thực tế trong `fixtures/`, synthetic fault injection, Phase 3 ops/HTTP API & ML benchmark).

## 2. Ràng buộc kỹ thuật bắt buộc
- **Tách biệt Dependencies**:
  - Tầng `collector/` và `hardware/` **tuyệt đối chỉ dùng thư viện chuẩn của Python (`>=3.9`)** — không import `numpy`, `scipy`, `scikit-learn` hay thư viện ngoài. Giữ `dependencies = []` trong `pyproject.toml`.
  - Thư viện khoa học dữ liệu (`numpy`, `scipy`, `scikit-learn`) chỉ khai báo trong `[project.optional-dependencies]` (`pdm`, `ml`) cho tầng phân tích.
- **Python & Quản lý môi trường**: Dùng `uv` với `python-preference = "system"` (`.venv/bin/python`, Python 3.11 trên Orange Pi).
- **Quy trình Build & Triển khai (Không build trên Orange Pi)**:
  - **Tuyệt đối không chạy build** (ví dụ build package/wheel/binary hoặc build dự án nặng) trực tiếp trên máy Orange Pi này.
  - Khi thay đổi cần build, chỉ thực hiện **commit và push lên nhánh `main`**, sau đó thông báo cho người dùng để pull code về máy phát triển và build.
- **Ngôn ngữ**: Giữ docstring, comment, thông báo CLI và tài liệu bằng tiếng Việt rõ ràng, nhất quán với codebase hiện tại.
- **An toàn dữ liệu thu thập**:
  - Tuyệt đối không xóa, ghi đè hoặc sửa dữ liệu thực đã thu thập trong `data/sessions/car1/` và `data/sessions/car2/`.
  - Tiến trình phân tích PdM chỉ mở `data/sessions/` ở chế độ **chỉ đọc** và ghi kết quả riêng vào `data/pdm.db`.
  - Mọi kiểm thử ghi file hoặc SQLite phải dùng `tempfile.TemporaryDirectory()`.

## 3. Quy tắc an toàn khi sửa code
- **Máy trạng thái `SessionManager` (`IDLE -> RUNNING -> CLOSING -> SETTLING -> IDLE`)**:
  - Giữ khả năng tiêm thời gian (`now`, `mono`) vào `on_vibration`, `on_elevator`, `tick`, `on_disconnect`, `shutdown` để đảm bảo tính tất định (deterministic) khi chạy replay test.
  - Luôn lọc gói delta theo cabin bằng `packet_touches_car(packet_data, car)` trước khi xử lý trong `on_elevator`.
  - Giữ quy tắc tách chuyến đảo chiều nhanh (*fast-reversal*) trong pha `CLOSING`: nếu cabin chạy lại trong `< POST_ROLL_S` nhưng đổi chiều hoặc `run_number` đã tăng thì phải chốt phiên cũ và mở phiên mới (không gộp chuyến).
  - Giữ cơ chế `SIGTERM` (`request_stop`) đóng socket và gọi `app.shutdown()` để flush phiên đang mở (`RUNNING` -> `incomplete=True` + `TrafficFlag.REGISTER_GAP`; `CLOSING`/`SETTLING` -> phiên trọn vẹn).
  - Giữ ghi JSON atomic (temp file `.tmp_*.json` + `os.fsync` + `os.replace`) trong `_write()`.
- **Đồng bộ `SocketIOClient`**:
  - `SocketIOClient._state[sn]` là dict dùng chung được cập nhật tại chỗ; không giữ tham chiếu lâu dài tới `merged` bên ngoài callback nếu không copy.
  - Nếu sửa `SocketIOClient._dispatch`, phải giữ `self.last_packet = packet` và arity của callback `on_data(sn, level, merged)`.
- **Kiểm thử bắt buộc sau khi sửa code**:
  - Luôn chạy `.venv/bin/python -m unittest discover -s tests -v` và đảm bảo toàn bộ unit test + fixture replay test đều pass trước khi kết thúc.
