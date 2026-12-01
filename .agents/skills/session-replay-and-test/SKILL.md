---
name: session-replay-and-test
description: >-
  Chạy unit test, kiểm thử replay từ dữ liệu thực trong fixtures/ và kiểm chứng
  các bất biến của máy trạng thái SessionManager, LoggerApp, SocketIOClient,
  FeatureExtractor và SqliteStore. Sử dụng skill này khi sửa logic trong
  src/elevator_pdm/ hoặc khi cần thêm/chạy test.
---

# Kiểm thử & Replay Phiên Thang máy (`session-replay-and-test`)

## 1. Lệnh chạy toàn bộ test suite
Chạy bằng Python trong `.venv` (không cần mạng, không đụng tới `data/sessions/`):

```bash
/home/orangepi/vibration/.venv/bin/python -m unittest discover -s tests -v
```

Hoặc qua `uv`:

```bash
uv run python -m unittest discover -s tests -v
```

Toàn bộ 40 tests trong `tests/` (`test_elevator_session_logger.py`, `test_feature_extractor.py`, `test_sqlite_store.py`, `test_anomaly_engine.py`, `test_phase3_ops_and_ml.py`) phải báo `OK`.

## 2. Hai bộ Fixture Replay chuẩn trong `fixtures/`
1. [`fixtures/conn_data_20261103.jsonl`](../../../fixtures/conn_data_20261103.jsonl):
   - Bản ghi `CONN_DATA` ~10 phút (2026-11-03) của `SmartCabin` (`2026010900100098`), có cả `car 1` và `car 2`, không có `VS01`.
   - Kết quả kỳ vọng:
     - `car 1`: 11 phiên (1 phiên đầu `incomplete=True` với `run_number = (7<<16)|45004`, tiếp theo 10 phiên hoàn chỉnh `45005..45014`).
     - `car 2`: 12 phiên hoàn chỉnh (`run_number` từ `(1<<16)|45591` đến `(1<<16)|45602`).
2. [`fixtures/live_20261117_cabin_vs01.jsonl`](../../../fixtures/live_20261117_cabin_vs01.jsonl):
   - Bản ghi live ~10 phút (2026-11-17) gồm cả `SmartCabin` và `VS01`.
   - Kết quả kỳ vọng:
     - `car 1`: 9 phiên hoàn chỉnh (chuyến thứ 10 ở `t=580.7s` còn đang chạy khi hết file), tất cả có mẫu `vibration` đúng thứ tự pha.
     - `car 2`: 9 phiên hoàn chỉnh, mảng `vibration` rỗng (`[]`).

## 3. Các bất biến bắt buộc khi viết hoặc sửa test
1. **Chuỗi tầng liên tục (`assert_floors_chain`)**: `prev["floor_to"] == cur["floor_from"]`.
2. **Độ trễ phát hiện (`assert_timing_quality`)**: Với phiên `incomplete == False`, `start_uncertainty_s > 0`, `stop_uncertainty_s > 0`, `n_ctrl_run >= 1`.
3. **Bộ đếm chuyến (`run_counter_delta`)**: Mọi phiên sau phiên đầu tiên trên cùng cabin trong một lần ghi liên tục phải có `run_counter_delta == 1`.
4. **Thứ tự pha rung (`vibration[*]["phase"]`)**: Dãy con đơn điệu của `["pre", "start_window", "run", "stop_window", "post"]`, `t_ms` tăng dần, mẫu `phase == "run"` nằm trong `[start_ms, end_ms]`.
5. **Tiêm thời gian (`now`, `mono`)**: Không dùng `time.sleep` trong unit test; truyền trực tiếp `now` và `mono`.
6. **Feature Store idempotent & đồng bộ epoch**: `ingest_sessions_dir` chạy nhiều lần không sinh bản ghi trùng, bỏ qua `.tmp_*.json`, không crash khi gặp JSON hỏng và `reconcile_mount_epochs` cập nhật đúng `sensor_epoch_id` khi bổ sung mốc mới.
7. **Tách chuyến đảo chiều nhanh (*fast-reversal*) & hiệu chuẩn dòng giờ cao điểm**: Trong pha `CLOSING`, đảo chiều hoặc tăng `run_number` trong `< POST_ROLL_S` phải tách thành 2 phiên riêng; dòng giờ cao điểm sát `p99` hoặc dưới ngưỡng định mức không được sinh `WARNING`/`CRITICAL` giả.
