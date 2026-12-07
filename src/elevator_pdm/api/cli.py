#!/usr/bin/env python3
"""CLI quản lý Feature Store, phát hiện bất thường, khảo sát ML và vận hành PdM (`elevator-pdm`).

Ví dụ:
    elevator-pdm run                             # ingest tăng dần + phân tích bất thường
    elevator-pdm analyze --rebuild [--with-ml]   # tính lại toàn bộ baseline, anomalies, daily_health
    elevator-pdm benchmark-ml                    # so sánh A/B Statistical vs Isolation Forest
    elevator-pdm status                          # tổng quan hệ thống & health score mới nhất
    elevator-pdm health --days 14                # sức khỏe từng cabin theo ngày
    elevator-pdm anomalies --min-severity WARNING --limit 20
    elevator-pdm feedback 12 --label true_positive --note "kiểm tra thực tế quá tải"
    elevator-pdm archive --before 2026-11-01     # mô phỏng nén JSON cũ (mặc định dry-run)
    elevator-pdm serve --host 127.0.0.1 --port 8765  # bật HTTP JSON API đọc-chỉ khi cần
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional, Sequence

from elevator_pdm.api.http_server import create_server
from elevator_pdm.api.service import PdmService

DEFAULT_DB = "data/pdm.db"
DEFAULT_SESSIONS = "data/sessions"
DEFAULT_CONFIG = "config/sensors.json"
DEFAULT_ARCHIVES = "data/archives"


def _dump_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _cmd_ingest(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    res = svc.ingest(sessions_dir=args.sessions_dir)
    if args.json:
        _dump_json(res.to_dict())
    else:
        print(
            f"Ingest hoàn tất trong {res.elapsed_s:.2f}s: "
            f"quét={res.scanned_files}, mới={res.inserted}, "
            f"đã có={res.skipped_existing}, lỗi={res.failed}"
        )
        for err in res.errors[:10]:
            print(f"  LỖI: {err}", file=sys.stderr)
    return 0 if res.failed == 0 else 1


def _cmd_analyze(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    res = svc.analyze(rebuild=args.rebuild, with_ml=args.with_ml)
    if args.json:
        _dump_json(res.to_dict())
    else:
        ml_tag = " +ML" if args.with_ml else ""
        print(
            f"Analyze ({res.mode}{ml_tag}) xong trong {res.elapsed_s:.2f}s: "
            f"chấm={res.trips_evaluated}/{res.trips_total} phiên, "
            f"baselines={res.baselines_count}, "
            f"anomalies(trip={res.trip_anomalies}, daily={res.daily_anomalies}) "
            f"[CRIT={res.crit_count}, WARN={res.warn_count}, INFO={res.info_count}], "
            f"daily_health={res.days_computed} ngày-cabin"
        )
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    out = svc.run_cycle(
        sessions_dir=args.sessions_dir,
        rebuild=args.rebuild,
        with_ml=args.with_ml,
    )
    if args.json:
        _dump_json(out)
    else:
        ing = out["ingest"]
        ana = out["analysis"]
        print(
            f"Ingest: mới={ing['inserted']}/{ing['scanned_files']} ({ing['elapsed_s']}s, lỗi={ing['failed']})"
        )
        print(
            f"Analyze ({ana['mode']}): chấm={ana['trips_evaluated']}/{ana['trips_total']}, "
            f"CRIT={ana['crit_count']}, WARN={ana['warn_count']}, INFO={ana['info_count']} ({ana['elapsed_s']}s)"
        )
    return 0 if out["ingest"]["failed"] == 0 else 1


def _cmd_benchmark_ml(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    report = svc.benchmark_ml(contamination=args.contamination)
    if args.json:
        _dump_json(report)
        return 0
    st = report["statistical"]
    ml = report["isolation_forest"]
    cp = report["comparison"]
    print(
        f"Khảo sát A/B trên {report['trips_total']} phiên ({report['clean_trips']} sạch, "
        f"contamination={report['contamination']}):"
    )
    print(
        f"  Tầng 2 (Statistical MAD) : {st['flagged_trips']} phiên ({st['rate_pct']}%) "
        f"trong {st['elapsed_s']}s"
    )
    print(
        f"  ML (Isolation Forest)    : {ml['flagged_trips']} phiên ({ml['rate_pct']}%, "
        f"{ml['models_trained']} models) — fit={ml['fit_elapsed_s']}s, eval={ml['eval_elapsed_s']}s"
    )
    print(
        f"  Giao nhau: cả hai={cp['both_flagged']}, chỉ Statistical={cp['statistical_only']}, "
        f"chỉ ML={cp['ml_only']} (Jaccard={cp['jaccard']})"
    )
    if report["top_ml_only_samples"]:
        print("  Top mẫu chỉ ML bắt được (ứng viên điểm mù đa biến):")
        for item in report["top_ml_only_samples"][:5]:
            print(f"    - [{item['severity']}] {item['session_key']}: {item['message']}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    status = svc.get_system_status()
    if args.json:
        _dump_json(status)
        return 0
    meta = status["meta"]
    ac = status["anomaly_counts"]
    fc = status["feedback_counts"]
    print(
        f"DB: {status['db_path']} (schema v{meta.get('schema_version', '?')}, "
        f"baselines={status['baselines_count']}, "
        f"anomalies: CRIT={ac['CRITICAL']} WARN={ac['WARNING']} INFO={ac['INFO']}, "
        f"feedback: TP={fc['true_positive']} FP={fc['false_positive']})"
    )
    print(
        f"  last_ingest_utc={meta.get('last_ingest_utc', '--')} | "
        f"last_analyze_utc={meta.get('last_analyze_utc', '--')}"
    )
    print(f"Mốc cảm biến ({len(status['sensor_mount_epochs'])}):")
    for ep in status["sensor_mount_epochs"]:
        print(
            f"  - {ep['epoch_id']}: car={ep['car']} sn={ep['sensor_sn']} "
            f"từ {ep['valid_from_local']} ({ep['location']})"
        )
    if not status["cars"]:
        print("Chưa có dữ liệu phiên nào trong DB. Chạy `elevator-pdm ingest` trước.")
        return 0
    for c in status["cars"]:
        lh = c.get("latest_health")
        hs = f"health={lh['health_score']}/100 ({lh['day_local']})" if lh else "health=--"
        print(
            f"Car {c['car']}: tổng={c['total_trips']}, sạch={c['clean_trips']}, "
            f"maint={c['maintenance_trips']}, fault={c['fault_trips']}, fire={c['fire_trips']}, "
            f"{hs}, rn={c['min_run_number']}..{c['max_run_number']}"
        )
    if status["routes"]:
        print("Tuyến sạch (top):")
        for route in status["routes"]:
            dispersion = "--" if route["dispersion_rel"] is None else f"{route['dispersion_rel']:.1%}"
            flag = "PHÂN TÁN" if route["baseline_phan_tan"] else "OK"
            if route["baseline_phan_tan"] is None:
                flag = "chưa đủ baseline"
            print(
                f"  Car {route['car']} {route['floor_from']}->{route['floor_to']} "
                f"sạch/ngày={route['clean_trips_per_active_day']}, MAD/median={dispersion} ({flag})"
            )
    return 0


def _cmd_health(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    rows = svc.get_daily_health(car=args.car, days=args.days)
    if args.json:
        _dump_json(rows)
        return 0
    if not rows:
        print("Chưa có dữ liệu daily_health. Chạy `elevator-pdm analyze` trước.")
        return 0
    for r in rows:
        temp_s = f"{r['temp_mean']:.1f}°C" if r["temp_mean"] is not None else "--"
        cz = f"{r['current_drift_z']:+.2f}" if r["current_drift_z"] is not None else "--"
        dz = f"{r['duration_drift_z']:+.2f}" if r["duration_drift_z"] is not None else "--"
        vz = f"{r['vib_drift_z']:+.2f}" if r["vib_drift_z"] is not None else "--"
        print(
            f"{r['day_local']} Car {r['car']}: score={r['health_score']:5.1f} | "
            f"trips={r['total_trips']:4d} (sạch={r['clean_trips']:4d}, maint={r['maintenance_trips']:3d}, "
            f"fault={r['fault_trips']}) | CRIT={r['anomaly_crit_count']:2d} WARN={r['anomaly_warn_count']:2d} | "
            f"T={temp_s} drift(I={cz}, dur={dz}, vib={vz})"
        )
    return 0


def _cmd_routes(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    rows = svc.get_route_summary(car=args.car, limit=args.limit)
    if args.json:
        _dump_json(rows)
        return 0
    for r in rows:
        dispersion = "--" if r["dispersion_rel"] is None else f"{r['dispersion_rel']:.1%}"
        flag = "PHÂN TÁN" if r["baseline_phan_tan"] else "OK"
        if r["baseline_phan_tan"] is None:
            flag = "chưa đủ baseline"
        print(
            f"Car {r['car']} [{r['direction']:>4}] {r['floor_from']}->{r['floor_to']}: "
            f"n={r['trip_count']:4d}, sạch/ngày={r['clean_trips_per_active_day']}, "
            f"MAD/median={dispersion} ({flag}), dur_avg={r['avg_duration_s']}s, "
            f"curr_avg={r['avg_current_max_abs']} (max={r['max_current_max_abs']}), "
            f"v_avg={r['avg_speed_max']}mm/s"
        )
    return 0


def _cmd_trip(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    detail = svc.get_trip_detail(args.session_key)
    if detail is None:
        print(f"Không tìm thấy phiên: {args.session_key}", file=sys.stderr)
        return 1
    _dump_json(detail)
    return 0


def _cmd_anomalies(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    rows = svc.list_anomalies(
        car=args.car,
        since_ms=args.since_ms,
        min_severity=args.min_severity,
        limit=args.limit,
    )
    if args.json:
        _dump_json(rows)
        return 0
    if not rows:
        print("Không có cảnh báo nào khớp bộ lọc.")
        return 0
    for r in rows:
        fb = f" [fb={r['feedback_label']}]" if r.get("feedback_label") else ""
        print(
            f"#{r['id']} [{r['severity']:8s}] {r['detected_at']} Car {r['car']} "
            f"({r['detector_name']}/{r['metric_name']} score={r['score']:.2f}){fb}: {r['message']}"
        )
    return 0


def _cmd_feedback(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    try:
        rec = svc.add_feedback(anomaly_id=args.anomaly_id, label=args.label, note=args.note)
    except (KeyError, ValueError) as exc:
        print(f"Lỗi: {exc}", file=sys.stderr)
        return 1
    if args.json:
        _dump_json(rec)
    else:
        print(
            f"Đã lưu phản hồi #{rec['id']} cho cảnh báo #{rec['anomaly_id']}: "
            f"label={rec['label']} ({rec['note']})"
        )
    return 0


def _cmd_archive(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    res = svc.archive(
        sessions_dir=args.sessions_dir,
        before_day=args.before,
        archive_dir=args.archive_dir,
        dry_run=not args.execute,
        delete_originals=args.delete_originals,
    )
    if args.json:
        _dump_json(res.to_dict())
        return 0
    mode = "DRY-RUN" if res.dry_run else "EXECUTE"
    print(
        f"Archive ({mode}, trước {res.before_day}): đủ điều kiện={res.eligible_files}, "
        f"bỏ qua (chưa ingest)={res.skipped_unindexed}, "
        f"file nén={len(res.archives_created)}, đã xóa gốc={res.deleted_files}"
    )
    for p in res.archives_created:
        print(f"  - {p}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    server = create_server(svc, host=args.host, port=args.port)
    print(
        f"Đang chạy Read-only PdM HTTP JSON API tại http://{args.host}:{args.port} "
        f"(DB: {args.db}). Ctrl+C để dừng.",
        file=sys.stderr,
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng HTTP API.", file=sys.stderr)
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    # Cho phép truyền --db và --config ở cả trước hoặc sau bất kỳ subcommand nào
    # (dùng argparse.SUPPRESS ở subparser để không ghi đè giá trị đã truyền ở root).
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help=f"Đường dẫn SQLite DB (mặc định {DEFAULT_DB})")
    common.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help=f"Đường dẫn file cấu hình cảm biến (mặc định {DEFAULT_CONFIG})",
    )

    ap = argparse.ArgumentParser(
        description="Quản lý SQLite Feature Store, phát hiện bất thường & vận hành PdM máy kéo"
    )
    ap.add_argument("--db", default=DEFAULT_DB, help=f"Đường dẫn SQLite DB (mặc định {DEFAULT_DB})")
    ap.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"Đường dẫn file cấu hình cảm biến (mặc định {DEFAULT_CONFIG})",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", parents=[common], help="Nạp tăng dần các file JSON mới vào SQLite")
    p_ing.add_argument("--sessions-dir", default=DEFAULT_SESSIONS)
    p_ing.add_argument("--json", action="store_true")
    p_ing.set_defaults(func=_cmd_ingest)

    p_ana = sub.add_parser("analyze", parents=[common], help="Học baseline, phát hiện bất thường & tổng hợp daily_health")
    p_ana.add_argument("--rebuild", action="store_true", help="Chấm lại toàn bộ lịch sử từ đầu")
    p_ana.add_argument("--with-ml", action="store_true", help="Bật thêm IsolationForestDetector (cần --extra ml)")
    p_ana.add_argument("--json", action="store_true")
    p_ana.set_defaults(func=_cmd_analyze)

    p_run = sub.add_parser("run", parents=[common], help="Chạy trọn gói một chu kỳ: ingest + analyze")
    p_run.add_argument("--sessions-dir", default=DEFAULT_SESSIONS)
    p_run.add_argument("--rebuild", action="store_true")
    p_run.add_argument("--with-ml", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    p_bml = sub.add_parser("benchmark-ml", parents=[common], help="Khảo sát A/B StatisticalDetector vs Isolation Forest")
    p_bml.add_argument("--contamination", type=float, default=0.01)
    p_bml.add_argument("--json", action="store_true")
    p_bml.set_defaults(func=_cmd_benchmark_ml)

    p_st = sub.add_parser("status", parents=[common], help="Xem tổng quan trạng thái DB, health score và từng cabin")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=_cmd_status)

    p_hl = sub.add_parser("health", parents=[common], help="Xem điểm sức khỏe & xu hướng trôi theo ngày")
    p_hl.add_argument("--car", type=int, default=None)
    p_hl.add_argument("--days", type=int, default=14)
    p_hl.add_argument("--json", action="store_true")
    p_hl.set_defaults(func=_cmd_health)

    p_rt = sub.add_parser("routes", parents=[common], help="Thống kê các tuyến tầng phổ biến (phiên sạch)")
    p_rt.add_argument("--car", type=int, default=None)
    p_rt.add_argument("--limit", type=int, default=10)
    p_rt.add_argument("--json", action="store_true")
    p_rt.set_defaults(func=_cmd_routes)

    p_tr = sub.add_parser("trip", parents=[common], help="Xem chi tiết đặc trưng JSON và cảnh báo của một phiên")
    p_tr.add_argument("session_key")
    p_tr.set_defaults(func=_cmd_trip)

    p_an = sub.add_parser("anomalies", parents=[common], help="Truy vấn danh sách cảnh báo bất thường")
    p_an.add_argument("--car", type=int, default=None)
    p_an.add_argument("--since-ms", type=int, default=None)
    p_an.add_argument("--min-severity", choices=["INFO", "WARNING", "CRITICAL"], default=None)
    p_an.add_argument("--limit", type=int, default=50)
    p_an.add_argument("--json", action="store_true")
    p_an.set_defaults(func=_cmd_anomalies)

    p_fb = sub.add_parser("feedback", parents=[common], help="Gắn nhãn phản hồi kỹ thuật viên cho một cảnh báo")
    p_fb.add_argument("anomaly_id", type=int, help="ID cảnh báo trong bảng anomalies")
    p_fb.add_argument(
        "--label",
        required=True,
        choices=["true_positive", "false_positive", "maintenance", "ignored"],
    )
    p_fb.add_argument("--note", default="")
    p_fb.add_argument("--json", action="store_true")
    p_fb.set_defaults(func=_cmd_feedback)

    p_ar = sub.add_parser("archive", parents=[common], help="Nén các file JSON phiên cũ (đã ingest) thành .tar.gz theo tháng")
    p_ar.add_argument("--before", required=True, help="Nén các file trước ngày này (YYYY-MM-DD)")
    p_ar.add_argument("--sessions-dir", default=DEFAULT_SESSIONS)
    p_ar.add_argument("--archive-dir", default=DEFAULT_ARCHIVES)
    p_ar.add_argument("--execute", action="store_true", help="Thực thi nén thật (mặc định chỉ dry-run)")
    p_ar.add_argument(
        "--delete-originals",
        action="store_true",
        help="Xóa file JSON gốc sau khi đã nén và kiểm tra tar (chỉ có tác dụng khi kèm --execute)",
    )
    p_ar.add_argument("--json", action="store_true")
    p_ar.set_defaults(func=_cmd_archive)

    p_sv = sub.add_parser("serve", parents=[common], help="Chạy Read-only HTTP JSON API cục bộ (tùy chọn cho tích hợp sau)")
    p_sv.add_argument("--host", default="127.0.0.1")
    p_sv.add_argument("--port", type=int, default=8765)
    p_sv.set_defaults(func=_cmd_serve)

    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
