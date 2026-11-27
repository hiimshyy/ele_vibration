---
name: sensor-and-service-ops
description: >-
  Chẩn đoán kết nối Socket.IO iot_core, đọc/cấu hình trực tiếp cảm biến rung
  ES-VS-01 qua Modbus RTU RS485 (/dev/ttyUSB0), và quản lý systemd service
  elevator-logger.service. Sử dụng skill này khi kiểm tra trạng thái thu thập
  live, debug lỗi mất dữ liệu hoặc triển khai/khởi động lại service trên Orange Pi.
---

# Vận hành Cảm biến & Dịch vụ Thu thập (`sensor-and-service-ops`)

## 1. Kiểm tra luồng Socket.IO từ `iot_core` (`es-vs-01-ws`)
`iot_core` chạy tại cổng `:3000` (hoặc qua nginx HTTPS). Để kiểm tra nhanh gói `CONN_DATA` mà không ảnh hưởng tới logger đang chạy:

```bash
# Kiểm tra gói VS01 (1 gói rồi thoát, in kèm JSON thô)
/home/orangepi/vibration/.venv/bin/es-vs-01-ws --once --raw --timeout 10

# Kiểm tra gói SmartCabin (2 cabin)
/home/orangepi/vibration/.venv/bin/es-vs-01-ws --sn 2026010900100098 --level 2026010900100098 --once --raw --timeout 15
```

- Nếu chạy từ máy khác trong LAN tới Orange Pi: thêm `--url https://orangepi.local --insecure`.

## 2. Đọc trực tiếp ES-VS-01 qua RS485 Modbus RTU (`es-vs-01`)
> **Lưu ý quan trọng**: `es_vs_01.py` đặt khóa độc quyền `fcntl.flock(LOCK_EX | LOCK_NB)` lên cổng serial (mặc định `/dev/ttyUSB0`). Nếu `iot_core` đang mở cổng serial này thì chỉ dùng `es-vs-01-ws`, hoặc phải tạm dừng tiến trình giữ cổng trước khi chạy `es-vs-01`.

```bash
# Đọc thử 1 lần ở cấu hình mặc định (/dev/ttyUSB0, 19200 8N1, slave 3)
/home/orangepi/vibration/.venv/bin/es-vs-01 --port /dev/ttyUSB0 --baud 19200 --slave 3 --once
```

- Cảm biến cập nhật mỗi **~1118 ms** và im lặng trên bus **~250–490 ms** mỗi chu kỳ. Với `--timeout 0.2 --retries 4` (mặc định), một lần poll sẽ tự vượt qua cửa sổ im lặng.
- Đổi baud cảm biến (ghi thanh ghi `0x07D1` / 2001):
  ```bash
  /home/orangepi/vibration/.venv/bin/es-vs-01 --port /dev/ttyUSB0 --baud <baud_hien_tai> --slave 3 --set-baud <baud_moi>
  ```

## 3. Quản lý Systemd Service (`deploy/elevator-logger.service`)
File cấu hình: [`deploy/elevator-logger.service`](../../../deploy/elevator-logger.service).

### Điều kiện tiên quyết
Unit dùng `ProtectHome=read-only` và `ReadWritePaths=/home/orangepi/vibration/data`. Thư mục `/home/orangepi/vibration/data/sessions` **bắt buộc phải tồn tại** trước khi start service, nếu không systemd sẽ báo lỗi `226/NAMESPACE`.

### Các lệnh vận hành chuẩn trên host Orange Pi
```bash
# Cài đặt / cập nhật unit file
mkdir -p /home/orangepi/vibration/data/sessions
sudo cp /home/orangepi/vibration/deploy/elevator-logger.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now elevator-logger.service

# Kiểm tra trạng thái & xem log phiên theo thời gian thực
systemctl status elevator-logger
journalctl -u elevator-logger -f

# Khởi động lại sau khi cập nhật code (gửi SIGTERM -> logger tự flush phiên đang mở trước khi thoát)
sudo systemctl restart elevator-logger
```

## 4. Quản lý Systemd Timer cho PdM Analyzer (`deploy/elevator-pdm.service` + `.timer`)
Chạy `elevator-pdm run` định kỳ mỗi 3 phút ở mức ưu tiên thấp (`Nice=10`, `IOSchedulingClass=idle`, `MemoryMax=256M`), sử dụng khóa `data/.pdm.lock` nên không xung đột với lệnh CLI chạy tay:

```bash
sudo cp /home/orangepi/vibration/deploy/elevator-pdm.service /home/orangepi/vibration/deploy/elevator-pdm.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now elevator-pdm.timer

# Kiểm tra lịch chạy & log lần chạy gần nhất
systemctl list-timers elevator-pdm.timer
journalctl -u elevator-pdm.service -n 20
```
