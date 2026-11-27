# Kiến trúc & Kế hoạch Phát triển Hệ thống Predictive Maintenance (PdM) Máy kéo Thang máy

> **Phiên bản:** 0.1 (Bản thảo bàn giao chốt với team RnD)  
> **Ngày lập:** 2026-11-25  
> **Phạm vi:** Dự án `vibration` trên Orange Pi (`aarch64`, 8 cores, 3.8 GiB RAM, ~1.4 GiB khả dụng, 33 GiB ổ đĩa trống)  
> **Tài liệu liên quan:** `elevator-session-vibration-plan.md`, `es-vs-01-assessment.md`, `Address_Elevator.md`, `MGX75_MANUAL.md`

---

## 1. Mục tiêu & Tóm tắt 9 Quyết định Kiến trúc đã chốt

Mục tiêu của dự án là nâng cấp hệ thống thu thập dữ liệu hiện tại (`elevator-logger`) thành **module phát hiện bất thường và theo dõi sức khỏe máy kéo thang máy (Predictive Maintenance)** dựa trên 3 nguồn tín hiệu sẵn có: **cảm biến rung/nhiệt ES-VS-01**, **dữ liệu di chuyển**, và **trạng thái board điều khiển SmartCabin**.

| # | Hạng mục thiết kế | Quyết định đã thống nhất |
|---|---|---|
| 1 | **Mô hình vận hành** | Tách tiến trình độc lập khỏi `elevator-logger`; quét tăng dần mỗi **1–5 phút** (phát hiện bất thường theo chuyến) kết hợp tổng hợp **xu hướng theo ngày**. Không làm gián đoạn luồng thu thập sống. |
| 2 | **Nơi chạy & Thư viện** | Chạy trực tiếp trên Orange Pi. Lớp thu thập (`collector`) giữ **thuần Python stdlib**; lớp phân tích PdM dùng **`sqlite3` + `numpy`/`scipy`**, thiết kế interface detector mở để khảo sát và bổ sung `scikit-learn` (Isolation Forest / LOF) nếu cần. |
| 3 | **Đầu ra & Tích hợp** | Lưu trung tâm tại **SQLite (`data/pdm.db`)** + cung cấp tầng Service/DTO JSON tối giản để tích hợp vào hệ thống/dashboard sẵn có (không dựng UI web riêng trong giai đoạn đầu). |
| 4 | **Cấu trúc thư mục** | Chuẩn hóa toàn bộ sang **`src/elevator_pdm/`** (`collector`, `features`, `store`, `anomaly`, `api`) + `tests/` + `docs/`, giữ tương thích ngược 100% lệnh CLI (`elevator-logger`, `es-vs-01`, `es-vs-01-ws`) và `deploy/elevator-logger.service`. |
| 5 | **Baseline & Mốc cảm biến** | Tách độc lập **Baseline Controller** và **Baseline Cảm biến theo `mount_epoch`** (khai báo qua file config). Tự động loại bỏ các phiên `MAINTENANCE`, `FIRE`, `FAULT`, `incomplete` khỏi tập học chuẩn. |
| 6 | **Giao thức tích hợp ngoài** | **Chờ chốt với team RnD** (CLI JSON / Read-only HTTP JSON API / Webhook). Thiết kế tầng Service + DTO trung lập để lắp adapter sau mà không sửa lõi phân tích. |
| 7 | **Phạm vi nguồn dữ liệu** | Giai đoạn 1 tự chủ hoàn toàn trên dữ liệu project `vibration`. Giữ sẵn khóa `(car, run_number)` trong SQLite để dễ join với `face_recog_app` (`db/traffic.db`) về tải/lưu lượng hành khách sau này. |
| 8 | **Lưu trữ dài hạn** | Giữ nguyên cấu trúc phẳng `data/sessions/car<N>/` và toàn bộ dữ liệu cũ; bổ sung **ghi atomic** (temp file + `os.replace`) ở `collector`; mọi truy vấn phân tích chạy trên `data/pdm.db`; hỗ trợ nén archive theo tháng về sau. |
| 9 | **Bước triển khai đầu tiên** | Hoàn thiện tài liệu kiến trúc & kế hoạch này để rà soát, thống nhất cùng team RnD trước khi tái cấu trúc và viết code. |

---

## 2. Hiện trạng Thiết bị & Kiểm toán Dữ liệu Thực tế (18/11 – 25/11/2026)

### 2.1 Bối cảnh phần cứng
- **Máy kéo (cập nhật 2026-11-27 từ ảnh nhãn máy thực tế):** **FUJI ML ELEVATOR SDN.BHD — `FJ01-B`** (PM Gearless, Made in Malaysia, `2022.04`, dùng chung cho cả Car 1 & Car 2 — *đính chính thông tin cũ tưởng là Montanari MGX75*):
  - Thông số nhãn: `15.9 kW`, `380 V`, **`In = 37 A`**, `795 N·m`, `30 cực`, `47.8 Hz`, `191 rpm`, puly `Ø400 mm`, cáp `6×Ø10 mm`, treo `2:1`, tải `1150 kg`, tốc độ định mức `2.0 m/s`, khối lượng `390 kg`, quán tính `12 kg·m²`.
  - Ở tốc độ khai thác thực tế `~1.506 m/s`: trục puly quay **`1X ≈ 2.40 Hz`** (~144 rpm), tần số điện từ stator (15 đôi cực) là **`36 Hz`** (hài `72 Hz`). *(Chờ bổ sung tài liệu kỹ thuật chi tiết của Fuji `FJ01-B`.)*
- **Cảm biến rung ES-VS-01 (`VS01`, slave 3, gắn Car 1):**
  - Xuất giá trị tổng hợp vô hướng (không có waveform/FFT), dải tần `10–5000 Hz`, phân giải `0.1 mm/s` / `0.1 m/s²` / `0.1 °C`, chu kỳ cập nhật nội bộ `~1118 ms`, có deadband ở biên độ thấp.
  - **Vị trí lắp đặt:** Đã dời từ hộp đầu nối điện (`car1_vs01_junction_box_v1`) sang **cổ trụ gang đúc gối ổ bi trung tâm (phía encoder / NDE)** bằng đế nam châm từ `2026-11-27T15:00:00` (`car1_vs01_nde_bearing_hub_v2`).
- **Board điều khiển SmartCabin (`sn=2026010900100098`):** Gộp 2 cabin (`car 1`, `car 2`), đẩy delta qua `iot_core` (`~0.9–1.0 s`/mẫu khi chạy, tối đa `~4.7 s`, im lặng khi đứng yên). Khối lỗi biến tần `0x3000+` (`12288/12290`) hiện **chưa được `iot_core` publish** (`null`).

### 2.2 Số liệu định lượng 8 ngày thu thập thực tế (`2026-11-18` → `2026-11-25 16:47`)

| Chỉ số | Car 1 (có VS01) | Car 2 (chỉ controller) | Ghi chú kỹ thuật |
|---|---|---|---|
| Tổng số phiên đã ghi | `4.352` | `3.279` | Ngày làm việc cao điểm: `700–858` chuyến/ngày/cabin (~`250k–300k` chuyến/năm/cabin) |
| Phiên sạch (đủ chuẩn học baseline) | `4.006` | `3.239` | Đã loại `incomplete`, `MAINTENANCE`, `FAULT`, `FIRE` |
| Phiên `MAINTENANCE` (bảo trì thật) | `345` (`21/11–24/11`) | `37` (`18/11–23/11`) | Bắt buộc lọc khỏi tập baseline |
| Phiên `FAULT` / `FIRE` | `0` FAULT / `1` FIRE (`22/11`) | `1` FAULT (`18/11`) / `1` FIRE (`22/11`) | `22/11 08:50–08:56` là diễn tập/thử chế độ cháy cả 2 cabin |
| Dòng điện sạch chiều **Lên (`up`)** (`8481` raw) | p50=`185`, p95=`231`, p99=`244`, max=`423` | p50=`109`, p95=`163`, p99=`258`, max=`396` | Cả 2 cabin đều ăn dòng chiều xuống cao hơn chiều lên (cabin nhẹ kéo ngược đối trọng) |
| Dòng điện sạch chiều **Xuống (`down`)** (`8481` raw) | p50=`233`, p95=`279`, p99=`295`, max=`449` | p50=`142`, p95=`180`, p99=`212`, max=`502` | **Car 1 cao gấp ~1.7–1.8× Car 2 trên cùng tuyến tầng** (cần RnD kiểm tra!) |
| Tuyến mẫu `1 -> 8` (`up`) | `curr_med=220` (p95=`243`), `dur_med=26.5 s` | `curr_med=118` (p95=`139`), `dur_med=27.4 s` | Thời gian chuyến theo tuyến rất ổn định; Car 2 chậm hơn Car 1 ~`0.9–1.3 s` ở mọi tuyến |
| Tuyến mẫu `8 -> 1` (`down`) | `curr_med=255` (p95=`286`), `dur_med=26.6 s` | `curr_med=160` (p95=`181`), `dur_med=27.3 s` | Khẳng định **phải xây baseline riêng theo `(car, direction, floor_from, floor_to)`** |
| Rung VS01 (`phase == "run"`) | `v_max` p50=`0.2–0.3`, max=`0.8–0.9 mm/s`; `a_max` p50=`0.4`, max=`1.0 m/s²` | Không có cảm biến | Chỉ nhảy `2–10` mức lượng tử (0.1/count) do gắn trên vỏ + cắt `10 Hz` + deadband |
| Nhiệt độ VS01 | `36.2 – 40.3 °C` (phân giải `0.1 °C`) | Không có cảm biến | Tín hiệu mượt, dùng tốt ngay cho theo dõi xu hướng nhiệt |

### 2.3 Phát hiện quan trọng cần team RnD xác minh sớm
1. **Chênh lệch dòng điện ~1.8× giữa Car 1 và Car 2 trên cùng hành trình** (ví dụ `0->1`: `151` vs `80`; `1->8`: `220` vs `118`; `8->1`: `255` vs `160`), kèm đỉnh `423–502`:
   - *(Cập nhật 2026-11-27)* Đã xác nhận từ nhãn máy: cả 2 cabin đều dùng **Fuji `FJ01-B` (`In = 37 A`)** nên mức đỉnh `42–50 A` (nếu scale `0.1 A`) là **hợp lý về mặt định mức** (không còn bị hiểu nhầm là vượt `Imax 28 A` của MGX75). Tuy nhiên vì 2 máy giống hệt nhau, vẫn **rất cần RnD kiểm tra lý do Car 1 ăn dòng cao gấp ~1.7–1.8× Car 2** (hệ số scale biến tần `8481`, cân bằng đối trọng hay ma sát cơ khí).
2. **Độ lệch thời gian chuyến đều đặn `0.9–1.3 s` giữa Car 1 và Car 2** (Car 2 luôn lâu hơn trên mọi tuyến dù `speed_max` cùng `1506 mm/s`): khả năng do thông số gia tốc/giảm tốc hoặc thời gian bằng tầng khác nhau — xác nhận sự cần thiết của baseline riêng từng cabin.
3. **Kế hoạch dời cảm biến `VS01` (đã thực hiện 2026-11-27T15:00:00):** Dữ liệu cũ ở vỏ hộp đầu nối giữ nhãn `car1_vs01_junction_box_v1`; dữ liệu từ `2026-11-27T15:00:00` trở đi trên cổ trụ gang đúc gối ổ bi được tách sang `car1_vs01_nde_bearing_hub_v2`.

---

## 3. Phân tầng Năng lực Predictive Maintenance (Kỳ vọng thực tế)

| Mức độ | Phạm vi & Phần cứng | Khả năng phát hiện | Thời điểm triển khai |
|---|---|---|---|
| **Mức 1 — Condition Monitoring & Anomaly Detection** | Phần cứng hiện có (`SmartCabin` Car 1+2 + `ES-VS-01` Car 1) | - **Điện & Cơ khí truyền động:** dòng điện tăng bất thường theo tuyến tầng (lệch đối trọng, phanh kéo, ma sát ray/puly, quá tải).<br>- **Động học hành trình:** thời gian chuyến kéo dài, không đạt tốc độ định mức, bất thường bằng tầng/cửa.<br>- **Nhiệt độ máy kéo (Car 1):** quá nhiệt bề mặt, tốc độ tăng nhiệt bất thường theo mật độ chuyến (phanh kéo, quạt hỏng, bó ổ bi giai đoạn muộn).<br>- **Rung tổng ES-VS-01 (Car 1):** cảnh báo rung lớn kiểu ISO / trôi nền rõ rệt (phát huy rõ hơn sau khi dời VS01 lên thân máy kéo).<br>- **Board điều khiển:** thống kê tần suất `FAULT`, `OVERLOAD`, `REGISTER_GAP`, chu kỳ bảo trì. | **Triển khai ngay (Phase 1–3)** |
| **Mức 2 — Chẩn đoán sâu & Dự báo tuổi thọ (Full PdM)** | Bổ sung accelerometer thô tần số thấp (vd. **ADXL355** gắn ren/keo lên gối ổ bi) + `iot_core` publish khối lỗi `0x3000+` + nhật ký bảo trì có nhãn | - Phát hiện sớm lỗi ổ bi (`BPFO/BPFI ~10–30 Hz`, envelope spectrum).<br>- Tách pha quá độ nhả/đóng phanh EMFO0 (vài chục ms).<br>- Mô hình học máy có giám sát / ước lượng xu hướng suy giảm chi tiết theo loại hư hỏng. | **Mở rộng sau (Phase 4)** |

---

## 4. Kiến trúc Tổng thể Hệ thống

```mermaid
flowchart LR
    subgraph SRC["Nguồn dữ liệu sống"]
        IOT["iot_core Socket.IO (:3000)\nSmartCabin (car 1+2) + VS01 (car 1)"]
        CFG["config/sensors.json\nMốc lắp đặt (mount_epoch) & tham số"]
    end

    subgraph COL["Tiến trình 1: Collector (stdlib-only, systemd)"]
        SIO["collector/socketio_client.py"]
        LOG["collector/session_logger.py\n(atomic JSON + index.csv)"]
    end

    subgraph RAW["Dữ liệu thô (Immutable)"]
        SESS["data/sessions/car1 & car2\n(<session_id>_<dir>.json)"]
    end

    subgraph PDM["Tiến trình 2: PdM Analyzer (chạy mỗi 1-5 phút + tổng hợp ngày)"]
        ING["features/extractor.py\nIngest tăng dần & trích xuất đặc trưng"]
        DB["store/sqlite_store.py\n(data/pdm.db)"]
        BASE["anomaly/baseline.py\nController + Sensor Mount Epoch"]
        DET["anomaly/detectors/\nRules + Robust Stats + Drift + (ML plug-in)"]
    end

    subgraph API["Tầng xuất kết quả (Chốt giao thức với RnD)"]
        SVC["api/service.py\nQuery Service & JSON DTO chuẩn"]
        ADP["Adapter tùy chọn:\nCLI JSON / HTTP API / Webhook"]
    end

    IOT --> SIO --> LOG --> SESS
    SESS -->|"chỉ đọc tăng dần"| ING
    CFG --> ING
    CFG --> BASE
    ING --> DB
    DB <--> BASE
    DB --> DET
    BASE --> DET
    DET -->|"ghi anomalies & daily_health"| DB
    DB --> SVC --> ADP
```

### Nguyên tắc tách biệt quan trọng
1. **Cô lập lỗi tuyệt đối:** `collector` và `pdm-analyzer` là hai tiến trình hoàn toàn tách biệt, giao tiếp một chiều qua tập tin JSON trong `data/sessions/`. `pdm-analyzer` chỉ mở `data/sessions/` ở chế độ **chỉ đọc**.
2. **Tiết kiệm tài nguyên trên Orange Pi:** `pdm-analyzer` chạy theo chu kỳ 1–5 phút (qua `systemd timer` hoặc vòng lặp nhẹ) chỉ xử lý các file JSON **chưa có trong `data/pdm.db`** (thường chỉ 1–10 file/chu kỳ), tiêu thụ ~30–60 MB RAM trong vài trăm mili-giây rồi giải phóng.
3. **Tầng lưu trữ trung tâm SQLite (`WAL mode`):** Cho phép tiến trình ghi (`pdm-analyzer`) và tiến trình đọc (CLI/API của hệ thống ngoài) truy cập đồng thời mà không khóa nhau.

---

## 5. Cấu trúc Thư mục Chuẩn Mục tiêu (`src/elevator_pdm/`)

```text
vibration/
├── pyproject.toml                         # Khai báo src-layout, deps core=[] và optional [pdm], [ml]
├── uv.lock
├── AGENTS.md                              # Project Rules
├── README.md                              # Tổng quan dự án, cài đặt & chạy nhanh
├── config/
│   └── sensors.json                       # Khai báo cabin, mount_epoch VS01, ngưỡng vật lý & scale
├── src/
│   └── elevator_pdm/
│       ├── __init__.py
│       ├── collector/                     # THUẦN STDLIB — không import numpy/scipy
│       │   ├── __init__.py
│       │   ├── socketio_client.py         # Di chuyển từ root socketio_client.py
│       │   ├── es_vs_01_ws.py             # Di chuyển từ root es_vs_01_ws.py
│       │   └── session_logger.py          # Di chuyển từ root elevator_session_logger.py (+ ghi atomic)
│       ├── hardware/                      # THUẦN STDLIB
│       │   ├── __init__.py
│       │   └── es_vs_01.py                # Di chuyển từ root es_vs_01.py
│       ├── features/                      # Trích xuất đặc trưng chuyến (numpy/scipy)
│       │   ├── __init__.py
│       │   ├── schema.py                  # Dataclasses: TripFeature, AnomalyEvent, HealthSummary
│       │   └── extractor.py               # JSON phiên -> TripFeature (lọc phase == "run", tính năng lượng dòng, tốc độ, nhiệt...)
│       ├── store/                         # Lưu trữ SQLite (data/pdm.db)
│       │   ├── __init__.py
│       │   ├── migrations.py              # Tạo & nâng cấp schema SQLite
│       │   └── sqlite_store.py            # CRUD, ingest checkpoint, query features/anomalies/health
│       ├── anomaly/                       # Engine phát hiện bất thường
│       │   ├── __init__.py
│       │   ├── base.py                    # Interface BaseDetector (mở cho thống kê & ML/scikit-learn)
│       │   ├── baseline.py                # Tính & cập nhật baseline theo (car, route) và mount_epoch
│       │   ├── rules.py                   # Detector tầng 1: quy tắc vật lý & cờ board điều khiển
│       │   ├── statistical.py             # Detector tầng 2: Median/MAD (Modified Z-score) theo chế độ chạy
│       │   ├── drift.py                   # Detector tầng 3: xu hướng EWMA/CUSUM theo ngày & so sánh chéo car1/car2
│       │   └── engine.py                  # Điều phối pipeline chấm điểm chuyến + tổng hợp sức khỏe ngày
│       └── api/                           # Tầng dịch vụ trung lập (chờ RnD chọn adapter)
│           ├── __init__.py
│           ├── service.py                 # Query service trả JSON DTO chuẩn
│           └── cli.py                     # CLI: elevator-pdm ingest / analyze / status / export-json
├── tests/
│   ├── test_elevator_session_logger.py    # Toàn bộ 19 unit & replay tests hiện có
│   ├── test_feature_extractor.py          # Test trích xuất đặc trưng & xử lý phase
│   ├── test_sqlite_store.py               # Test ingest tăng dần, idempotent, khóa (car, run_number)
│   └── test_anomaly_engine.py             # Test rule, baseline epoch, dữ liệu bất thường tổng hợp
├── fixtures/                              # Giữ nguyên 2 file .jsonl replay chuẩn
├── deploy/
│   ├── elevator-logger.service            # Giữ nguyên, tương thích 100%
│   ├── elevator-pdm.service               # Oneshot service chạy `elevator-pdm run`
│   └── elevator-pdm.timer                 # Systemd timer kích hoạt mỗi 2–5 phút
├── docs/
│   ├── pdm-roadmap.md                     # Tài liệu này
│   ├── elevator-session-vibration-plan.md # Chuyển từ root vào docs/
│   ├── es-vs-01-assessment.md             # Chuyển từ root vào docs/
│   ├── Address_Elevator.md                # Chuyển từ root vào docs/
│   └── MGX75_MANUAL.md                    # Chuyển từ root vào docs/
└── data/                                  # (gitignored)
    ├── sessions/car1 & car2/              # Dữ liệu JSON thô không đổi
    └── pdm.db                             # SQLite Feature, Baseline & Anomaly Store
```

### Bảo toàn tương thích ngược trong `pyproject.toml`
- **Dependencies tách nhóm rõ ràng:**
  - `dependencies = []` (cài mặc định chỉ có collector thuần stdlib).
  - `[project.optional-dependencies]`:
    - `pdm = ["numpy>=1.26", "scipy>=1.11"]`
    - `ml = ["scikit-learn>=1.4"]` *(chỉ cài khi cần khảo sát Isolation Forest / LOF)*.
- **Giữ nguyên các script cũ và bổ sung script mới:**
  - `es-vs-01 = "elevator_pdm.hardware.es_vs_01:main"`
  - `es-vs-01-ws = "elevator_pdm.collector.es_vs_01_ws:main"`
  - `elevator-logger = "elevator_pdm.collector.session_logger:main"`
  - `elevator-pdm = "elevator_pdm.api.cli:main"`

---

## 6. Thiết kế Chi tiết các Thành phần Lõi

### 6.1 Lược đồ SQLite (`data/pdm.db`)

```mermaid
erDiagram
    SENSOR_MOUNT_EPOCHS {
        text epoch_id PK
        int car
        text sensor_sn
        text valid_from_local
        text location
        text axis_orientation
        text notes
    }

    TRIP_FEATURES {
        text session_key PK
        int car
        text session_id
        int run_number
        text source_file
        int start_ms
        int end_ms
        real duration_s
        text direction
        int floor_from
        int floor_to
        int floors_traveled
        int height_delta_cm
        int traffic_flags
        int incomplete
        int is_baseline_eligible
        text sensor_epoch_id FK
        int n_ctrl_run
        real speed_max
        real speed_p90
        real current_max_abs
        real current_mean_abs
        real current_rms_proxy
        real voltage_max
        real temp_mean
        real temp_max
        int n_vib_run
        real vib_v_max
        real vib_a_max
        real vib_p_max
        real start_uncertainty_s
        real stop_uncertainty_s
        int passenger_count_ext
    }

    BASELINES {
        text baseline_key PK
        text channel
        int car
        text regime_key
        text sensor_epoch_id
        text metric_name
        int sample_count
        real median
        real mad
        real p95
        real p99
        text updated_at
    }

    ANOMALIES {
        int id PK
        text session_key FK
        int car
        text detected_at
        text detector_name
        text channel
        text severity
        real score
        text metric_name
        real observed_value
        real expected_value
        text message
        text context_json
    }

    DAILY_HEALTH {
        text day_car_key PK
        text day_local
        int car
        int total_trips
        int clean_trips
        int maintenance_trips
        int fault_trips
        int anomaly_warn_count
        int anomaly_crit_count
        real health_score
        real temp_mean
        real current_drift_z
        real duration_drift_z
        real vib_drift_z
        text summary_json
    }

    SENSOR_MOUNT_EPOCHS ||--o{ TRIP_FEATURES : "gắn nhãn mốc"
    TRIP_FEATURES ||--o{ ANOMALIES : "sinh cảnh báo"
```

- **Chống đọc trùng (Idempotent Ingest):** `session_key = f"car{car}/{filename}"`. Mỗi chu kỳ quét chỉ đọc file chưa tồn tại trong `TRIP_FEATURES`.
- **Sẵn sàng join `face_recog_app`:** Index trên `(car, run_number)` và cột mở rộng `passenger_count_ext` (mặc định `NULL`).

### 6.2 Bộ Trích xuất Đặc trưng (`features/extractor.py`)
Mỗi file JSON phiên được nén thành 1 bản ghi `TripFeature` gồm 4 nhóm:
1. **Động học & Hành trình:** `direction`, `floor_from`, `floor_to`, `floors_traveled = abs(floor_to - floor_from)`, `height_delta_cm`, `duration_s`, `speed_max`, tỷ lệ mẫu `leveling == True`, `start_uncertainty_s`, `stop_uncertainty_s`.
2. **Điện & Tải máy kéo (`8481`/`8482`):** `current_max_abs`, `current_mean_abs`, `current_rms_proxy` (tính trên các mẫu `running == True`), `current_signed_mean` (phân biệt kéo motor vs hãm tái sinh), `voltage_max`, tỷ số `current_max_abs / max(1, speed_max)` (proxy tải trọng / ma sát).
3. **Nhiệt độ máy kéo (Car 1):** `temp_mean`, `temp_max`, `temp_delta_in_trip`; kết hợp ở tầng ngày/giờ với **mật độ chuyến (`trips_per_hour`)** để tách tăng nhiệt do chạy nhiều khỏi tăng nhiệt bất thường do phanh kéo/quạt hỏng.
4. **Rung tổng ES-VS-01 (Car 1 — chỉ lọc `phase == "run"`):** `n_vib_run`, `vib_v_max`, `vib_v_p90`, `vib_a_max`, `vib_a_p90`, `vib_p_max`, và tỷ lệ mẫu rung khác 0 (`vib_nonzero_ratio` — rất hữu ích khi tín hiệu đang gần sàn deadband).

> **Điều kiện `is_baseline_eligible = 1`:** Chỉ những phiên thỏa `incomplete == 0`, `direction in ("up", "down")`, `floors_traveled >= 1`, `n_ctrl_run >= 2`, và `(traffic_flags & (MAINTENANCE | FAULT | FIRE | OVERLOAD | REGISTER_GAP)) == 0`.

### 6.3 Kiến trúc Engine Phát hiện Bất thường (`anomaly/`)

Áp dụng kiến trúc **3 tầng cộng hợp** chạy qua chung interface `BaseDetector`:

```python
class BaseDetector(Protocol):
    name: str
    channel: str  # "controller" | "thermal" | "vibration" | "multivariate"
    def evaluate_trip(self, trip: TripFeature, ctx: EvaluationContext) -> list[AnomalyEvent]: ...
    def evaluate_daily(self, day_stats: DailyStats, ctx: EvaluationContext) -> list[AnomalyEvent]: ...
```

- **Tầng 1 — Quy tắc vật lý & Board điều khiển (`rules.py`):**
  - Bắt ngay `FAULT` (`1<<10`), `OVERLOAD` (`1<<14`), `FIRE` (`1<<11`), lỗi bất thường chiều cao/tầng (`floors_traveled == 0` mà thời lượng dài, hoặc hướng `up` nhưng `height_delta_cm < 0`).
  - Ngưỡng cứng an toàn nhiệt độ (`temp_max >= T_WARN` / `T_CRIT`, cấu hình trong `config/sensors.json`) và rung tổng chuẩn ISO 20816 (`vib_v_max >= V_WARN` / `V_CRIT`).
  - Kiểm tra `run_counter_delta > 1` (báo mất dữ liệu/gián đoạn kết nối).
- **Tầng 2 — Thống kê bền vững theo chế độ chạy (`statistical.py`):**
  - Nhóm chế độ (*regime*): ưu tiên theo tuyến chính xác `(car, direction, floor_from, floor_to)` nếu đủ mẫu (`>= 20` phiên sạch), fallback về `(car, direction, floors_traveled)` cho các tuyến hiếm.
  - Dùng **Modified Z-score** (bền vững trước outlier và phân phối lệch):
    $$z = \frac{0.6745 \cdot (x - \text{median})}{\max(\text{MAD}, \varepsilon)}$$
  - Áp dụng cho: `duration_s` (có bù `start_uncertainty_s` / `stop_uncertainty_s` để tránh báo giả do nhịp `iot_core` thưa), `current_max_abs`, `current_mean_abs`, `speed_max`, và (riêng theo `sensor_epoch_id`) `temp_mean`, `vib_a_max`, `vib_v_max`.
  - **Chống báo động giả:** Phân mức `INFO` / `WARNING` / `CRITICAL`; chỉ nâng lên `WARNING` khi bất thường lặp lại hoặc vượt ngưỡng mạnh kèm độ bất định thấp (`start_uncertainty_s < 6s`).
- **Tầng 3 — Theo dõi trôi xu hướng & So sánh chéo (`drift.py`):**
  - **EWMA / CUSUM theo ngày** trên phần dư chuẩn hóa (residual so với baseline tuyến): phát hiện suy giảm âm ỉ (ví dụ dòng trung bình tăng đều `+1%`/tuần hoặc nhiệt độ nền tăng `+3 °C` ở cùng mật độ chuyến).
  - **So sánh chéo Car 1 vs Car 2:** Theo dõi tỷ số tương đối `(curr_car1 / curr_car2)` và hiệu thời gian chạy theo ngày; nếu một cabin xấu đi trong khi cabin kia giữ nguyên → tách được lỗi cơ khí khỏi ảnh hưởng nhiệt độ thời tiết / nguồn điện toà nhà.
- **Lớp mở rộng ML (Khảo sát ở Phase 3+):**
  - Khi tích lũy đủ dữ liệu sạch (≥ 30 ngày) và có `scikit-learn` (`uv sync --extra ml`), có thể thêm `IsolationForestDetector` thực thi cùng `BaseDetector` trên vector đa biến (`duration_s`, `current_mean_abs`, `current_max_abs`, `speed_max`, `temp_mean`, `vib_a_max`) để bắt bất thường tương quan phi tuyến mà thống kê đơn biến bỏ sót, và so sánh A/B với Tầng 2.

### 6.4 Hợp đồng tích hợp cho Team RnD (`api/service.py`)

Dù team RnD chọn phương thức giao vận nào, lõi `api/service.py` cung cấp sẵn 4 hàm truy vấn trả JSON chuẩn:
1. `get_system_status()` → trạng thái ingest mới nhất, số phiên theo cabin, `mount_epoch` hiện hành, `health_score` mới nhất của Car 1 & Car 2.
2. `list_anomalies(car, since_ms, min_severity, limit)` → danh sách sự kiện bất thường kèm ngữ cảnh và giá trị kỳ vọng.
3. `get_daily_health(car, days=14)` → chuỗi sức khỏe & chỉ số trôi theo ngày để vẽ biểu đồ trên dashboard.
4. `get_trip_detail(session_key)` → chi tiết đặc trưng chuyến + danh sách bất thường liên quan.

**3 phương án adapter đề xuất team RnD lựa chọn:**
- **Phương án A (Nhẹ nhất):** Gọi lệnh CLI `elevator-pdm export-json ...` hoặc đọc trực tiếp `data/pdm.db` (SQLite read-only).
- **Phương án B (Phổ biến nhất cho Dashboard LAN):** Chạy thêm service HTTP JSON chỉ-đọc siêu nhẹ (FastAPI/stdlib `http.server` trên cổng nội bộ, ~15–25 MB RAM) cung cấp 4 endpoint tương ứng.
- **Phương án C (Event-driven):** Đẩy chủ động các sự kiện `WARNING`/`CRITICAL` qua HTTP Webhook hoặc Socket.IO về backend hiện có ngay sau mỗi lần quét.

---

## 7. Kế hoạch Triển khai theo Giai đoạn

| Giai đoạn | Nội dung công việc chính | Đầu ra (Deliverables) | Tiêu chí nghiệm thu |
|---|---|---|---|
| **Phase 0: Chốt thiết kế & Xác minh hiện trường** *(hiện tại)* | - Team RnD duyệt tài liệu `docs/pdm-roadmap.md`.<br>- Xác minh scale `8481`/`8482` và nguyên nhân dòng Car 1 cao gấp ~1.8× Car 2.<br>- Chốt phương án adapter tích hợp (A/B/C) và lịch dời `VS01`. | - Biên bản/xác nhận thông số trong `config/sensors.json`.<br>- Quyết định giao thức tích hợp từ RnD. | Chốt đủ 3 đầu mục RnD ở mục 8 bên dưới. |
| **Phase 1: Chuẩn hóa cấu trúc & SQLite Feature Store** | - Di chuyển code vào `src/elevator_pdm/`, chuyển tài liệu vào `docs/`, thêm ghi atomic cho `session_logger.py`.<br>- Cập nhật `pyproject.toml`, `AGENTS.md`, skills.<br>- Xây `features/extractor.py` + `store/sqlite_store.py` + `config/sensors.json`. | - Package `src/elevator_pdm/` hoàn chỉnh.<br>- Lệnh `elevator-pdm ingest` nạp được toàn bộ `7.600+` phiên thực vào `data/pdm.db`. | - 19/19 test cũ + unit test mới pass.<br>- `elevator-logger` & systemd unit chạy không lỗi.<br>- Ingest toàn bộ lịch sử chạy < 15 giây, chạy lại idempotent (0 bản ghi trùng). |
| **Phase 2: Anomaly Detection Engine Mức 1 & Backtest** | - Xây `baseline.py`, `rules.py`, `statistical.py`, `drift.py`, `engine.py`.<br>- Chạy backtest trên toàn bộ dữ liệu thực tế từ `18/11` đến thời điểm chạy. | - Lệnh `elevator-pdm analyze` và `daily_health` trong `data/pdm.db`.<br>- Báo cáo backtest kiểm chứng trên dữ liệu thực (bắt đúng phiên `FAULT`, `FIRE`, các đỉnh dòng bất thường mà không báo giả trên phiên bình thường). | - Tỷ lệ false positive trên tập phiên sạch < 1–2%.<br>- Toàn bộ test tổng hợp (synthetic fault injection: kéo dài thời gian, tăng dòng +30%, tăng nhiệt +10 °C, đổi `mount_epoch`) pass 100%. |
| **Phase 3: Tích hợp RnD & Vận hành nền** | - Triển khai adapter theo lựa chọn của RnD (CLI/HTTP/Webhook).<br>- Cài đặt `deploy/elevator-pdm.timer` (chạy mỗi 2–5 phút).<br>- Khảo sát thực nghiệm thêm `scikit-learn` (Isolation Forest) nếu Tầng 2–3 còn điểm mù đa biến. | - Service chạy nền ổn định trên Orange Pi.<br>- Báo cáo so sánh thống kê vs ML (nếu bật khảo sát `ml`). | - Vận hành liên tục 7 ngày không lỗi, RAM đỉnh < 100 MB, không ảnh hưởng `elevator-logger`. |
| **Phase 4: Mở rộng PdM Mức 2** *(khi có phần cứng/dữ liệu mới)* | - Cập nhật `mount_epoch` mới khi dời `VS01` lên thân máy kéo.<br>- Hỗ trợ khối lỗi biến tần `0x3000+` khi `iot_core` bổ sung.<br>- Tích hợp join `face_recog_app` (`run_number`) và kênh accelerometer thô (ADXL355) cho phân tích phổ ổ bi. | - Baseline `mount_epoch` mới sạch.<br>- Module xử lý phổ rung / đánh giá tải trọng theo hành khách. | Phát hiện xu hướng suy giảm cơ khí với độ tin cậy cao, có vòng phản hồi đối chiếu nhật ký bảo trì thật. |

---

## 8. Danh sách Đầu mục cần Team RnD Phản hồi để Chốt

1. **Giao thức tích hợp đầu ra (Mục 6.4):** Team RnD chọn phương án **A** (CLI JSON / đọc SQLite), **B** (Read-only HTTP JSON API), hay **C** (Webhook/Socket.IO)? Nếu chọn B hoặc C, cần định nghĩa định dạng payload/port ưu tiên.
2. **Xác minh thanh ghi dòng/áp (`8481`/`8482`) & chênh lệch Car 1 vs Car 2 (Mục 2.3):** Xác nhận hệ số quy đổi đơn vị thực tế của `8481`, `8482` và lý do `8481` của Car 1 lớn hơn Car 2 ~1.8× trên cùng tuyến tầng.
3. **Kế hoạch phần cứng (`iot_core` & `VS01`):**
   - `iot_core` có kế hoạch mở thêm khối thanh ghi lỗi biến tần `0x3000+` (`12288/12290`) trong ngắn hạn không?
   - Thời điểm dự kiến dời `VS01` từ hộp đầu nối sang thân máy kéo Car 1 (và có dự kiến gắn thêm cảm biến cho Car 2 hoặc accelerometer thô Mức 2 không)?
4. **Quy trình xác nhận cảnh báo (Feedback loop):** Khi hệ thống ghi nhận bất thường `WARNING`/`CRITICAL`, kỹ thuật viên có kênh ghi lại kết quả kiểm tra thực tế (đúng lỗi / báo giả / đang bảo trì) để hiệu chỉnh ngưỡng không?
