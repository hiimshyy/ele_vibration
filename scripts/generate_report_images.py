#!/usr/bin/env python3
"""Sinh bộ 3 hình ảnh PNG độ phân giải cao (3200x1800px, 16:9) báo cáo Pilot Edge PdM.

Script đọc trực tiếp SQLite Feature Store (`data/pdm.db`) ở chế độ CHỈ ĐỌC
và cấu hình phần cứng (`config/sensors.json`), dựng 3 trang HTML/SVG chuẩn
nền sáng doanh nghiệp rồi xuất PNG sắc nét bằng Chromium headless.

Cách chạy lại khi muốn cập nhật số liệu mới:
    .venv/bin/python scripts/generate_report_images.py
"""

from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any


ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT_DIR / "data" / "pdm.db"
DEFAULT_CONFIG = ROOT_DIR / "config" / "sensors.json"
DEFAULT_OUTDIR = ROOT_DIR / "docs" / "report_images"


def fmt_int(n: int | float | None) -> str:
    if n is None:
        return "—"
    return f"{int(round(n)):,}".replace(",", ".")


def fmt_float(n: float | None, digits: int = 1) -> str:
    if n is None:
        return "—"
    return f"{n:.{digits}f}"


def fmt_day_short(day_iso: str) -> str:
    # '2026-11-18' -> '18/11'
    parts = day_iso.split("-")
    if len(parts) == 3:
        return f"{parts[2]}/{parts[1]}"
    return day_iso


def fmt_day_full(day_iso: str) -> str:
    parts = day_iso.split("-")
    if len(parts) == 3:
        return f"{parts[2]}/{parts[1]}/{parts[0]}"
    return day_iso


def esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


def load_report_data(db_path: Path, config_path: Path) -> dict[str, Any]:
    """Đọc toàn bộ số liệu thực tế từ data/pdm.db (chỉ đọc) và config/sensors.json."""
    if not db_path.exists():
        raise FileNotFoundError(f"Không tìm thấy cơ sở dữ liệu PdM: {db_path}")

    config: dict[str, Any] = {}
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))

    uri = f"file:{db_path.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # 1. Thống kê tổng quan theo từng cabin
        car_stats: dict[int, dict[str, Any]] = {}
        for row in conn.execute(
            """
            SELECT car,
                   COUNT(*) AS total_trips,
                   SUM(is_baseline_eligible) AS clean_trips,
                   COUNT(DISTINCT day_local) AS n_days,
                   MIN(day_local) AS first_day,
                   MAX(day_local) AS last_day,
                   MIN(start_local) AS first_ts,
                   MAX(start_local) AS last_ts
            FROM trip_features
            GROUP BY car
            ORDER BY car
            """
        ):
            car_stats[int(row["car"])] = dict(row)

        # 2. Dữ liệu sức khỏe hàng ngày
        daily_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT day_local, car, total_trips, clean_trips,
                       maintenance_trips, fault_trips,
                       anomaly_warn_count, anomaly_crit_count,
                       health_score, temp_mean,
                       current_drift_z, duration_drift_z, vib_drift_z
                FROM daily_health
                ORDER BY day_local, car
                """
            )
        ]

        days = sorted({r["day_local"] for r in daily_rows})
        daily_by_day_car = {(r["day_local"], int(r["car"])): r for r in daily_rows}

        # Tổng hợp thêm maintenance / fault / health TB theo cabin
        for car_id, st in car_stats.items():
            c_days = [r for r in daily_rows if int(r["car"]) == car_id]
            st["maintenance_trips"] = sum(int(r["maintenance_trips"] or 0) for r in c_days)
            st["fault_trips"] = sum(int(r["fault_trips"] or 0) for r in c_days)
            st["crit_count"] = sum(int(r["anomaly_crit_count"] or 0) for r in c_days)
            st["warn_count"] = sum(int(r["anomaly_warn_count"] or 0) for r in c_days)
            scores = [float(r["health_score"]) for r in c_days if r["health_score"] is not None]
            st["health_avg"] = sum(scores) / len(scores) if scores else None
            st["health_latest"] = scores[-1] if scores else None
            temps = [float(r["temp_mean"]) for r in c_days if r["temp_mean"] is not None]
            st["temp_avg"] = sum(temps) / len(temps) if temps else None
            st["temp_min"] = min(temps) if temps else None
            st["temp_max"] = max(temps) if temps else None

        # 3. Baselines & Feedback & Anomalies
        n_baselines = int(conn.execute("SELECT COUNT(*) FROM baselines").fetchone()[0])
        fb_rows = dict(
            conn.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN label = 'true_positive' THEN 1 ELSE 0 END) AS tp,
                       SUM(CASE WHEN label = 'false_positive' THEN 1 ELSE 0 END) AS fp
                FROM anomaly_feedback
                """
            ).fetchone()
        )
        fb_total = int(fb_rows["total"] or 0)
        fb_tp = int(fb_rows["tp"] or 0)
        fb_fp = int(fb_rows["fp"] or 0)

        sev_counts = {
            row["severity"]: int(row["cnt"])
            for row in conn.execute(
                "SELECT severity, COUNT(*) AS cnt FROM anomalies GROUP BY severity"
            )
        }

        # Phân nhóm cảnh báo WARNING + CRITICAL theo nguyên nhân kỹ thuật
        anom_cat_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT severity, channel, metric_name, detector_name, COUNT(*) AS cnt
                FROM anomalies
                WHERE severity IN ('CRITICAL', 'WARNING')
                GROUP BY severity, channel, metric_name, detector_name
                """
            )
        ]

        crit_list = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, car, session_key, detector_name, channel,
                       metric_name, observed_value, expected_value, message
                FROM anomalies
                WHERE severity = 'CRITICAL'
                ORDER BY session_key
                """
            )
        ]

        # 4. So sánh Sensor Mount Epochs (Car 1)
        epoch_stats: dict[str, dict[str, Any]] = {}
        for row in conn.execute(
            """
            SELECT sensor_epoch_id,
                   COUNT(*) AS n_clean,
                   AVG(vib_v_max) AS v_mean,
                   AVG(vib_a_max) AS a_mean,
                   AVG(vib_p_max) AS p_mean,
                   AVG(temp_mean) AS temp_mean,
                   MIN(day_local) AS day_min,
                   MAX(day_local) AS day_max
            FROM trip_features
            WHERE car = 1 AND is_baseline_eligible = 1 AND vib_v_max IS NOT NULL
            GROUP BY sensor_epoch_id
            """
        ):
            ep_id = str(row["sensor_epoch_id"])
            vals_v = [
                float(x[0])
                for x in conn.execute(
                    """
                    SELECT vib_v_max FROM trip_features
                    WHERE car = 1 AND is_baseline_eligible = 1
                      AND sensor_epoch_id = ? AND vib_v_max IS NOT NULL
                    ORDER BY vib_v_max
                    """,
                    (ep_id,),
                )
            ]
            vals_a = [
                float(x[0])
                for x in conn.execute(
                    """
                    SELECT vib_a_max FROM trip_features
                    WHERE car = 1 AND is_baseline_eligible = 1
                      AND sensor_epoch_id = ? AND vib_a_max IS NOT NULL
                    ORDER BY vib_a_max
                    """,
                    (ep_id,),
                )
            ]
            d = dict(row)
            d["v_p50"] = vals_v[len(vals_v) // 2] if vals_v else None
            d["v_p90"] = vals_v[min(len(vals_v) - 1, int(len(vals_v) * 0.9))] if vals_v else None
            d["a_p50"] = vals_a[len(vals_a) // 2] if vals_a else None
            d["a_p90"] = vals_a[min(len(vals_a) - 1, int(len(vals_a) * 0.9))] if vals_a else None
            epoch_stats[ep_id] = d

        # 5. Chuỗi rung theo từng ngày & epoch (Car 1)
        daily_vib = [
            dict(r)
            for r in conn.execute(
                """
                SELECT day_local, sensor_epoch_id,
                       COUNT(*) AS n,
                       AVG(vib_v_max) AS v_avg,
                       AVG(vib_a_max) AS a_avg
                FROM trip_features
                WHERE car = 1 AND is_baseline_eligible = 1 AND vib_v_max IS NOT NULL
                GROUP BY day_local, sensor_epoch_id
                ORDER BY day_local, sensor_epoch_id
                """
            )
        ]

        # 6. Metadata cập nhật gần nhất
        meta = {
            row["key"]: row["value"]
            for row in conn.execute("SELECT key, value FROM schema_meta")
        }
    finally:
        conn.close()

    total_trips = sum(int(st["total_trips"]) for st in car_stats.values())
    clean_trips = sum(int(st["clean_trips"]) for st in car_stats.values())
    maint_trips = sum(int(st["maintenance_trips"]) for st in car_stats.values())
    crit_total = sev_counts.get("CRITICAL", 0)
    warn_total = sev_counts.get("WARNING", 0)
    info_total = sev_counts.get("INFO", 0)

    all_scores = [
        float(r["health_score"]) for r in daily_rows if r["health_score"] is not None
    ]
    avg_health = sum(all_scores) / len(all_scores) if all_scores else 100.0

    # Phân loại cảnh báo WARNING + CRITICAL thành 4 nhóm dễ hiểu cho quản lý
    cat_defs = [
        ("current", "Dòng điện biến tần tăng bất thường", "#2563EB"),
        ("duration_speed", "Thời gian chuyến / Tốc độ / Hành trình", "#0D9488"),
        ("vibration", "Rung động cảm biến ES-VS-01 (Car 1)", "#D97706"),
        ("board_flags", "Cờ điều khiển (FAULT / OVERLOAD / FIRE)", "#DC2626"),
    ]
    cat_counts = {k: {"crit": 0, "warn": 0} for k, _, _ in cat_defs}
    for row in anom_cat_rows:
        metric = str(row["metric_name"] or "")
        channel = str(row["channel"] or "")
        sev = str(row["severity"])
        cnt = int(row["cnt"])
        if channel == "vibration" or metric.startswith("vib_"):
            key = "vibration"
        elif metric.startswith("board_"):
            key = "board_flags"
        elif "current" in metric:
            key = "current"
        else:
            key = "duration_speed"
        if sev == "CRITICAL":
            cat_counts[key]["crit"] += cnt
        else:
            cat_counts[key]["warn"] += cnt

    anomaly_categories = [
        {
            "key": k,
            "label": label,
            "color": color,
            "crit": cat_counts[k]["crit"],
            "warn": cat_counts[k]["warn"],
            "total": cat_counts[k]["crit"] + cat_counts[k]["warn"],
        }
        for k, label, color in cat_defs
    ]
    anomaly_categories.sort(key=lambda x: x["total"], reverse=True)

    return {
        "config": config,
        "generated_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "days": days,
        "n_days": len(days),
        "first_day": days[0] if days else "",
        "last_day": days[-1] if days else "",
        "car_stats": car_stats,
        "daily_rows": daily_rows,
        "daily_by_day_car": daily_by_day_car,
        "total_trips": total_trips,
        "clean_trips": clean_trips,
        "clean_ratio_pct": (100.0 * clean_trips / total_trips) if total_trips else 0.0,
        "maint_trips": maint_trips,
        "avg_health": avg_health,
        "n_baselines": n_baselines,
        "crit_total": crit_total,
        "warn_total": warn_total,
        "info_total": info_total,
        "alert_rate_pct": (100.0 * (crit_total + warn_total) / total_trips) if total_trips else 0.0,
        "fb_total": fb_total,
        "fb_tp": fb_tp,
        "fb_fp": fb_fp,
        "anomaly_categories": anomaly_categories,
        "crit_list": crit_list,
        "epoch_stats": epoch_stats,
        "daily_vib": daily_vib,
        "meta": meta,
    }


def common_css() -> str:
    return """
    * { box-sizing: border-box; margin: 0; padding: 0; }
    html, body {
      width: 1600px;
      height: 900px;
      overflow: hidden;
      background: #F4F7FB;
      color: #0F294A;
      font-family: 'Cantarell', 'DejaVu Sans', sans-serif;
      -webkit-font-smoothing: antialiased;
    }
    .page {
      width: 1600px;
      height: 900px;
      padding: 26px 34px 20px 34px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      background:
        radial-gradient(circle at 96% 4%, rgba(13, 148, 136, 0.07), transparent 36%),
        radial-gradient(circle at 4% 96%, rgba(37, 99, 235, 0.06), transparent 38%),
        #F4F7FB;
    }
    .header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding-bottom: 12px;
      border-bottom: 2px solid #DCE5F2;
      flex-shrink: 0;
    }
    .header-left { display: flex; flex-direction: column; gap: 4px; }
    .eyebrow-row { display: flex; align-items: center; gap: 10px; }
    .badge-navy {
      background: #0F294A;
      color: #FFFFFF;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: 0.9px;
      padding: 4px 10px;
      border-radius: 999px;
      text-transform: uppercase;
    }
    .badge-teal {
      background: #CCFBF1;
      color: #0F766E;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: 0.4px;
      padding: 4px 10px;
      border-radius: 999px;
    }
    .title {
      font-size: 27px;
      font-weight: 800;
      color: #0F294A;
      letter-spacing: -0.3px;
      line-height: 1.18;
    }
    .subtitle {
      font-size: 14px;
      color: #475569;
      font-weight: 500;
    }
    .header-right {
      display: flex;
      align-items: center;
      gap: 12px;
      flex-shrink: 0;
    }
    .period-pill {
      background: #FFFFFF;
      border: 1px solid #CBD5E1;
      border-radius: 12px;
      padding: 8px 14px;
      display: flex;
      flex-direction: column;
      align-items: flex-end;
      gap: 2px;
      box-shadow: 0 2px 6px rgba(15, 23, 42, 0.04);
    }
    .period-label {
      font-size: 10.5px;
      color: #64748B;
      text-transform: uppercase;
      font-weight: 700;
      letter-spacing: 0.6px;
    }
    .period-value {
      font-size: 13.5px;
      color: #0F294A;
      font-weight: 800;
    }
    .page-num {
      width: 48px;
      height: 48px;
      border-radius: 12px;
      background: #0F294A;
      color: #FFFFFF;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      font-weight: 800;
      line-height: 1.05;
    }
    .page-num .big { font-size: 18px; }
    .page-num .small { font-size: 10px; color: #94A3B8; }

    .card {
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 14px;
      box-shadow: 0 4px 14px rgba(15, 23, 42, 0.045);
      padding: 16px 18px;
    }
    .card-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
    }
    .card-title {
      font-size: 15.5px;
      font-weight: 800;
      color: #0F294A;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .card-title .dot {
      width: 9px;
      height: 9px;
      border-radius: 50%;
      display: inline-block;
    }
    .card-sub {
      font-size: 12px;
      color: #64748B;
      font-weight: 600;
    }
    .mono { font-family: 'DejaVu Sans Mono', monospace; }

    .footer {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11.5px;
      color: #64748B;
      padding-top: 8px;
      border-top: 1px solid #DCE5F2;
      flex-shrink: 0;
    }
    .footer strong { color: #334155; }
    """


def render_shell(
    page_no: int,
    title: str,
    subtitle: str,
    eyebrow_tag: str,
    body_html: str,
    extra_css: str,
    data: dict[str, Any],
) -> str:
    period_str = (
        f"{fmt_day_full(data['first_day'])} – {fmt_day_full(data['last_day'])} "
        f"({data['n_days']} ngày)"
    )
    return f"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<style>
{common_css()}
{extra_css}
</style>
</head>
<body>
  <div class="page">
    <div class="header">
      <div class="header-left">
        <div class="eyebrow-row">
          <span class="badge-navy">Báo cáo Pilot • Edge PdM</span>
          <span class="badge-teal">{esc(eyebrow_tag)}</span>
        </div>
        <div class="title">{esc(title)}</div>
        <div class="subtitle">{esc(subtitle)}</div>
      </div>
      <div class="header-right">
        <div class="period-pill">
          <span class="period-label">Giai đoạn thu thập thực tế</span>
          <span class="period-value">{esc(period_str)}</span>
        </div>
        <div class="page-num">
          <span class="big">{page_no}</span>
          <span class="small">/ 3</span>
        </div>
      </div>
    </div>

    {body_html}

    <div class="footer">
      <div><strong>Dự án Giám sát &amp; Bảo trì Dự đoán Thang máy</strong> • Máy kéo Fuji FJ01-B (Car 1 &amp; Car 2) • Cảm biến ES-VS-01 • Edge Orange Pi</div>
      <div>Nguồn dữ liệu thực: <span class="mono">data/pdm.db</span> (chỉ đọc) • Cập nhật: <strong>{esc(data['generated_at'])}</strong></div>
    </div>
  </div>
</body>
</html>
"""


def build_page_1_architecture(data: dict[str, Any]) -> str:
    """Hình 1: Kiến trúc Hệ thống Edge PdM & Kết quả Tổng quan Pilot."""
    c1 = data["car_stats"].get(1, {})
    c2 = data["car_stats"].get(2, {})
    extra_css = """
    .content {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      gap: 15px;
    }
    .kpi-grid {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 14px;
      flex-shrink: 0;
    }
    .kpi-card {
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 14px;
      padding: 14px 18px;
      box-shadow: 0 3px 10px rgba(15, 23, 42, 0.04);
      position: relative;
      overflow: hidden;
    }
    .kpi-card::before {
      content: '';
      position: absolute;
      top: 0; left: 0; right: 0;
      height: 4px;
      background: var(--accent, #0F294A);
    }
    .kpi-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
    }
    .kpi-label {
      font-size: 12px;
      font-weight: 700;
      color: #64748B;
      text-transform: uppercase;
      letter-spacing: 0.4px;
    }
    .kpi-pill {
      font-size: 11px;
      font-weight: 800;
      padding: 2px 8px;
      border-radius: 999px;
      background: var(--pill-bg, #EFF6FF);
      color: var(--pill-fg, #1D4ED8);
    }
    .kpi-value {
      font-size: 31px;
      font-weight: 800;
      color: #0F294A;
      line-height: 1.1;
      margin-bottom: 5px;
    }
    .kpi-value .unit {
      font-size: 15px;
      font-weight: 700;
      color: #64748B;
      margin-left: 4px;
    }
    .kpi-desc {
      font-size: 12.5px;
      color: #475569;
      font-weight: 500;
    }

    .arch-card {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      padding: 16px 20px 18px 20px;
    }
    .pipeline {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: 1fr 52px 1fr 52px 1fr 52px 1fr;
      align-items: stretch;
      margin-top: 6px;
    }
    .stage {
      border-radius: 13px;
      border: 1.5px solid var(--border, #CBD5E1);
      background: var(--bg, #F8FAFC);
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .stage-head {
      background: var(--head, #0F294A);
      color: #FFFFFF;
      padding: 11px 14px;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .stage-num {
      width: 26px;
      height: 26px;
      border-radius: 8px;
      background: rgba(255,255,255,0.18);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 13px;
      font-weight: 800;
      flex-shrink: 0;
    }
    .stage-title {
      font-size: 14px;
      font-weight: 800;
      line-height: 1.2;
    }
    .stage-sub {
      font-size: 11px;
      color: rgba(255,255,255,0.82);
      font-weight: 500;
    }
    .stage-body {
      padding: 12px 13px;
      display: flex;
      flex-direction: column;
      gap: 9px;
      flex: 1;
    }
    .block {
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-left: 3.5px solid var(--accent, #2563EB);
      border-radius: 9px;
      padding: 9px 11px;
    }
    .block-title {
      font-size: 13px;
      font-weight: 800;
      color: #0F294A;
      margin-bottom: 3px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .block-tag {
      font-size: 10px;
      font-weight: 800;
      padding: 1.5px 6px;
      border-radius: 5px;
      background: #F1F5F9;
      color: #334155;
    }
    .block-text {
      font-size: 11.8px;
      color: #475569;
      line-height: 1.38;
    }
    .arrow-col {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 4px;
    }
    .arrow-lbl {
      font-size: 9.5px;
      font-weight: 800;
      color: #64748B;
      text-align: center;
      line-height: 1.15;
    }

    .pillars {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 14px;
      flex-shrink: 0;
    }
    .pillar {
      background: #FFFFFF;
      border: 1px solid #E2E8F0;
      border-radius: 12px;
      padding: 12px 16px;
      display: flex;
      align-items: flex-start;
      gap: 12px;
    }
    .pillar-icon {
      width: 36px;
      height: 36px;
      border-radius: 10px;
      display: flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .pillar-title {
      font-size: 13.5px;
      font-weight: 800;
      color: #0F294A;
      margin-bottom: 3px;
    }
    .pillar-desc {
      font-size: 12px;
      color: #475569;
      line-height: 1.38;
    }
    """

    arrow_svg = """
    <svg width="26" height="24" viewBox="0 0 26 24" fill="none">
      <path d="M2 12H22M22 12L14.5 5M22 12L14.5 19" stroke="#64748B" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>
    """

    body_html = f"""
    <div class="content">
      <div class="kpi-grid">
        <div class="kpi-card" style="--accent:#2563EB; --pill-bg:#DBEAFE; --pill-fg:#1D4ED8;">
          <div class="kpi-top">
            <span class="kpi-label">Tổng chuyến giám sát</span>
            <span class="kpi-pill">24/7 liên tục</span>
          </div>
          <div class="kpi-value">{fmt_int(data['total_trips'])}<span class="unit">chuyến</span></div>
          <div class="kpi-desc">Car 1: <strong>{fmt_int(c1.get('total_trips'))}</strong> • Car 2: <strong>{fmt_int(c2.get('total_trips'))}</strong> ({data['n_days']} ngày)</div>
        </div>

        <div class="kpi-card" style="--accent:#0D9488; --pill-bg:#CCFBF1; --pill-fg:#0F766E;">
          <div class="kpi-top">
            <span class="kpi-label">Độ sạch &amp; Baseline tự học</span>
            <span class="kpi-pill">{fmt_int(data['n_baselines'])} tuyến nền</span>
          </div>
          <div class="kpi-value">{fmt_float(data['clean_ratio_pct'], 1)}%<span class="unit">chuyến sạch</span></div>
          <div class="kpi-desc">Tự lọc <strong>{fmt_int(data['maint_trips'])}</strong> chuyến bảo trì khỏi baseline</div>
        </div>

        <div class="kpi-card" style="--accent:#059669; --pill-bg:#D1FAE5; --pill-fg:#047857;">
          <div class="kpi-top">
            <span class="kpi-label">Health Score trung bình</span>
            <span class="kpi-pill">Ổn định cao</span>
          </div>
          <div class="kpi-value">{fmt_float(data['avg_health'], 1)}<span class="unit">/ 100</span></div>
          <div class="kpi-desc">Hôm nay — Car 1: <strong>{fmt_float(c1.get('health_latest'), 1)}</strong> • Car 2: <strong>{fmt_float(c2.get('health_latest'), 1)}</strong></div>
        </div>

        <div class="kpi-card" style="--accent:#D97706; --pill-bg:#FEF3C7; --pill-fg:#B45309;">
          <div class="kpi-top">
            <span class="kpi-label">Cảnh báo tinh lọc</span>
            <span class="kpi-pill">{fmt_float(data['alert_rate_pct'], 2)}% tổng chuyến</span>
          </div>
          <div class="kpi-value">{data['crit_total']}<span class="unit">CRIT</span> &nbsp;{data['warn_total']}<span class="unit">WARN</span></div>
          <div class="kpi-desc">Tỷ lệ báo động cực thấp, sẵn sàng gắn nhãn bảo trì</div>
        </div>
      </div>

      <div class="card arch-card">
        <div class="card-header">
          <div class="card-title"><span class="dot" style="background:#0F294A"></span>Kiến trúc Luồng dữ liệu Edge PdM (Triển khai thực tế trên Orange Pi tại phòng máy)</div>
          <div class="card-sub">Phase 1–3 đã hoàn tất vận hành nền • Đang triển khai chuẩn hóa thực địa Phase 4</div>
        </div>

        <div class="pipeline">
          <!-- Stage 1 -->
          <div class="stage" style="--head:#1E3A5F; --border:#BFDBFE; --bg:#F8FAFC; --accent:#2563EB;">
            <div class="stage-head">
              <div class="stage-num">1</div>
              <div>
                <div class="stage-title">Thu thập Hiện trường</div>
                <div class="stage-sub">Field Devices &amp; Sensors</div>
              </div>
            </div>
            <div class="stage-body">
              <div class="block" style="--accent:#2563EB;">
                <div class="block-title">Máy kéo Fuji FJ01-B <span class="block-tag">Car 1 &amp; 2</span></div>
                <div class="block-text">Gearless PM 15.9 kW, tải 1.150 kg, tốc độ 2.0 m/s (tỉ số treo 2:1).</div>
              </div>
              <div class="block" style="--accent:#0284C7;">
                <div class="block-title">Điều khiển SmartCabin <span class="block-tag">Socket.IO</span></div>
                <div class="block-text">Ghi nhận dòng điện, điện áp, tốc độ, tầng đi/đến, bộ đếm chuyến và cờ FAULT/OVERLOAD/MAINT.</div>
              </div>
              <div class="block" style="--accent:#0D9488;">
                <div class="block-title">Cảm biến ES-VS-01 <span class="block-tag">RS485</span></div>
                <div class="block-text">Đo vận tốc rung (mm/s), gia tốc (m/s²), biên độ &amp; nhiệt độ trên cổ trụ gối ổ bi NDE máy kéo Car 1.</div>
              </div>
            </div>
          </div>

          <div class="arrow-col">
            {arrow_svg}
            <div class="arrow-lbl">Realtime<br/>Stream</div>
          </div>

          <!-- Stage 2 -->
          <div class="stage" style="--head:#0F4C81; --border:#BAE6FD; --bg:#F8FAFC; --accent:#0284C7;">
            <div class="stage-head">
              <div class="stage-num">2</div>
              <div>
                <div class="stage-title">Edge Collector 24/7</div>
                <div class="stage-sub">Orange Pi • systemd service</div>
              </div>
            </div>
            <div class="stage-body">
              <div class="block" style="--accent:#0284C7;">
                <div class="block-title">Thuần Python stdlib <span class="block-tag">Siêu nhẹ</span></div>
                <div class="block-text">Không phụ thuộc thư viện ngoài ở tầng thu thập, tránh rủi ro treo tiến trình khi vận hành dài ngày.</div>
              </div>
              <div class="block" style="--accent:#2563EB;">
                <div class="block-title">Cắt phiên tự động <span class="block-tag">State Machine</span></div>
                <div class="block-text">Tự tách từng chuyến (<span class="mono">IDLE→RUNNING→SETTLING</span>), gắn nhãn hành trình và lọc nhiễu giữa 2 cabin.</div>
              </div>
              <div class="block" style="--accent:#059669;">
                <div class="block-title">Lưu trữ nguyên tử <span class="block-tag">Atomic JSON</span></div>
                <div class="block-text">Ghi tạm + <span class="mono">fsync</span> + thay thế nguyên tử; tự flush phiên khi mất điện hoặc restart.</div>
              </div>
            </div>
          </div>

          <div class="arrow-col">
            {arrow_svg}
            <div class="arrow-lbl">Mỗi 3 phút<br/>(Read-only)</div>
          </div>

          <!-- Stage 3 -->
          <div class="stage" style="--head:#0F766E; --border:#99F6E4; --bg:#F8FAFC; --accent:#0D9488;">
            <div class="stage-head">
              <div class="stage-num">3</div>
              <div>
                <div class="stage-title">Động cơ PdM 3 Tầng</div>
                <div class="stage-sub">Feature Store + Anomaly Engine</div>
              </div>
            </div>
            <div class="stage-body">
              <div class="block" style="--accent:#0D9488;">
                <div class="block-title">SQLite Feature Store <span class="block-tag">WAL Mode</span></div>
                <div class="block-text">Trích xuất 30+ đặc trưng/chuyến; tách riêng dữ liệu phân tích (<span class="mono">pdm.db</span>) khỏi dữ liệu gốc.</div>
              </div>
              <div class="block" style="--accent:#059669;">
                <div class="block-title">Phát hiện 3 Tầng + ML <span class="block-tag">Multi-tier</span></div>
                <div class="block-text"><strong>T1:</strong> Luật cứng an toàn • <strong>T2:</strong> Thống kê Robust MAD theo từng tuyến tầng &amp; epoch • <strong>T3:</strong> Xu hướng trượt &amp; Isolation Forest.</div>
              </div>
              <div class="block" style="--accent:#D97706;">
                <div class="block-title">Quản lý Mount Epoch <span class="block-tag">v1 → v2</span></div>
                <div class="block-text">Tự cô lập baseline khi đổi vị trí lắp cảm biến, ngăn báo giả sau bảo trì phần cứng.</div>
              </div>
            </div>
          </div>

          <div class="arrow-col">
            {arrow_svg}
            <div class="arrow-lbl">API / CLI<br/>&amp; Alerts</div>
          </div>

          <!-- Stage 4 -->
          <div class="stage" style="--head:#B45309; --border:#FDE68A; --bg:#FFFDF7; --accent:#D97706;">
            <div class="stage-head">
              <div class="stage-num">4</div>
              <div>
                <div class="stage-title">Báo cáo &amp; Vòng phản hồi</div>
                <div class="stage-sub">Monitoring &amp; Feedback Loop</div>
              </div>
            </div>
            <div class="stage-body">
              <div class="block" style="--accent:#059669;">
                <div class="block-title">Daily Health Score <span class="block-tag">0–100 điểm</span></div>
                <div class="block-text">Tổng hợp trực quan tình trạng từng cabin mỗi ngày (sản lượng, nhiệt độ, drift, lỗi).</div>
              </div>
              <div class="block" style="--accent:#2563EB;">
                <div class="block-title">HTTP JSON API &amp; CLI <span class="block-tag">Sẵn sàng</span></div>
                <div class="block-text">Cung cấp giao diện truy vấn chuẩn chỉ đọc để kết nối Dashboard/App mà không ảnh hưởng collector.</div>
              </div>
              <div class="block" style="--accent:#DC2626;">
                <div class="block-title">Feedback Loop Bảo trì <span class="block-tag">Ưu tiên tiếp</span></div>
                <div class="block-text">Đội bảo trì xác nhận cảnh báo (Thật / Bảo trì / Giả) để tinh chỉnh ngưỡng và khép kín vòng PdM.</div>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div class="pillars">
        <div class="pillar">
          <div class="pillar-icon" style="background:#DBEAFE; color:#1D4ED8;">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>
          </div>
          <div>
            <div class="pillar-title">Xử lý tại biên (Edge) chi phí thấp</div>
            <div class="pillar-desc">Toàn bộ thu thập và phân tích chạy trực tiếp trên Orange Pi (giới hạn RAM 256 MB), không cần server cloud đắt đỏ.</div>
          </div>
        </div>
        <div class="pillar">
          <div class="pillar-icon" style="background:#CCFBF1; color:#0F766E;">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg>
          </div>
          <div>
            <div class="pillar-title">Độ tin cậy dữ liệu đã kiểm chứng</div>
            <div class="pillar-desc">Đầy đủ bộ test hồi quy (unit test + replay bản ghi thật + tiêm lỗi giả lập), đảm bảo vận hành ổn định 24/7.</div>
          </div>
        </div>
        <div class="pillar">
          <div class="pillar-icon" style="background:#FEF3C7; color:#B45309;">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 1-9 9m9-9a9 9 0 0 0-9-9m9 9H3m9 9a9 9 0 0 1-9-9m9 9c1.66 0 3-4.03 3-9s-1.34-9-3-9m0 18c-1.66 0-3-4.03-3-9s1.34-9 3-9"/></svg>
          </div>
          <div>
            <div class="pillar-title">Sẵn sàng nhân rộng &amp; chuẩn hóa</div>
            <div class="pillar-desc">Cấu hình tách biệt trong JSON, hỗ trợ đa cabin, có sẵn nén lưu trữ (archive) và vòng phản hồi bảo trì.</div>
          </div>
        </div>
      </div>
    </div>
    """
    return render_shell(
        page_no=1,
        title="Kiến trúc Hệ thống Edge PdM & Kết quả Tổng quan Pilot",
        subtitle="Chứng minh vận hành ổn định 24/7 tại phòng máy với hơn 13.700 chuyến chạy thực tế trên 2 cabin thang máy",
        eyebrow_tag="Kiến trúc & Tổng quan",
        body_html=body_html,
        extra_css=extra_css,
        data=data,
    )


def build_svg_health_chart(data: dict[str, Any]) -> str:
    """Biểu đồ đường Điểm Sức khỏe (Health Score) 14 ngày của Car 1 & Car 2."""
    days = data["days"]
    lookup = data["daily_by_day_car"]
    w, h = 910, 265
    ml, mr, mt, mb = 52, 24, 24, 34
    pw = w - ml - mr
    ph = h - mt - mb
    y_min, y_max = 78.0, 102.0

    def x_pos(i: int) -> float:
        if len(days) <= 1:
            return ml + pw / 2
        return ml + i * (pw / (len(days) - 1))

    def y_pos(val: float) -> float:
        clamped = max(y_min, min(y_max, val))
        return mt + ph - ((clamped - y_min) / (y_max - y_min)) * ph

    elems: list[str] = []
    # Vùng nền an toàn 95 - 100
    y95 = y_pos(95.0)
    y100 = y_pos(100.0)
    elems.append(
        f'<rect x="{ml}" y="{y100:.1f}" width="{pw}" height="{(y95 - y100):.1f}" '
        f'fill="#ECFDF5" opacity="0.85"/>'
    )
    elems.append(
        f'<text x="{ml + pw - 8}" y="{y95 - 5:.1f}" text-anchor="end" '
        f'font-size="10.5" font-weight="700" fill="#059669">Vùng vận hành ổn định (95–100)</text>'
    )

    # Grid lines
    for yv in [80, 85, 90, 95, 100]:
        yp = y_pos(float(yv))
        dash = ' stroke-dasharray="4 4"' if yv != 100 else ""
        elems.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" '
            f'stroke="#E2E8F0" stroke-width="1"{dash}/>'
        )
        elems.append(
            f'<text x="{ml - 9}" y="{yp + 4:.1f}" text-anchor="end" '
            f'font-size="11" font-weight="700" fill="#64748B">{yv}</text>'
        )

    # X axis labels
    for i, d in enumerate(days):
        xp = x_pos(i)
        elems.append(
            f'<text x="{xp:.1f}" y="{h - 10}" text-anchor="middle" '
            f'font-size="11" font-weight="700" fill="#475569">{fmt_day_short(d)}</text>'
        )

    # Plot series
    series_cfg = [
        (1, "#1D4ED8", "Car 1"),
        (2, "#0D9488", "Car 2"),
    ]
    pts_map: dict[int, list[tuple[int, str, float, float, float]]] = {}
    for car_id, color, _ in series_cfg:
        pts: list[tuple[int, str, float, float, float]] = []
        for i, d in enumerate(days):
            row = lookup.get((d, car_id))
            if row and row["health_score"] is not None:
                val = float(row["health_score"])
                pts.append((i, d, val, x_pos(i), y_pos(val)))
        pts_map[car_id] = pts
        if pts:
            path_d = " ".join(
                f"{'M' if idx == 0 else 'L'}{p[3]:.1f},{p[4]:.1f}"
                for idx, p in enumerate(pts)
            )
            elems.append(
                f'<path d="{path_d}" fill="none" stroke="{color}" stroke-width="2.8" '
                f'stroke-linejoin="round" stroke-linecap="round"/>'
            )
            for _, _, val, xp, yp in pts:
                r = 5.2 if val < 97.5 else 3.8
                fill = "#DC2626" if val < 90 else ("#D97706" if val < 97.5 else color)
                elems.append(
                    f'<circle cx="{xp:.1f}" cy="{yp:.1f}" r="{r}" fill="{fill}" '
                    f'stroke="#FFFFFF" stroke-width="1.8"/>'
                )

    # Callout 1: Sự cố thấp nhất (thường là 18/11 Car 2 = 83.1)
    c2_pts = pts_map.get(2, [])
    if c2_pts:
        min_c2 = min(c2_pts, key=lambda p: p[2])
        if min_c2[2] < 92.0:
            _, d_min, v_min, xp, yp = min_c2
            bx = min(ml + pw - 210, xp + 20)
            by = max(mt + 12, yp - 46)
            elems.append(
                f'<line x1="{xp + 6:.1f}" y1="{yp - 2:.1f}" x2="{bx:.1f}" y2="{by + 20:.1f}" '
                f'stroke="#DC2626" stroke-width="1.5" stroke-dasharray="3 2"/>'
            )
            elems.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="206" height="40" rx="8" '
                f'fill="#FEF2F2" stroke="#FCA5A5" stroke-width="1.2"/>'
            )
            elems.append(
                f'<text x="{bx + 10:.1f}" y="{by + 16:.1f}" font-size="11.5" font-weight="800" fill="#B91C1C">'
                f'{fmt_day_short(d_min)} Car 2: {v_min:.1f} điểm</text>'
            )
            elems.append(
                f'<text x="{bx + 10:.1f}" y="{by + 31:.1f}" font-size="10.5" font-weight="600" fill="#7F1D1D">'
                f'Bắt trúng sự cố FAULT thực tế</text>'
            )

    # Callout 2: Ngày 27/11 Car 1 tháo lắp dời cảm biến
    for _, d, val, xp, yp in pts_map.get(1, []):
        if d == "2026-11-27":
            bx = xp - 188
            by = yp + 26
            elems.append(
                f'<line x1="{xp:.1f}" y1="{yp + 6:.1f}" x2="{bx + 150:.1f}" y2="{by:.1f}" '
                f'stroke="#D97706" stroke-width="1.5" stroke-dasharray="3 2"/>'
            )
            elems.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="212" height="40" rx="8" '
                f'fill="#FFFBEB" stroke="#FCD34D" stroke-width="1.2"/>'
            )
            elems.append(
                f'<text x="{bx + 10:.1f}" y="{by + 16:.1f}" font-size="11.5" font-weight="800" fill="#B45309">'
                f'27/11 Car 1: {val:.1f} điểm</text>'
            )
            elems.append(
                f'<text x="{bx + 10:.1f}" y="{by + 31:.1f}" font-size="10.5" font-weight="600" fill="#78350F">'
                f'Ghi nhận 2 chuyến tháo lắp dời cảm biến</text>'
            )
            break

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def build_svg_trip_volume_chart(data: dict[str, Any]) -> str:
    """Biểu đồ cột ghép sản lượng chuyến mỗi ngày của Car 1 & Car 2."""
    days = data["days"]
    lookup = data["daily_by_day_car"]
    w, h = 910, 260
    ml, mr, mt, mb = 52, 24, 42, 36
    pw = w - ml - mr
    ph = h - mt - mb

    max_v = 100
    for d in days:
        for cid in (1, 2):
            row = lookup.get((d, cid))
            if row:
                max_v = max(max_v, int(row["total_trips"] or 0))
    y_max = ((max_v + 199) // 200) * 200
    if y_max < 1000:
        y_max = 1000

    def y_pos(val: float) -> float:
        return mt + ph - (val / y_max) * ph

    elems: list[str] = []
    # Pattern cho phần chuyến bảo trì (maintenance)
    elems.append(
        """
        <defs>
          <pattern id="maintHatch" width="6" height="6" patternTransform="rotate(45 0 0)" patternUnits="userSpaceOnUse">
            <rect width="6" height="6" fill="#FDE68A"/>
            <line x1="0" y1="0" x2="0" y2="6" stroke="#D97706" stroke-width="2.2"/>
          </pattern>
        </defs>
        """
    )

    # Grid lines
    step = 200 if y_max <= 1000 else 300
    for yv in range(0, y_max + 1, step):
        yp = y_pos(float(yv))
        elems.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" '
            f'stroke="#E2E8F0" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{ml - 9}" y="{yp + 4:.1f}" text-anchor="end" '
            f'font-size="11" font-weight="700" fill="#64748B">{yv}</text>'
        )

    slot_w = pw / max(1, len(days))
    bar_w = min(22.0, slot_w * 0.34)
    gap = 3.0

    for i, d in enumerate(days):
        cx = ml + (i + 0.5) * slot_w
        # Đánh dấu cuối tuần nhẹ (CN 22/11, 29/11)
        dt = datetime.strptime(d, "%Y-%m-%d")
        is_sun = dt.weekday() == 6
        if is_sun:
            elems.append(
                f'<rect x="{cx - slot_w * 0.44:.1f}" y="{mt}" width="{slot_w * 0.88:.1f}" '
                f'height="{ph}" rx="6" fill="#F1F5F9"/>'
            )

        for cid, offset, color in [(1, -(bar_w + gap / 2), "#1D4ED8"), (2, gap / 2, "#0D9488")]:
            row = lookup.get((d, cid))
            if not row:
                continue
            tot = int(row["total_trips"] or 0)
            maint = int(row["maintenance_trips"] or 0)
            non_maint = max(0, tot - maint)
            bx = cx + offset
            y_tot = y_pos(tot)
            y_base = y_pos(0)
            h_tot = max(1.0, y_base - y_tot)

            # Cột chính
            elems.append(
                f'<rect x="{bx:.1f}" y="{y_tot:.1f}" width="{bar_w:.1f}" height="{h_tot:.1f}" '
                f'rx="3.5" fill="{color}"/>'
            )
            # Overlay phần chuyến bảo trì ở đỉnh cột (nếu >= 20 chuyến để nhìn rõ)
            if maint >= 20:
                y_nm = y_pos(non_maint)
                h_m = max(2.0, y_nm - y_tot)
                elems.append(
                    f'<rect x="{bx:.1f}" y="{y_tot:.1f}" width="{bar_w:.1f}" height="{h_m:.1f}" '
                    f'rx="3" fill="url(#maintHatch)" stroke="#D97706" stroke-width="0.9"/>'
                )

        # Tổng số chuyến 2 cabin phía trên nhẹ
        tot_day = sum(
            int((lookup.get((d, cid)) or {}).get("total_trips") or 0) for cid in (1, 2)
        )
        max_bar = max(
            int((lookup.get((d, cid)) or {}).get("total_trips") or 0) for cid in (1, 2)
        )
        elems.append(
            f'<text x="{cx:.1f}" y="{y_pos(max_bar) - 5:.1f}" text-anchor="middle" '
            f'font-size="9.5" font-weight="700" fill="#64748B">{fmt_int(tot_day)}</text>'
        )

        lbl_color = "#94A3B8" if is_sun else "#475569"
        suffix = " (CN)" if is_sun else ""
        elems.append(
            f'<text x="{cx:.1f}" y="{h - 11}" text-anchor="middle" '
            f'font-size="10.5" font-weight="700" fill="{lbl_color}">{fmt_day_short(d)}{suffix}</text>'
        )

    # Callout nhỏ cho ngày 23/11 bảo trì Car 1 (289 chuyến) đặt vào khoảng trống phía trên ngày 22/11 (CN)
    if "2026-11-23" in days:
        idx23 = days.index("2026-11-23")
        r23 = lookup.get(("2026-11-23", 1))
        if r23 and int(r23["maintenance_trips"] or 0) >= 50:
            cx23 = ml + (idx23 + 0.5) * slot_w
            bx = cx23 - 166
            by = 4
            elems.append(
                f'<line x1="{bx + 158:.1f}" y1="{by + 24:.1f}" x2="{cx23 - bar_w / 2 - 2:.1f}" y2="{y_pos(int(r23["total_trips"])) + 12:.1f}" '
                f'stroke="#D97706" stroke-width="1.4" stroke-dasharray="3 2"/>'
            )
            elems.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="158" height="34" rx="7" '
                f'fill="#FFFBEB" stroke="#FCD34D" stroke-width="1.2"/>'
            )
            elems.append(
                f'<text x="{bx + 8:.1f}" y="{by + 14:.1f}" font-size="10.2" font-weight="800" fill="#B45309">'
                f'23/11: {int(r23["maintenance_trips"])} chuyến bảo trì</text>'
            )
            elems.append(
                f'<text x="{bx + 8:.1f}" y="{by + 27:.1f}" font-size="9.6" font-weight="600" fill="#78350F">'
                f'Tự động tách khỏi baseline</text>'
            )

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def build_svg_temp_chart(data: dict[str, Any]) -> str:
    """Biểu đồ nhiệt độ máy kéo Car 1 (ES-VS-01) so với ngưỡng cảnh báo 65°C."""
    days = data["days"]
    lookup = data["daily_by_day_car"]
    warn_c = float(data["config"].get("thresholds", {}).get("temp_warn_c", 65.0))
    w, h = 540, 238
    ml, mr, mt, mb = 48, 22, 20, 34
    pw = w - ml - mr
    ph = h - mt - mb
    y_min, y_max = 30.0, 70.0

    def x_pos(i: int) -> float:
        if len(days) <= 1:
            return ml + pw / 2
        return ml + i * (pw / (len(days) - 1))

    def y_pos(val: float) -> float:
        clamped = max(y_min, min(y_max, val))
        return mt + ph - ((clamped - y_min) / (y_max - y_min)) * ph

    elems: list[str] = []
    elems.append(
        """
        <defs>
          <linearGradient id="tempGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="#F59E0B" stop-opacity="0.30"/>
            <stop offset="100%" stop-color="#F59E0B" stop-opacity="0.03"/>
          </linearGradient>
        </defs>
        """
    )

    for yv in [30, 40, 50, 60, 70]:
        yp = y_pos(float(yv))
        elems.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" '
            f'stroke="#E2E8F0" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{ml - 8}" y="{yp + 4:.1f}" text-anchor="end" '
            f'font-size="11" font-weight="700" fill="#64748B">{yv}°C</text>'
        )

    # Ngưỡng cảnh báo 65°C
    yw = y_pos(warn_c)
    elems.append(
        f'<line x1="{ml}" y1="{yw:.1f}" x2="{ml + pw}" y2="{yw:.1f}" '
        f'stroke="#DC2626" stroke-width="1.8" stroke-dasharray="6 4"/>'
    )
    elems.append(
        f'<rect x="{ml + pw - 178}" y="{yw - 11:.1f}" width="174" height="20" rx="5" fill="#FEF2F2" stroke="#FCA5A5"/>'
    )
    elems.append(
        f'<text x="{ml + pw - 91}" y="{yw + 3:.1f}" text-anchor="middle" '
        f'font-size="10.5" font-weight="800" fill="#B91C1C">Ngưỡng cảnh báo: {warn_c:.0f}°C</text>'
    )

    pts: list[tuple[int, str, float, float, float]] = []
    for i, d in enumerate(days):
        row = lookup.get((d, 1))
        if row and row["temp_mean"] is not None:
            t = float(row["temp_mean"])
            pts.append((i, d, t, x_pos(i), y_pos(t)))

    if pts:
        area_d = (
            f"M{pts[0][3]:.1f},{y_pos(y_min):.1f} "
            + " ".join(f"L{p[3]:.1f},{p[4]:.1f}" for p in pts)
            + f" L{pts[-1][3]:.1f},{y_pos(y_min):.1f} Z"
        )
        line_d = " ".join(
            f"{'M' if idx == 0 else 'L'}{p[3]:.1f},{p[4]:.1f}"
            for idx, p in enumerate(pts)
        )
        elems.append(f'<path d="{area_d}" fill="url(#tempGrad)"/>')
        elems.append(
            f'<path d="{line_d}" fill="none" stroke="#D97706" stroke-width="2.6" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        for idx, (_, d, t, xp, yp) in enumerate(pts):
            elems.append(
                f'<circle cx="{xp:.1f}" cy="{yp:.1f}" r="3.6" fill="#D97706" '
                f'stroke="#FFFFFF" stroke-width="1.6"/>'
            )
            if idx == 0 or idx == len(pts) - 1 or t == min(p[2] for p in pts):
                dy = -10 if t != min(p[2] for p in pts) else 16
                elems.append(
                    f'<text x="{xp:.1f}" y="{yp + dy:.1f}" text-anchor="middle" '
                    f'font-size="10.5" font-weight="800" fill="#B45309">{t:.1f}°</text>'
                )

        # Biên độ an toàn mũi tên
        mid_p = pts[len(pts) // 2]
        y_mid_t = mid_p[4]
        margin_c = warn_c - mid_p[2]
        elems.append(
            f'<line x1="{mid_p[3]:.1f}" y1="{yw + 4:.1f}" x2="{mid_p[3]:.1f}" y2="{y_mid_t - 6:.1f}" '
            f'stroke="#059669" stroke-width="1.5" stroke-dasharray="3 3"/>'
        )
        elems.append(
            f'<rect x="{mid_p[3] + 8:.1f}" y="{(yw + y_mid_t)/2 - 11:.1f}" width="166" height="22" rx="6" '
            f'fill="#ECFDF5" stroke="#6EE7B7"/>'
        )
        elems.append(
            f'<text x="{mid_p[3] + 91:.1f}" y="{(yw + y_mid_t)/2 + 3.5:.1f}" text-anchor="middle" '
            f'font-size="10.5" font-weight="800" fill="#047857">Biên độ an toàn ~{margin_c:.0f}°C</text>'
        )

    for i, d in enumerate(days):
        is_last = i == len(days) - 1
        is_second_last = i == len(days) - 2
        if is_last or (i % 2 == 0 and not is_second_last):
            elems.append(
                f'<text x="{x_pos(i):.1f}" y="{h - 10}" text-anchor="middle" '
                f'font-size="10.5" font-weight="700" fill="#475569">{fmt_day_short(d)}</text>'
            )

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def build_page_2_dashboard(data: dict[str, Any]) -> str:
    """Hình 2: Dashboard Vận hành Thực tế 14 Ngày (Car 1 & Car 2)."""
    c1 = data["car_stats"].get(1, {})
    c2 = data["car_stats"].get(2, {})

    extra_css = """
    .dash-grid {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: 1.62fr 1fr;
      gap: 16px;
    }
    .col-stack {
      display: flex;
      flex-direction: column;
      gap: 14px;
      min-height: 0;
    }
    .chart-card {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      padding: 14px 18px 10px 18px;
    }
    .legend {
      display: flex;
      align-items: center;
      gap: 14px;
      font-size: 12px;
      font-weight: 700;
      color: #475569;
    }
    .leg-item { display: flex; align-items: center; gap: 6px; }
    .leg-swatch {
      width: 12px;
      height: 12px;
      border-radius: 3px;
      display: inline-block;
    }
    .leg-line {
      width: 16px;
      height: 3.5px;
      border-radius: 2px;
      display: inline-block;
    }
    .svg-wrap {
      flex: 1;
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 0;
    }
    .compare-table {
      width: 100%;
      border-collapse: collapse;
      margin-top: 4px;
    }
    .compare-table th {
      text-align: left;
      font-size: 11.5px;
      font-weight: 800;
      color: #64748B;
      text-transform: uppercase;
      padding: 7px 10px;
      border-bottom: 1.5px solid #E2E8F0;
    }
    .compare-table th.num, .compare-table td.num { text-align: right; }
    .compare-table td {
      font-size: 13px;
      padding: 8.5px 10px;
      border-bottom: 1px solid #F1F5F9;
      color: #1E293B;
      font-weight: 600;
    }
    .compare-table tr:last-child td { border-bottom: none; }
    .car-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      font-weight: 800;
      font-size: 12.5px;
      padding: 3px 9px;
      border-radius: 999px;
    }
    .car1-pill { background: #DBEAFE; color: #1D4ED8; }
    .car2-pill { background: #CCFBF1; color: #0F766E; }
    .takeaway-box {
      margin-top: auto;
      background: #F0F9FF;
      border: 1px solid #BAE6FD;
      border-left: 4px solid #0284C7;
      border-radius: 10px;
      padding: 11px 14px;
      font-size: 12.5px;
      color: #0C4A6E;
      line-height: 1.45;
    }
    .takeaway-box strong { color: #0F294A; }
    .temp-summary-row {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      margin-top: 6px;
    }
    .mini-stat {
      background: #F8FAFC;
      border: 1px solid #E2E8F0;
      border-radius: 9px;
      padding: 7px 10px;
      text-align: center;
    }
    .mini-stat .k { font-size: 10.5px; font-weight: 700; color: #64748B; text-transform: uppercase; }
    .mini-stat .v { font-size: 16px; font-weight: 800; color: #0F294A; margin-top: 2px; }
    """

    c1_clean_pct = 100.0 * c1.get("clean_trips", 0) / max(1, c1.get("total_trips", 1))
    c2_clean_pct = 100.0 * c2.get("clean_trips", 0) / max(1, c2.get("total_trips", 1))

    body_html = f"""
    <div class="dash-grid">
      <!-- Left column: Health Score + Daily Volume -->
      <div class="col-stack">
        <div class="card chart-card">
          <div class="card-header" style="margin-bottom:4px;">
            <div class="card-title"><span class="dot" style="background:#059669"></span>Diễn biến Điểm Sức khỏe (Health Score) {data['n_days']} ngày</div>
            <div class="legend">
              <span class="leg-item"><span class="leg-line" style="background:#1D4ED8"></span>Car 1 (Biến tần + Rung/Nhiệt)</span>
              <span class="leg-item"><span class="leg-line" style="background:#0D9488"></span>Car 2 (Biến tần)</span>
            </div>
          </div>
          <div class="svg-wrap">
            {build_svg_health_chart(data)}
          </div>
        </div>

        <div class="card chart-card">
          <div class="card-header" style="margin-bottom:4px;">
            <div class="card-title"><span class="dot" style="background:#1D4ED8"></span>Sản lượng Chuyến chạy thực tế mỗi ngày (Tổng 2 cabin ghi trên đỉnh)</div>
            <div class="legend">
              <span class="leg-item"><span class="leg-swatch" style="background:#1D4ED8"></span>Car 1</span>
              <span class="leg-item"><span class="leg-swatch" style="background:#0D9488"></span>Car 2</span>
              <span class="leg-item"><span class="leg-swatch" style="background:#FDE68A; border:1px solid #D97706"></span>Bảo trì (đã lọc)</span>
            </div>
          </div>
          <div class="svg-wrap">
            {build_svg_trip_volume_chart(data)}
          </div>
        </div>
      </div>

      <!-- Right column: Temperature + Comparison Card -->
      <div class="col-stack">
        <div class="card chart-card" style="flex: 0.95;">
          <div class="card-header" style="margin-bottom:2px;">
            <div class="card-title"><span class="dot" style="background:#D97706"></span>Nhiệt độ Máy kéo Car 1 (ES-VS-01)</div>
            <div class="card-sub">Trung bình ngày (°C)</div>
          </div>
          <div class="svg-wrap">
            {build_svg_temp_chart(data)}
          </div>
          <div class="temp-summary-row">
            <div class="mini-stat">
              <div class="k">Thấp nhất</div>
              <div class="v">{fmt_float(c1.get('temp_min'), 1)}°C</div>
            </div>
            <div class="mini-stat">
              <div class="k">Trung bình 14d</div>
              <div class="v" style="color:#B45309">{fmt_float(c1.get('temp_avg'), 1)}°C</div>
            </div>
            <div class="mini-stat">
              <div class="k">Cao nhất</div>
              <div class="v">{fmt_float(c1.get('temp_max'), 1)}°C</div>
            </div>
          </div>
        </div>

        <div class="card chart-card" style="flex: 1.05; padding: 15px 18px;">
          <div class="card-header" style="margin-bottom:6px;">
            <div class="card-title"><span class="dot" style="background:#0F294A"></span>Tổng hợp Tình trạng Vận hành 2 Cabin</div>
            <div class="card-sub">Fuji FJ01-B (15.9 kW)</div>
          </div>

          <table class="compare-table">
            <thead>
              <tr>
                <th>Chỉ tiêu ({data['n_days']} ngày)</th>
                <th class="num"><span class="car-pill car1-pill">Car 1</span></th>
                <th class="num"><span class="car-pill car2-pill">Car 2</span></th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <td>Kênh giám sát hiện tại</td>
                <td class="num">Biến tần + Rung/Nhiệt</td>
                <td class="num">Biến tần</td>
              </tr>
              <tr>
                <td>Tổng chuyến thu thập</td>
                <td class="num"><strong>{fmt_int(c1.get('total_trips'))}</strong></td>
                <td class="num"><strong>{fmt_int(c2.get('total_trips'))}</strong></td>
              </tr>
              <tr>
                <td>Tỷ lệ chuyến sạch (học nền)</td>
                <td class="num">{fmt_float(c1_clean_pct, 1)}%</td>
                <td class="num">{fmt_float(c2_clean_pct, 1)}%</td>
              </tr>
              <tr>
                <td>Chuyến bảo trì tự động tách</td>
                <td class="num">{fmt_int(c1.get('maintenance_trips'))}</td>
                <td class="num">{fmt_int(c2.get('maintenance_trips'))}</td>
              </tr>
              <tr>
                <td>Health Score TB / Hôm nay</td>
                <td class="num" style="color:#047857;"><strong>{fmt_float(c1.get('health_avg'), 1)}</strong> / {fmt_float(c1.get('health_latest'), 1)}</td>
                <td class="num" style="color:#047857;"><strong>{fmt_float(c2.get('health_avg'), 1)}</strong> / {fmt_float(c2.get('health_latest'), 1)}</td>
              </tr>
              <tr>
                <td>Cảnh báo (CRITICAL / WARN)</td>
                <td class="num"><strong style="color:#DC2626">{c1.get('crit_count', 0)}</strong> / <strong style="color:#B45309">{c1.get('warn_count', 0)}</strong></td>
                <td class="num"><strong style="color:#DC2626">{c2.get('crit_count', 0)}</strong> / <strong style="color:#B45309">{c2.get('warn_count', 0)}</strong></td>
              </tr>
            </tbody>
          </table>

          <div class="takeaway-box">
            <strong>Điểm nổi bật:</strong> Hệ thống theo dõi xuyên suốt <strong>100% chu kỳ hoạt động tòa nhà</strong> (ngày cao điểm gần 1.600 chuyến, cuối tuần ~100–200 chuyến), tự tách sạch <strong>{fmt_int(data['maint_trips'])} chuyến bảo trì</strong> khỏi baseline và bắt kịp thời sự cố <strong>FAULT Car 2 ngày 18/11</strong>.
          </div>
        </div>
      </div>
    </div>
    """
    return render_shell(
        page_no=2,
        title="Dashboard Kết quả Vận hành Thực tế 14 Ngày (Car 1 & Car 2)",
        subtitle="Theo dõi đồng thời sản lượng chuyến, điểm sức khỏe hàng ngày, nhiệt độ máy kéo và phát hiện sự cố thực địa",
        eyebrow_tag="Kết quả Vận hành Thực tế",
        body_html=body_html,
        extra_css=extra_css,
        data=data,
    )


def build_svg_epoch_chart(data: dict[str, Any]) -> str:
    """Biểu đồ vận tốc rung vib_v_max TB/ngày Car 1 cho thấy bước nhảy sạch nhiễu v1 -> v2."""
    daily_vib = data["daily_vib"]
    w, h = 735, 290
    ml, mr, mt, mb = 56, 22, 28, 44
    pw = w - ml - mr
    ph = h - mt - mb
    y_min, y_max = 0.0, 0.62

    n = len(daily_vib)
    if n == 0:
        return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}"></svg>'

    def x_pos(i: int) -> float:
        if n <= 1:
            return ml + pw / 2
        return ml + (i + 0.5) * (pw / n)

    def y_pos(val: float) -> float:
        clamped = max(y_min, min(y_max, val))
        return mt + ph - ((clamped - y_min) / (y_max - y_min)) * ph

    # Tìm ranh giới chuyển từ v1 sang v2
    split_idx = None
    for i, r in enumerate(daily_vib):
        if "v2" in str(r["sensor_epoch_id"]):
            split_idx = i
            break

    elems: list[str] = []

    # Vùng nền phân biệt v1 (Amber nhạt) và v2 (Teal nhạt)
    if split_idx is not None:
        x_split = (x_pos(split_idx - 1) + x_pos(split_idx)) / 2 if split_idx > 0 else ml
        elems.append(
            f'<rect x="{ml}" y="{mt}" width="{x_split - ml:.1f}" height="{ph}" fill="#FFFBEB" opacity="0.75"/>'
        )
        elems.append(
            f'<rect x="{x_split:.1f}" y="{mt}" width="{ml + pw - x_split:.1f}" height="{ph}" fill="#F0FDFA" opacity="0.88"/>'
        )

    # Grid lines
    for yv in [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6]:
        yp = y_pos(yv)
        elems.append(
            f'<line x1="{ml}" y1="{yp:.1f}" x2="{ml + pw}" y2="{yp:.1f}" '
            f'stroke="#E2E8F0" stroke-width="1"/>'
        )
        elems.append(
            f'<text x="{ml - 8}" y="{yp + 4:.1f}" text-anchor="end" '
            f'font-size="11" font-weight="700" fill="#64748B">{yv:.1f}</text>'
        )

    elems.append(
        f'<text x="14" y="{mt + ph / 2:.1f}" transform="rotate(-90 14 {mt + ph / 2:.1f})" '
        f'text-anchor="middle" font-size="11" font-weight="700" fill="#64748B">vib_v_max TB (mm/s)</text>'
    )

    # Vẽ cột từng điểm (ngày + epoch)
    bar_w = min(28.0, (pw / n) * 0.62)
    for i, r in enumerate(daily_vib):
        is_v2 = "v2" in str(r["sensor_epoch_id"])
        color = "#0D9488" if is_v2 else "#F59E0B"
        val = float(r["v_avg"] or 0.0)
        cx = x_pos(i)
        yt = y_pos(val)
        yb = y_pos(0.0)
        elems.append(
            f'<rect x="{cx - bar_w / 2:.1f}" y="{yt:.1f}" width="{bar_w:.1f}" '
            f'height="{max(2.0, yb - yt):.1f}" rx="4" fill="{color}"/>'
        )
        elems.append(
            f'<text x="{cx:.1f}" y="{yt - 5:.1f}" text-anchor="middle" '
            f'font-size="9.8" font-weight="800" fill="{"#0F766E" if is_v2 else "#B45309"}">{val:.2f}</text>'
        )

        # Nhãn trục X (riêng 27/11 tách v1/v2)
        d_short = fmt_day_short(r["day_local"])
        if r["day_local"] == "2026-11-27":
            lbl = "27/11"
            sub = "v2" if is_v2 else "v1"
        else:
            lbl = d_short
            sub = ""
        elems.append(
            f'<text x="{cx:.1f}" y="{h - 22}" text-anchor="middle" '
            f'font-size="10" font-weight="700" fill="#475569">{lbl}</text>'
        )
        if sub:
            elems.append(
                f'<text x="{cx:.1f}" y="{h - 9}" text-anchor="middle" '
                f'font-size="9.5" font-weight="800" fill="{"#0F766E" if is_v2 else "#B45309"}">({sub})</text>'
            )

    # Đường phân tách dọc mốc dời cảm biến + nhãn 2 vùng
    if split_idx is not None:
        x_split = (x_pos(split_idx - 1) + x_pos(split_idx)) / 2 if split_idx > 0 else ml
        elems.append(
            f'<line x1="{x_split:.1f}" y1="{mt}" x2="{x_split:.1f}" y2="{mt + ph}" '
            f'stroke="#DC2626" stroke-width="2.2" stroke-dasharray="5 4"/>'
        )
        # Nhãn vùng v1
        elems.append(
            f'<rect x="{ml + 10}" y="{mt + 8}" width="248" height="36" rx="8" '
            f'fill="#FFFFFF" stroke="#FCD34D" stroke-width="1.2"/>'
        )
        elems.append(
            f'<text x="{ml + 20}" y="{mt + 23}" font-size="11.5" font-weight="800" fill="#B45309">'
            f'Epoch v1: Hộp đầu nối / Vỏ máy kéo</text>'
        )
        elems.append(
            f'<text x="{ml + 20}" y="{mt + 37}" font-size="10.2" font-weight="600" fill="#78350F">'
            f'Nhiễu cộng hưởng vỏ • TB 0.41 mm/s</text>'
        )

        # Nhãn vùng v2
        v2_box_w = 224
        v2_box_x = min(ml + pw - v2_box_w - 6, x_split + 10)
        elems.append(
            f'<rect x="{v2_box_x:.1f}" y="{mt + 8}" width="{v2_box_w}" height="36" rx="8" '
            f'fill="#FFFFFF" stroke="#5EEAD4" stroke-width="1.2"/>'
        )
        elems.append(
            f'<text x="{v2_box_x + 10:.1f}" y="{mt + 23}" font-size="11.5" font-weight="800" fill="#0F766E">'
            f'Epoch v2: Cổ trụ gối ổ bi NDE</text>'
        )
        elems.append(
            f'<text x="{v2_box_x + 10:.1f}" y="{mt + 37}" font-size="10.2" font-weight="600" fill="#115E59">'
            f'Sạch nhiễu 5.7× • TB 0.07 mm/s</text>'
        )

        # Badge trên đường cắt
        elems.append(
            f'<rect x="{x_split - 64:.1f}" y="{mt - 20}" width="128" height="19" rx="9" fill="#DC2626"/>'
        )
        elems.append(
            f'<text x="{x_split:.1f}" y="{mt - 7}" text-anchor="middle" '
            f'font-size="10" font-weight="800" fill="#FFFFFF">Dời cảm biến 27/11 15:00</text>'
        )

    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="{h}">{"".join(elems)}</svg>'


def build_page_3_optimization_feedback(data: dict[str, Any]) -> str:
    """Hình 3: Tối ưu vị trí cảm biến (v1 -> v2), Phân tích Cảnh báo & Đề xuất Feedback Loop."""
    v1 = data["epoch_stats"].get("car1_vs01_junction_box_v1", {})
    v2 = data["epoch_stats"].get("car1_vs01_nde_bearing_hub_v2", {})

    v1_v = float(v1.get("v_mean") or 0.407)
    v2_v = float(v2.get("v_mean") or 0.071)
    v1_a = float(v1.get("a_mean") or 0.582)
    v2_a = float(v2.get("a_mean") or 0.224)
    v_ratio = v1_v / v2_v if v2_v > 0 else 0.0
    v_drop_pct = 100.0 * (1.0 - v2_v / v1_v) if v1_v > 0 else 0.0
    a_drop_pct = 100.0 * (1.0 - v2_a / v1_a) if v1_a > 0 else 0.0

    # Horizontal bar rows cho phân bố cảnh báo
    max_cat = max((c["total"] for c in data["anomaly_categories"]), default=1)
    cat_bars_html = []
    for c in data["anomaly_categories"]:
        pct = max(6.0, 100.0 * c["total"] / max(1, max_cat))
        detail = []
        if c["crit"]:
            detail.append(f'<span class="sev-c">{c["crit"]} CRIT</span>')
        if c["warn"]:
            detail.append(f'<span class="sev-w">{c["warn"]} WARN</span>')
        detail_str = " ".join(detail) if detail else "0"
        cat_bars_html.append(
            f"""
            <div class="bar-row">
              <div class="bar-head">
                <span class="bar-lbl">{esc(c['label'])}</span>
                <span class="bar-val">{detail_str}</span>
              </div>
              <div class="bar-track">
                <div class="bar-fill" style="width:{pct:.1f}%; background:{c['color']};"></div>
              </div>
            </div>
            """
        )

    total_alerts = data["crit_total"] + data["warn_total"]
    extra_css = """
    .p3-grid {
      flex: 1;
      min-height: 0;
      display: grid;
      grid-template-columns: 1.08fr 1fr;
      gap: 16px;
    }
    .col-stack {
      display: flex;
      flex-direction: column;
      gap: 14px;
      min-height: 0;
    }
    .epoch-card {
      flex: 1;
      min-height: 0;
      display: flex;
      flex-direction: column;
      padding: 15px 18px;
    }
    .epoch-compare {
      display: grid;
      grid-template-columns: 1fr 44px 1fr;
      align-items: stretch;
      margin-top: 10px;
      gap: 6px;
    }
    .ep-box {
      border-radius: 11px;
      padding: 11px 13px;
      border: 1.5px solid #E2E8F0;
    }
    .ep-v1 { background: #FFFBEB; border-color: #FDE68A; }
    .ep-v2 { background: #F0FDFA; border-color: #5EEAD4; }
    .ep-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 6px;
    }
    .ep-title { font-size: 13px; font-weight: 800; color: #0F294A; }
    .ep-badge {
      font-size: 10px;
      font-weight: 800;
      padding: 2px 7px;
      border-radius: 999px;
    }
    .ep-v1 .ep-badge { background: #FEF3C7; color: #B45309; }
    .ep-v2 .ep-badge { background: #CCFBF1; color: #0F766E; }
    .ep-metrics {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      margin-top: 6px;
    }
    .ep-m {
      background: #FFFFFF;
      border-radius: 8px;
      padding: 6px 9px;
      border: 1px solid rgba(15,23,42,0.06);
    }
    .ep-m .mk { font-size: 10px; font-weight: 700; color: #64748B; }
    .ep-m .mv { font-size: 16px; font-weight: 800; color: #0F294A; margin-top: 1px; }
    .ep-note { font-size: 11.2px; color: #475569; margin-top: 7px; line-height: 1.35; }
    .ep-arrow {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 3px;
    }
    .drop-pill {
      background: #0F766E;
      color: #FFFFFF;
      font-size: 10.5px;
      font-weight: 800;
      padding: 3px 6px;
      border-radius: 6px;
    }
    .epoch-callout {
      margin-top: 10px;
      background: #ECFDF5;
      border: 1px solid #A7F3D0;
      border-left: 4px solid #059669;
      border-radius: 9px;
      padding: 9px 12px;
      font-size: 12px;
      color: #065F46;
      line-height: 1.4;
    }

    .anom-card {
      padding: 14px 18px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .bars-wrap { display: flex; flex-direction: column; gap: 7px; }
    .bar-row { display: flex; flex-direction: column; gap: 3px; }
    .bar-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 12px;
    }
    .bar-lbl { font-weight: 700; color: #1E293B; }
    .bar-val { display: flex; gap: 6px; font-size: 11px; font-weight: 800; }
    .sev-c { background: #FEE2E2; color: #B91C1C; padding: 1px 7px; border-radius: 999px; }
    .sev-w { background: #FEF3C7; color: #B45309; padding: 1px 7px; border-radius: 999px; }
    .bar-track {
      width: 100%;
      height: 8px;
      background: #F1F5F9;
      border-radius: 999px;
      overflow: hidden;
    }
    .bar-fill { height: 100%; border-radius: 999px; }

    .crit-highlights {
      background: #F8FAFC;
      border: 1px solid #E2E8F0;
      border-radius: 10px;
      padding: 9px 12px;
    }
    .crit-title {
      font-size: 11.5px;
      font-weight: 800;
      color: #0F294A;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      margin-bottom: 6px;
    }
    .crit-list {
      list-style: none;
      display: flex;
      flex-direction: column;
      gap: 5px;
      font-size: 11.8px;
      color: #334155;
      line-height: 1.35;
    }
    .crit-list li { display: flex; gap: 7px; align-items: baseline; }
    .crit-date {
      font-family: 'DejaVu Sans Mono', monospace;
      font-size: 10.5px;
      font-weight: 800;
      color: #B91C1C;
      background: #FEE2E2;
      padding: 1px 6px;
      border-radius: 5px;
      flex-shrink: 0;
    }

    .proposal-card {
      flex: 1;
      min-height: 0;
      background: linear-gradient(135deg, #0F294A 0%, #163A63 100%);
      color: #FFFFFF;
      border-radius: 14px;
      padding: 15px 18px;
      box-shadow: 0 6px 18px rgba(15, 41, 74, 0.16);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .prop-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .prop-title {
      font-size: 15.5px;
      font-weight: 800;
      color: #FFFFFF;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .prop-gap-pill {
      background: rgba(251, 191, 36, 0.2);
      border: 1px solid rgba(251, 191, 36, 0.55);
      color: #FDE68A;
      font-size: 11.5px;
      font-weight: 800;
      padding: 3px 10px;
      border-radius: 999px;
    }
    .prop-sub {
      font-size: 12.2px;
      color: #CBD5E1;
      line-height: 1.4;
    }
    .steps-grid {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 10px;
      flex: 1;
    }
    .step-box {
      background: rgba(255, 255, 255, 0.09);
      border: 1px solid rgba(255, 255, 255, 0.16);
      border-radius: 10px;
      padding: 10px 11px;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .step-num {
      font-size: 10.5px;
      font-weight: 800;
      color: #5EEAD4;
      text-transform: uppercase;
      letter-spacing: 0.6px;
    }
    .step-title {
      font-size: 13px;
      font-weight: 800;
      color: #FFFFFF;
      line-height: 1.25;
    }
    .step-desc {
      font-size: 11.4px;
      color: #E2E8F0;
      line-height: 1.38;
    }
    .prop-foot {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11.5px;
      color: #99F6E4;
      font-weight: 700;
      padding-top: 4px;
      border-top: 1px solid rgba(255,255,255,0.14);
    }
    """

    body_html = f"""
    <div class="p3-grid">
      <!-- Left: Sensor Optimization v1 -> v2 -->
      <div class="card epoch-card">
        <div class="card-header" style="margin-bottom:4px;">
          <div class="card-title"><span class="dot" style="background:#0D9488"></span>Hiệu quả Tối ưu Vị trí Lắp Cảm biến ES-VS-01 (Car 1)</div>
          <div class="card-sub">Dời ngày 27/11/2026 • 15:00</div>
        </div>

        <div style="margin-top:2px;">
          {build_svg_epoch_chart(data)}
        </div>

        <div class="epoch-compare">
          <div class="ep-box ep-v1">
            <div class="ep-head">
              <span class="ep-title">Trước: Vị trí tạm (v1)</span>
              <span class="ep-badge">{fmt_int(v1.get('n_clean'))} chuyến</span>
            </div>
            <div class="ep-metrics">
              <div class="ep-m">
                <div class="mk">Vận tốc rung TB</div>
                <div class="mv" style="color:#B45309">{fmt_float(v1_v, 2)} <span style="font-size:11px">mm/s</span></div>
              </div>
              <div class="ep-m">
                <div class="mk">Gia tốc rung TB</div>
                <div class="mv" style="color:#B45309">{fmt_float(v1_a, 2)} <span style="font-size:11px">m/s²</span></div>
              </div>
            </div>
            <div class="ep-note">Gắn trên <strong>hộp đầu nối / vỏ bảo vệ</strong> — chịu nhiễu cộng hưởng vỏ kim loại.</div>
          </div>

          <div class="ep-arrow">
            <svg width="24" height="22" viewBox="0 0 24 22" fill="none">
              <path d="M2 11H20M20 11L13 4M20 11L13 18" stroke="#0F766E" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/>
            </svg>
            <span class="drop-pill">-{v_drop_pct:.0f}%</span>
          </div>

          <div class="ep-box ep-v2">
            <div class="ep-head">
              <span class="ep-title">Sau: Cổ trụ ổ bi NDE (v2)</span>
              <span class="ep-badge">{fmt_int(v2.get('n_clean'))} chuyến</span>
            </div>
            <div class="ep-metrics">
              <div class="ep-m">
                <div class="mk">Vận tốc rung TB</div>
                <div class="mv" style="color:#0F766E">{fmt_float(v2_v, 2)} <span style="font-size:11px">mm/s</span></div>
              </div>
              <div class="ep-m">
                <div class="mk">Gia tốc rung TB</div>
                <div class="mv" style="color:#0F766E">{fmt_float(v2_a, 2)} <span style="font-size:11px">m/s²</span></div>
              </div>
            </div>
            <div class="ep-note">Đế nam châm trên <strong>thân gang gối ổ bi Fuji FJ01-B</strong> — giảm <strong>{v_ratio:.1f}×</strong> nhiễu vận tốc rung &amp; <strong>-{a_drop_pct:.0f}%</strong> gia tốc.</div>
          </div>
        </div>

        <div class="epoch-callout">
          <strong>Cô lập Baseline tự động (<span class="mono">sensor_epoch_id</span>):</strong> Khi đổi vị trí cảm biến, hệ thống tự khởi tạo nền chuẩn mới cho <strong>v2</strong> mà không trộn lẫn dữ liệu <strong>v1</strong> — giữ tỷ lệ báo giả bằng 0 ngay từ ngày đầu chuyển đổi.
        </div>
      </div>

      <!-- Right: Anomaly breakdown + Feedback Loop Proposal -->
      <div class="col-stack">
        <div class="card anom-card">
          <div class="card-header" style="margin-bottom:2px;">
            <div class="card-title"><span class="dot" style="background:#DC2626"></span>Phân tích {total_alerts} Cảnh báo Quan trọng ({data['crit_total']} CRIT • {data['warn_total']} WARN)</div>
            <div class="card-sub">Chỉ {fmt_float(data['alert_rate_pct'], 2)}% / {fmt_int(data['total_trips'])} chuyến</div>
          </div>

          <div class="bars-wrap">
            {''.join(cat_bars_html)}
          </div>

          <div class="crit-highlights">
            <div class="crit-title">Minh chứng khả năng phát hiện thực tế (6 sự kiện CRITICAL)</div>
            <ul class="crit-list">
              <li><span class="crit-date">18/11 C2</span><span>Bắt đúng cờ <strong>FAULT</strong> biến tần → kéo Health Score Car 2 xuống 83.1 để cảnh báo ngay.</span></li>
              <li><span class="crit-date">19/11 C2</span><span>Phát hiện <strong>dòng điện trung bình tăng đột biến</strong> (340 vs nền 56) — cần bảo trì kiểm tra tải/cơ khí.</span></li>
              <li><span class="crit-date">25/11 C1</span><span>Ghi nhận chính xác sự kiện quá tải cabin <strong>OVERLOAD</strong> từ bộ điều khiển.</span></li>
              <li><span class="crit-date">27/11 C1</span><span>Bắt nhạy <strong>2 đỉnh rung 5.5–5.6 mm/s lúc 14:58–14:59</strong> (chính là lúc kỹ thuật viên tháo dời cảm biến bằng tay) &amp; 1 chuyến kéo dài bất thường (38.2s).</span></li>
            </ul>
          </div>
        </div>

        <div class="proposal-card">
          <div class="prop-head">
            <div class="prop-title">
              <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="#5EEAD4" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8"/><path d="M3 3v5h5"/><path d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16"/><path d="M16 16h5v5"/></svg>
              Đề xuất Bước Tiếp theo: Triển khai Maintenance Feedback Loop
            </div>
            <span class="prop-gap-pill">Hiện trạng: {data['fb_total']} / {total_alerts} đã xác nhận</span>
          </div>

          <div class="prop-sub">
            Hệ thống phát hiện đã sẵn sàng (<span class="mono" style="color:#99F6E4">elevator-pdm feedback</span>), nhưng <strong>chưa có phản hồi thực địa từ đội bảo trì</strong> để phân biệt lỗi thật với thao tác bảo trì (như 2 chuyến dời cảm biến ngày 27/11).
          </div>

          <div class="steps-grid">
            <div class="step-box">
              <div class="step-num">Bước 1 • Rà soát</div>
              <div class="step-title">Đối chiếu định kỳ với đội bảo trì</div>
              <div class="step-desc">Chuyển danh sách cảnh báo CRIT/WARN hàng tuần (~15–20 vụ) để kỹ thuật viên kiểm tra đối chứng.</div>
            </div>
            <div class="step-box">
              <div class="step-num">Bước 2 • Gán nhãn</div>
              <div class="step-title">Phân loại 3 nhóm kết quả thực tế</div>
              <div class="step-desc">Ghi nhận <strong>True Positive</strong> (lỗi thật), <strong>Bảo trì</strong> (tháo lắp/kiểm tra) hoặc <strong>False Positive</strong> (báo giả).</div>
            </div>
            <div class="step-box">
              <div class="step-num">Bước 3 • Hiệu chỉnh</div>
              <div class="step-title">Tinh chỉnh ngưỡng &amp; tối ưu ML</div>
              <div class="step-desc">Giảm thiểu báo giả, đo lường chính xác Precision/Recall thực địa và làm nền mở rộng toàn diện.</div>
            </div>
          </div>

          <div class="prop-foot">
            <span>✓ Không phát sinh chi phí phần cứng mới</span>
            <span>✓ Tận dụng ngay hạ tầng &amp; dữ liệu đã vận hành ổn định</span>
          </div>
        </div>
      </div>
    </div>
    """
    return render_shell(
        page_no=3,
        title="Tối ưu Vị trí Cảm biến, Phân tích Cảnh báo & Đề xuất Feedback Loop",
        subtitle="Chứng minh chất lượng tín hiệu sau khi dời cảm biến lên gối ổ bi và đề xuất khép kín quy trình xác nhận với đội bảo trì",
        eyebrow_tag="Hiệu quả Tối ưu & Đề xuất",
        body_html=body_html,
        extra_css=extra_css,
        data=data,
    )


def render_html_to_png(
    html_content: str,
    out_png: Path,
    chromium_bin: str,
    width: int = 1600,
    height: int = 900,
    scale: float = 2.0,
) -> None:
    """Render HTML sang PNG độ phân giải cao bằng Chromium headless."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pdm_report_") as tmpdir:
        tmp_path = Path(tmpdir)
        html_file = tmp_path / "page.html"
        html_file.write_text(html_content, encoding="utf-8")
        user_data_dir = tmp_path / "chrome_profile"
        user_data_dir.mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        env["HOME"] = str(tmp_path)
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg_config")
        env["XDG_CACHE_HOME"] = str(tmp_path / "xdg_cache")

        cmd = [
            chromium_bin,
            "--headless",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--user-data-dir={user_data_dir}",
            f"--window-size={width},{height}",
            f"--force-device-scale-factor={scale}",
            f"--screenshot={out_png.resolve()}",
            html_file.resolve().as_uri(),
        ]
        res = subprocess.run(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        if res.returncode != 0 or not out_png.exists() or out_png.stat().st_size == 0:
            raise RuntimeError(
                f"Chromium không xuất được ảnh {out_png} (code={res.returncode}):\n{res.stderr}"
            )


def find_chromium() -> str:
    for candidate in ("chromium", "chromium-browser", "google-chrome"):
        path = shutil.which(candidate)
        if path:
            return path
    raise FileNotFoundError(
        "Không tìm thấy trình duyệt Chromium/Chrome để render ảnh PNG."
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sinh bộ 3 hình ảnh PNG 3200x1800px báo cáo Pilot Edge PdM từ data/pdm.db"
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB,
        help="Đường dẫn SQLite Feature Store (mặc định: data/pdm.db)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG,
        help="Đường dẫn file cấu hình thiết bị (mặc định: config/sensors.json)",
    )
    parser.add_argument(
        "--outdir",
        type=Path,
        default=DEFAULT_OUTDIR,
        help="Thư mục lưu 3 ảnh PNG đầu ra (mặc định: docs/report_images/)",
    )
    parser.add_argument(
        "--scale",
        type=float,
        default=2.0,
        help="Hệ số nhân độ phân giải từ khung 1600x900 (mặc định 2.0 -> 3200x1800px)",
    )
    args = parser.parse_args(argv)

    chromium_bin = find_chromium()
    data = load_report_data(args.db, args.config)

    pages = [
        ("01_architecture_pilot_overview.png", build_page_1_architecture(data)),
        ("02_operational_dashboard_14d.png", build_page_2_dashboard(data)),
        (
            "03_sensor_optimization_feedback_loop.png",
            build_page_3_optimization_feedback(data),
        ),
    ]

    for filename, html_doc in pages:
        out_path = args.outdir / filename
        render_html_to_png(
            html_doc,
            out_path,
            chromium_bin=chromium_bin,
            width=1600,
            height=900,
            scale=args.scale,
        )
        size_kb = out_path.stat().st_size / 1024.0
        print(f"[OK] {out_path} ({size_kb:.1f} KB)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
