# Kiến trúc & Kế hoạch Phát triển Hệ thống Predictive Maintenance (PdM) Máy kéo Thang máy

> **Phiên bản:** 1.0 (Living Document — Hiện trạng Pilot 14 ngày & Lộ trình Phase 4)  
> **Ngày cập nhật:** 2026-12-01 *(bản thảo v0.1 ban đầu: 2026-11-25)*  
> **Phạm vi:** Dự án `vibration` trên Orange Pi (`aarch64`, 8 cores, 3.8 GiB RAM, ~1.4 GiB khả dụng, 33 GiB ổ đĩa trống)  
> **Tài liệu liên quan:** `elevator-session-vibration-plan.md`, `es-vs-01-assessment.md`, `Address_Elevator.md`, `MGX75_MANUAL.md` *(tham chiếu lịch sử — máy kéo thực tế là Fuji `FJ01-B`)*  
> **Ảnh báo cáo Pilot trực quan:** [`docs/report_images/01_architecture_pilot_overview.png`](report_images/01_architecture_pilot_overview.png), [`02_operational_dashboard_14d.png`](report_images/02_operational_dashboard_14d.png), [`03_sensor_optimization_feedback_loop.png`](report_images/03_sensor_optimization_feedback_loop.png) *(tự cập nhật bằng `.venv/bin/python scripts/generate_report_images.py`)*

---

## 1. Mục tiêu & Tóm tắt 9 Quyết định Kiến trúc đã triển khai

Mục tiêu của dự án là nâng cấp hệ thống thu thập dữ liệu hiện tại (`elevator-logger`) thành **module phát hiện bất thường và theo dõi sức khỏe máy kéo thang máy (Predictive Maintenance)** dựa trên 3 nguồn tín hiệu sẵn có: **cảm biến rung/nhiệt ES-VS-01**, **dữ liệu di chuyển**, và **trạng thái board điều khiển SmartCabin**.

| # | Hạng mục thiết kế | Quyết định & Trạng thái hiện thực |
|---|---|---|
| 1 | **Mô hình vận hành** | Tách tiến trình độc lập khỏi `elevator-logger`; **đã triển khai** `deploy/elevator-pdm.timer` quét tăng dần mỗi **3 phút** (`Nice=10`, `MemoryMax=256M`, khóa `data/.pdm.lock`) kết hợp tổng hợp **xu hướng & Health Score theo ngày**. |
| 2 | **Nơi chạy & Thư viện** | Chạy trực tiếp trên Orange Pi. Lớp `collector` & `hardware` giữ **thuần Python stdlib** (`dependencies = []`); lớp phân tích hỗ trợ optional `[pdm]` (`numpy`/`scipy`) và `[ml]` (`scikit-learn` Isolation Forest). |
| 3 | **Đầu ra & Tích hợp** | Lưu trung tâm tại **SQLite (`data/pdm.db`, WAL mode, schema v2)** + cung cấp sẵn `PdmService` DTO JSON, CLI `elevator-pdm` và Read-only HTTP JSON API (`elevator-pdm serve`). |
| 4 | **Cấu trúc thư mục** | **Đã chuẩn hóa hoàn chỉnh** sang `src/elevator_pdm/` (`collector`, `hardware`, `features`, `store`, `anomaly`, `api`) + `scripts/` + `tests/` (40 tests) + `docs/`, bảo toàn 100% lệnh CLI cũ và `elevator-logger.service`. |
| 5 | **Baseline & Mốc cảm biến** | Tách độc lập **Baseline Controller** và **Baseline Cảm biến theo `sensor_epoch_id`** (`config/sensors.json`), hỗ trợ tự động đối chiếu lại epoch (`reconcile_mount_epochs`). Tự loại `MAINTENANCE`, `FIRE`, `FAULT`, `OVERLOAD`, `REGISTER_GAP`, `incomplete` khỏi tập học chuẩn. |
| 6 | **Giao thức tích hợp ngoài** | Đã dựng sẵn **Phương án A** (CLI JSON / SQLite read-only) và **Phương án B** (Read-only HTTP JSON API); chờ team RnD chốt phương án nối vào dashboard/hệ thống chung. |
| 7 | **Phạm vi nguồn dữ liệu** | Tự chủ hoàn toàn trên dữ liệu project `vibration`. Giữ sẵn index `(car, run_number)` và cột `passenger_count_ext` trong SQLite để join với `face_recog_app` (`db/traffic.db`) ở Phase 4. |
| 8 | **Lưu trữ dài hạn** | Giữ nguyên cấu trúc phẳng `data/sessions/car<N>/`; đã bổ sung **ghi atomic** (`.tmp_*.json` + `fsync` + `os.replace`) và lệnh nén lưu trữ theo mốc thời gian (`elevator-pdm archive`, mặc định dry-run). |
| 9 | **Vòng lặp kiểm chứng & Báo cáo** | Đã triển khai `elevator-pdm feedback` (bảng `anomaly_feedback`) và script xuất bộ 3 ảnh báo cáo Pilot (`scripts/generate_report_images.py`). Ưu tiên ngay: vận hành **Maintenance Feedback Loop** với đội bảo trì. |

---

## 2. Hiện trạng Thiết bị & Kiểm toán Dữ liệu Thực tế (18/11 – 01/12/2026)

### 2.1 Bối cảnh phần cứng
- **Máy kéo (xác nhận 2026-11-27 từ ảnh nhãn máy thực tế):** **FUJI ML ELEVATOR SDN.BHD — `FJ01-B`** (PM Gearless, Made in Malaysia, `2022.04`, dùng chung cho cả Car 1 & Car 2 — *đính chính thông tin cũ tưởng là Montanari MGX75*):
  - Thông số nhãn: `15.9 kW`, `380 V`, **`In = 37 A`**, `795 N·m`, `30 cực`, `47.8 Hz`, `191 rpm`, puly `Ø400 mm`, cáp `6×Ø10 mm`, treo `2:1`, tải `1150 kg`, tốc độ định mức `2.0 m/s`, khối lượng `390 kg`, quán tính `12 kg·m²`.
  - Ở tốc độ khai thác thực tế `~1.506 m/s`: trục puly quay **`1X ≈ 2.40 Hz`** (~144 rpm), tần số điện từ stator (15 đôi cực) là **`36 Hz`** (hài `72 Hz`). *(Chờ bổ sung tài liệu kỹ thuật chi tiết của Fuji `FJ01-B`.)*
- **Cảm biến rung ES-VS-01 (`VS01`, slave 3, gắn Car 1):**
  - Xuất giá trị tổng hợp vô hướng (không có waveform/FFT), dải tần `10–5000 Hz`, phân giải `0.1 mm/s` / `0.1 m/s²` / `0.1 °C`, chu kỳ cập nhật nội bộ `~1118 ms`, có deadband ở biên độ thấp.
  - **Vị trí lắp đặt:** Đã dời từ hộp đầu nối điện (`car1_vs01_junction_box_v1`) sang **cổ trụ gang đúc gối ổ bi trung tâm (phía encoder / NDE)** bằng đế nam châm từ `2026-11-27T15:00:00` (`car1_vs01_nde_bearing_hub_v2`).
- **Board điều khiển SmartCabin (`sn=2026010900100098`):** Gộp 2 cabin (`car 1`, `car 2`), đẩy delta qua `iot_core` (`~0.9–1.0 s`/mẫu khi chạy, tối đa `~4.7 s`, im lặng khi đứng yên). Khối lỗi biến tần `0x3000+` (`12288/12290`) hiện **chưa được `iot_core` publish** (`null`).

### 2.2 Số liệu định lượng 14 ngày vận hành thực tế (`2026-11-18` → `2026-12-01`)

| Chỉ số | Car 1 (có VS01) | Car 2 (chỉ controller) | Ghi chú kỹ thuật |
|---|---|---|---|
| Tổng số phiên đã ghi (14 ngày) | `7.689` | `6.162` | Tổng **13.851 chuyến**; ngày cao điểm `~1.586` chuyến/2 cabin, cuối tuần CN `~107–191` chuyến |
| Phiên sạch (`is_baseline_eligible=1`) | `7.332` (`95.4%`) | `6.105` (`99.1%`) | Tự động loại `incomplete`, `MAINTENANCE`, `FAULT`, `FIRE`, `OVERLOAD`, `REGISTER_GAP` |
| Phiên `MAINTENANCE` (bảo trì thật) | `345` (`21/11–24/11`) | `37` (`18/11–23/11`) | Tách sạch khỏi tập baseline (`23/11` riêng Car 1 có 289 chuyến bảo trì) |
| Phiên `FAULT` / `FIRE` | `0` FAULT / `1` FIRE (`22/11`) | `1` FAULT (`18/11`) / `1` FIRE (`22/11`) | `18/11` FAULT kéo Health Score Car 2 xuống `83.1`; `22/11` là diễn tập chế độ cháy cả 2 cabin |
| Dòng điện sạch chiều **Lên (`up`)** (`8481` raw) | p50=`185`, p95=`228`, p99=`241`, max=`423` | p50=`108`, p95=`159`, p99=`248`, max=`396` | Đã hiệu chuẩn rush-hour current gating (`current_max_warn_raw=380`, `current_mean_warn_raw=240`) |
| Dòng điện sạch chiều **Xuống (`down`)** (`8481` raw) | p50=`232`, p95=`277`, p99=`291`, max=`400` | p50=`142`, p95=`181`, p99=`238`, max=`502` | **Car 1 vẫn cao gấp ~1.7× Car 2 trên cùng tuyến tầng** (cần RnD kiểm tra!) |
| Tuyến mẫu `1 -> 8` (`up`) | `curr_med=210` (p95=`243`), `dur_med=27.5 s` | `curr_med=124` (p95=`139`), `dur_med=27.5 s` | Khẳng định phải xây baseline riêng theo `(car, direction, floor_from, floor_to)` (`972` tuyến nền) |
| Tuyến mẫu `8 -> 1` (`down`) | `curr_med=255` (p95=`281`), `dur_med=27.2 s` | `curr_med=158` (p95=`181`), `dur_med=27.6 s` | Thời gian chuyến rất ổn định sau khi tách chuẩn các chuyến đảo chiều nhanh (*fast-reversal*) |
| Rung VS01 — **Epoch v1** *(hộp đầu nối, `5.329` chuyến)* | `v_avg=0.41` (p95=`0.7`), `a_avg=0.58 m/s²` | Không có cảm biến | Nhiễu cộng hưởng vỏ kim loại; tách riêng bằng `car1_vs01_junction_box_v1` |
| Rung VS01 — **Epoch v2** *(gối ổ bi NDE, `1.913` chuyến)* | `v_avg=0.07` (p95=`0.2`), `a_avg=0.22 m/s²` | Không có cảm biến | **Giảm 5.7× (`-83%`) nhiễu vận tốc vỏ & `-62%` gia tốc**; 0 báo giả khi chuyển mốc |
| Nhiệt độ VS01 (Car 1) | v1 TB `39.7 °C` → v2 TB `41.8 °C` (`35.2–46.6 °C`) | Không có cảm biến | Đo trực tiếp thân gang gối ổ bi cao hơn vỏ ~2 °C, vẫn an toàn sâu dưới ngưỡng `65 °C` |
| Cảnh báo tinh lọc (14 ngày) | `4 CRIT` / `17 WARN` | `2 CRIT` / `20 WARN` | Tổng `43` cảnh báo quan trọng (`0.31%` tổng chuyến); hiện `0/43` đã gắn feedback bảo trì |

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

## 5. Cấu trúc Thư mục Hiện tại (`src/elevator_pdm/`)

```text
vibration/
├── pyproject.toml                         # Khai báo src-layout, deps core=[] và optional [pdm], [ml]
├── uv.lock
├── AGENTS.md                              # Project Rules
├── README.md                              # Tổng quan dự án, ảnh kết quả Pilot, cài đặt & chạy nhanh
├── config/
│   └── sensors.json                       # Thông số Fuji FJ01-B, mount_epoch VS01 (v1/v2), ngưỡng cảnh báo
├── src/
│   └── elevator_pdm/
│       ├── __init__.py
│       ├── collector/                     # THUẦN STDLIB — không import numpy/scipy
│       │   ├── __init__.py
│       │   ├── socketio_client.py         # WebSocket + Engine.IO v4 + Socket.IO v5
│       │   ├── es_vs_01_ws.py             # Giải mã thanh ghi ES-VS-01 & CLI `es-vs-01-ws`
│       │   └── session_logger.py          # Cắt phiên (hỗ trợ fast-reversal), ghi JSON atomic + index.csv
│       ├── hardware/                      # THUẦN STDLIB
│       │   ├── __init__.py
│       │   └── es_vs_01.py                # Đọc/cấu hình trực tiếp RS485 Modbus RTU (`es-vs-01`)
│       ├── features/                      # Trích xuất đặc trưng chuyến
│       │   ├── __init__.py
│       │   ├── schema.py                  # Dataclasses: TripFeature, AnomalyEvent, HealthSummary
│       │   └── extractor.py               # JSON phiên -> TripFeature (lọc phase == "run", tính năng lượng dòng, tốc độ, nhiệt...)
│       ├── store/                         # Lưu trữ SQLite (data/pdm.db, WAL mode, schema v2)
│       │   ├── __init__.py
│       │   ├── migrations.py              # Tạo & nâng cấp schema SQLite (gồm bảng anomaly_feedback)
│       │   ├── sqlite_store.py            # CRUD, ingest checkpoint, reconcile_mount_epochs, process_lock
│       │   └── archive.py                 # Nén lưu trữ dữ liệu JSON cũ đã ingest (mặc định dry-run)
│       ├── anomaly/                       # Engine phát hiện bất thường 3 tầng + ML
│       │   ├── __init__.py
│       │   ├── base.py                    # Interface BaseDetector (mở cho thống kê & ML)
│       │   ├── baseline.py                # Tính & cập nhật baseline theo (car, route) và sensor_epoch_id
│       │   ├── rules.py                   # Detector tầng 1: quy tắc vật lý & cờ board điều khiển
│       │   ├── statistical.py             # Detector tầng 2: Median/MAD + rush-hour current gating
│       │   ├── drift.py                   # Detector tầng 3: xu hướng EWMA theo ngày & so sánh chéo car1/car2
│       │   ├── ml_detector.py             # Khảo sát A/B Isolation Forest ML (`benchmark-ml`)
│       │   └── engine.py                  # Điều phối pipeline chấm điểm chuyến + tổng hợp sức khỏe ngày
│       └── api/                           # Tầng dịch vụ trung lập
│           ├── __init__.py
│           ├── service.py                 # Query service trả JSON DTO chuẩn (status/anomalies/health/trip/feedback)
│           ├── http_server.py             # Read-only HTTP JSON API siêu nhẹ (`elevator-pdm serve`)
│           └── cli.py                     # CLI: elevator-pdm run/ingest/analyze/status/health/anomalies/feedback/archive/benchmark-ml/serve
├── scripts/
│   └── generate_report_images.py          # Sinh tự động bộ 3 ảnh PNG 3200×1800px báo cáo Pilot từ data/pdm.db
├── tests/                                 # 40 tests (toàn bộ pass)
│   ├── test_elevator_session_logger.py    # Unit & replay tests (gồm fast-reversal & rollover)
│   ├── test_feature_extractor.py          # Test trích xuất đặc trưng, phase & mount_epoch
│   ├── test_sqlite_store.py               # Test ingest tăng dần, idempotent, reconcile_mount_epochs
│   ├── test_anomaly_engine.py             # Test rules, MAD, rush-hour current gating, drift, fault injection
│   └── test_phase3_ops_and_ml.py          # Test feedback, archive, lock, HTTP API, CLI & Isolation Forest ML
├── fixtures/                              # 2 file .jsonl replay chuẩn thực tế
├── deploy/
│   ├── elevator-logger.service            # Systemd service thu thập live 24/7
│   ├── elevator-pdm.service               # Oneshot service chạy `elevator-pdm run`
│   └── elevator-pdm.timer                 # Systemd timer kích hoạt mỗi 3 phút
├── docs/
│   ├── pdm-roadmap.md                     # Tài liệu này (Living Document v1.0)
│   ├── elevator-session-vibration-plan.md # Đặc tả cắt phiên & nhật ký vị trí cảm biến (§8.1)
│   ├── es-vs-01-assessment.md             # Đánh giá cảm biến ES-VS-01
│   ├── Address_Elevator.md                # Bảng thanh ghi biến tần INVT
│   ├── MGX75_MANUAL.md                    # (Tham chiếu lịch sử — máy thực tế là Fuji FJ01-B)
│   └── report_images/                     # Bộ 3 ảnh PNG báo cáo Pilot (16:9, 3200×1800px)
└── data/                                  # (gitignored)
    ├── sessions/car1 & car2/              # Dữ liệu JSON thô bất biến (chỉ đọc đối với PdM)
    ├── archives/                          # Bản nén dữ liệu phiên cũ (tạo khi chạy archive)
    └── pdm.db                             # SQLite Feature, Baseline, Anomaly & Feedback Store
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

    ANOMALY_FEEDBACK {
        int id PK
        int anomaly_id FK
        text label
        text note
        text created_at
    }

    SENSOR_MOUNT_EPOCHS ||--o{ TRIP_FEATURES : "gắn nhãn mốc"
    TRIP_FEATURES ||--o{ ANOMALIES : "sinh cảnh báo"
    ANOMALIES ||--o{ ANOMALY_FEEDBACK : "xác nhận bảo trì"
```

- **Chống đọc trùng (Idempotent Ingest) & Đồng bộ Epoch:** `session_key = f"car{car}/{filename}"`. Mỗi chu kỳ quét chỉ đọc file chưa có trong `TRIP_FEATURES`, đồng thời tự động chạy `reconcile_mount_epochs()` để cập nhật lại `sensor_epoch_id` khi `config/sensors.json` bổ sung mốc lắp cảm biến mới.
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
  - **Chống báo động giả (đã hiệu chuẩn 2026-11-30):** Phân mức `INFO` / `WARNING` / `CRITICAL`; chỉ nâng lên `WARNING` khi bất thường vượt ngưỡng mạnh kèm độ bất định thấp (`start_uncertainty_s < 6s`). Riêng dòng điện áp dụng **rush-hour current gating** (kiểm tra đồng thời p99 của tuyến và sàn ngưỡng định mức `current_max_warn_raw=380`, `current_mean_warn_raw=240` theo `Fuji FJ01-B` `In = 37 A`) để không báo giả giờ cao điểm.
- **Tầng 3 — Theo dõi trôi xu hướng & So sánh chéo (`drift.py`):**
  - **EWMA theo ngày** trên phần dư chuẩn hóa (residual so với baseline tuyến): phát hiện suy giảm âm ỉ (ví dụ dòng trung bình tăng đều `+1%`/tuần hoặc nhiệt độ nền tăng `+3 °C` ở cùng mật độ chuyến).
  - **So sánh chéo Car 1 vs Car 2:** Theo dõi tỷ số tương đối `(curr_car1 / curr_car2)` và hiệu thời gian chạy theo ngày; nếu một cabin xấu đi trong khi cabin kia giữ nguyên → tách được lỗi cơ khí khỏi ảnh hưởng nhiệt độ thời tiết / nguồn điện toà nhà.
- **Lớp mở rộng ML (Đã hiện thực khảo sát A/B trong `ml_detector.py`):**
  - `IsolationForestDetector` thực thi cùng `BaseDetector` trên vector đa biến (`duration_s`, `current_mean_abs`, `current_max_abs`, `speed_max`, `temp_mean`, `vib_a_max`), so sánh đối chứng A/B với Tầng 2 qua lệnh `elevator-pdm benchmark-ml` (khi cài `--extra ml`).

### 6.4 Hợp đồng tích hợp cho Team RnD (`api/service.py`)

Lõi `api/service.py` cung cấp các hàm truy vấn trả JSON chuẩn (`get_system_status`, `list_anomalies`, `get_daily_health`, `get_trip_detail`, `record_feedback`, `list_routes`) và đã sẵn sàng 2/3 adapter:
- **Phương án A (Đã sẵn sàng):** Gọi CLI `elevator-pdm status/health/anomalies/trip --json` hoặc đọc trực tiếp `data/pdm.db` (SQLite read-only).
- **Phương án B (Đã sẵn sàng cho Dashboard LAN):** Chạy Read-only HTTP JSON API siêu nhẹ (`elevator-pdm serve --host 127.0.0.1 --port 8765`, thuần stdlib `http.server`).
- **Phương án C (Event-driven — mở rộng khi RnD chốt):** Đẩy chủ động sự kiện `WARNING`/`CRITICAL` qua HTTP Webhook hoặc Socket.IO về backend hiện có ngay sau mỗi lần quét.

---

## 7. Tiến độ & Kế hoạch Triển khai theo Giai đoạn

| Giai đoạn | Trạng thái | Nội dung công việc chính | Kết quả thực tế / Đầu ra |
|---|---|---|---|
| **Phase 0: Chốt thiết kế & Xác minh hiện trường** | **Hoàn thành phần lõi** *(còn mở 2 câu hỏi RnD ở §8)* | - Xác nhận nhãn máy kéo thật **Fuji `FJ01-B`** (`2026-11-27`) và cập nhật `config/sensors.json`.<br>- Dời cảm biến `VS01` sang cổ trụ gối ổ bi NDE (`2026-11-27 15:00`).<br>- Còn mở: xác minh scale `8481`/`8482` (chênh dòng ~1.7× Car 1/Car 2) & chốt giao thức tích hợp ngoài. | - Cấu hình chuẩn `config/sensors.json` với thông số Fuji `FJ01-B` và 2 mốc `mount_epoch`.<br>- Tài liệu kiến trúc sống `docs/pdm-roadmap.md` v1.0. |
| **Phase 1: Chuẩn hóa cấu trúc & SQLite Feature Store** | **Hoàn thành** | - Tái cấu trúc hoàn toàn sang `src/elevator_pdm/`, thêm ghi JSON atomic và tách chuyến đảo chiều nhanh (*fast-reversal*) trong `session_logger.py`.<br>- Xây `features/extractor.py`, `store/sqlite_store.py` (WAL, schema v2, `reconcile_mount_epochs`). | - Package `src/elevator_pdm/` hoàn chỉnh.<br>- Ingest tăng dần idempotent `13.851` chuyến thực tế từ `18/11` vào `data/pdm.db`. |
| **Phase 2: Anomaly Detection Engine Mức 1 & Backtest** | **Hoàn thành** | - Xây `baseline.py`, `rules.py`, `statistical.py` (+ rush-hour current gating), `drift.py`, `engine.py`.<br>- Backtest thực địa 14 ngày + synthetic fault injection tests. | - `972` tuyến baseline, `daily_health` 14 ngày ổn định.<br>- Bắt đúng `FAULT` Car 2 (`18/11`), `OVERLOAD` Car 1 (`25/11`), đỉnh dòng bất thường (`19/11`), và 2 chuyến tháo lắp cảm biến (`27/11`); tỷ lệ cảnh báo toàn hệ thống chỉ `0.31%`. |
| **Phase 3: Tích hợp, Vận hành nền & Báo cáo** | **Hoàn thành** | - Triển khai `deploy/elevator-pdm.{service,timer}` (3 phút/lần, `MemoryMax=256M`), khóa `data/.pdm.lock`.<br>- Xây Read-only HTTP JSON API (`http_server.py`), `archive.py`, `feedback`, `IsolationForestDetector` (`benchmark-ml`) và `scripts/generate_report_images.py`. | - **40/40 unit, replay & ML/ops tests pass**.<br>- Vận hành nền ổn định 14 ngày trên Orange Pi, xuất bộ 3 ảnh PNG báo cáo Pilot (`docs/report_images/`). |
| **Phase 4: Vận hành Feedback Loop & Mở rộng Mức 2** | **Đang triển khai** *(Ưu tiên hiện tại)* | - **Đã xong:** Dời `VS01` lên gối ổ bi NDE (`v2`), giảm `-83%` nhiễu vận tốc vỏ.<br>- **Ưu tiên ngay:** Triển khai **Maintenance Feedback Loop** (`elevator-pdm feedback`) với đội bảo trì để xác nhận `43` cảnh báo hiện có & tinh chỉnh ngưỡng.<br>- **Mở rộng sau:** Hỗ trợ khối lỗi `0x3000+`, join `face_recog_app` (`run_number`), cân nhắc thêm cảm biến cho Car 2 / accelerometer thô (ADXL355). | - Khép kín vòng phản hồi bảo trì (đo Precision/Recall thực tế).<br>- Nền tảng dữ liệu có nhãn phục vụ tối ưu ML và nhân rộng nhiều thang máy. |

---

## 8. Đầu mục Ưu tiên & Danh sách Cần Team RnD Phản hồi

1. **Ưu tiên trước mắt — Quy trình xác nhận cảnh báo (Maintenance Feedback Loop):**
   - Hiện có `43` cảnh báo quan trọng (`6 CRITICAL`, `37 WARNING`) nhưng `0/43` được gắn nhãn thực địa (`TP=0, FP=0`).
   - Đề xuất phối hợp đội bảo trì đối chiếu định kỳ hàng tuần và gắn nhãn qua `elevator-pdm feedback <id> --label true_positive|false_positive --note "..."` để phân biệt lỗi thật với thao tác bảo trì (như 2 đỉnh rung tháo lắp cảm biến lúc `14:58–14:59` ngày `27/11`) và tinh chỉnh ngưỡng.
2. **Giao thức tích hợp đầu ra (Mục 6.4):** Đã triển khai sẵn **Phương án A** (CLI JSON / SQLite read-only) và **Phương án B** (Read-only HTTP JSON API tại `elevator-pdm serve`). Chờ team RnD chọn phương án tích hợp chính thức (hoặc yêu cầu bổ sung Phương án C — Webhook/Socket.IO).
3. **Xác minh thanh ghi dòng/áp (`8481`/`8482`) & chênh lệch Car 1 vs Car 2 (Mục 2.3):** Xác nhận hệ số quy đổi đơn vị thực tế của `8481`, `8482` và lý do `8481` của Car 1 lớn hơn Car 2 ~1.7× trên cùng tuyến tầng dù cùng model máy kéo Fuji `FJ01-B`.
4. **Kế hoạch phần cứng (`iot_core` & cảm biến mở rộng):**
   - *(Đã hoàn tất 2026-11-27)* Dời `VS01` từ hộp đầu nối sang cổ trụ gang gối ổ bi NDE máy kéo Car 1 (`car1_vs01_nde_bearing_hub_v2`).
   - *(Còn mở)* `iot_core` có kế hoạch mở thêm khối thanh ghi lỗi biến tần `0x3000+` (`12288/12290`), và dự án có kế hoạch gắn thêm cảm biến cho Car 2 hoặc accelerometer thô Mức 2 (ADXL355) trong giai đoạn sau không?
