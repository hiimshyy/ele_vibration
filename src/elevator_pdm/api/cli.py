#!/usr/bin/env python3
"""CLI quản lý Feature Store và truy vấn PdM (`elevator-pdm`).

Ví dụ:
    elevator-pdm ingest                          # nạp tăng dần data/sessions -> data/pdm.db
    elevator-pdm status                          # xem tổng quan từng cabin
    elevator-pdm status --json                   # xuất JSON chuẩn
    elevator-pdm routes --car 1 --limit 10       # xem các tuyến tầng phổ biến
    elevator-pdm trip car1/2026-11-20T20-00-36_down.json
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Optional, Sequence

from elevator_pdm.api.service import PdmService

DEFAULT_DB = "data/pdm.db"
DEFAULT_SESSIONS = "data/sessions"
DEFAULT_CONFIG = "config/sensors.json"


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


def _cmd_status(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    status = svc.get_system_status()
    if args.json:
        _dump_json(status)
        return 0
    meta = status["meta"]
    print(
        f"DB: {status['db_path']} (schema v{meta.get('schema_version', '?')}, "
        f"last_ingest_utc={meta.get('last_ingest_utc', '--')})"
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
        print(
            f"Car {c['car']}: tổng={c['total_trips']}, sạch={c['clean_trips']}, "
            f"maint={c['maintenance_trips']}, fault={c['fault_trips']}, fire={c['fire_trips']}, "
            f"rn={c['min_run_number']}..{c['max_run_number']}, "
            f"t={c['first_trip_local']} -> {c['last_trip_local']}"
        )
    return 0


def _cmd_routes(args: argparse.Namespace) -> int:
    svc = PdmService(db_path=args.db, config_path=args.config)
    rows = svc.get_route_summary(car=args.car, limit=args.limit)
    if args.json:
        _dump_json(rows)
        return 0
    for r in rows:
        print(
            f"Car {r['car']} [{r['direction']:>4}] {r['floor_from']}->{r['floor_to']}: "
            f"n={r['trip_count']:4d}, dur_avg={r['avg_duration_s']}s, "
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
    if args.json or True:
        _dump_json(rows)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Quản lý SQLite Feature Store & truy vấn dữ liệu PdM máy kéo thang máy"
    )
    ap.add_argument("--db", default=DEFAULT_DB, help=f"Đường dẫn SQLite DB (mặc định {DEFAULT_DB})")
    ap.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=f"Đường dẫn file cấu hình cảm biến (mặc định {DEFAULT_CONFIG})",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="Nạp tăng dần các file JSON mới vào SQLite")
    p_ing.add_argument(
        "--sessions-dir",
        default=DEFAULT_SESSIONS,
        help=f"Thư mục chứa car1/car2 (mặc định {DEFAULT_SESSIONS})",
    )
    p_ing.add_argument("--json", action="store_true", help="Xuất kết quả dạng JSON")
    p_ing.set_defaults(func=_cmd_ingest)

    p_st = sub.add_parser("status", help="Xem tổng quan trạng thái DB và từng cabin")
    p_st.add_argument("--json", action="store_true", help="Xuất kết quả dạng JSON")
    p_st.set_defaults(func=_cmd_status)

    p_rt = sub.add_parser("routes", help="Thống kê các tuyến tầng phổ biến (phiên sạch)")
    p_rt.add_argument("--car", type=int, default=None, help="Lọc theo số cabin")
    p_rt.add_argument("--limit", type=int, default=10, help="Số tuyến hiển thị tối đa")
    p_rt.add_argument("--json", action="store_true", help="Xuất kết quả dạng JSON")
    p_rt.set_defaults(func=_cmd_routes)

    p_tr = sub.add_parser("trip", help="Xem chi tiết đặc trưng JSON của một phiên")
    p_tr.add_argument("session_key", help="Khóa phiên, vd: car1/2026-11-20T20-00-36_down.json")
    p_tr.set_defaults(func=_cmd_trip)

    p_an = sub.add_parser("anomalies", help="Truy vấn danh sách cảnh báo bất thường (JSON)")
    p_an.add_argument("--car", type=int, default=None)
    p_an.add_argument("--since-ms", type=int, default=None)
    p_an.add_argument("--min-severity", choices=["INFO", "WARNING", "CRITICAL"], default=None)
    p_an.add_argument("--limit", type=int, default=100)
    p_an.add_argument("--json", action="store_true", default=True)
    p_an.set_defaults(func=_cmd_anomalies)

    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
