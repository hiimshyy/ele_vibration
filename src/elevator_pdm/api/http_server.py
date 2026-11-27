"""Read-only HTTP JSON API siêu nhẹ (thuần stdlib) sẵn sàng cho dashboard/team RnD.

Chỉ chạy khi người dùng chủ động gọi `elevator-pdm serve`. Không kết nối ra ngoài
và chỉ mở `data/pdm.db` ở chế độ truy vấn qua `PdmService`.

Endpoints:
  GET /health
  GET /status
  GET /daily-health?car=&days=
  GET /anomalies?car=&since_ms=&min_severity=&limit=
  GET /routes?car=&limit=
  GET /trips/<session_key>
"""

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from elevator_pdm.api.service import PdmService


def _parse_int(params: dict[str, list[str]], name: str, default: Optional[int] = None) -> Optional[int]:
    vals = params.get(name)
    if not vals or vals[0] == "":
        return default
    return int(vals[0])


def create_server(
    service: PdmService,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Tạo `ThreadingHTTPServer` phục vụ read-only JSON endpoints trên `service`."""

    class PdmRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: Any) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Giữ log gọn, không spam stderr khi test hoặc chạy nền
            return

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlsplit(self.path)
            path = parsed.path.rstrip("/") or "/"
            params = parse_qs(parsed.query)

            try:
                if path == "/health":
                    self._send_json(HTTPStatus.OK, {"ok": True, "db_path": str(service.db_path)})
                    return
                if path == "/status":
                    self._send_json(HTTPStatus.OK, service.get_system_status())
                    return
                if path == "/daily-health":
                    car = _parse_int(params, "car")
                    days = _parse_int(params, "days", 14) or 14
                    self._send_json(HTTPStatus.OK, service.get_daily_health(car=car, days=days))
                    return
                if path == "/anomalies":
                    car = _parse_int(params, "car")
                    since_ms = _parse_int(params, "since_ms")
                    limit = _parse_int(params, "limit", 100) or 100
                    min_sev = (params.get("min_severity") or [None])[0]
                    self._send_json(
                        HTTPStatus.OK,
                        service.list_anomalies(
                            car=car,
                            since_ms=since_ms,
                            min_severity=min_sev,
                            limit=limit,
                        ),
                    )
                    return
                if path == "/routes":
                    car = _parse_int(params, "car")
                    limit = _parse_int(params, "limit", 10) or 10
                    self._send_json(HTTPStatus.OK, service.get_route_summary(car=car, limit=limit))
                    return
                if path.startswith("/trips/"):
                    session_key = unquote(path[len("/trips/"):])
                    detail = service.get_trip_detail(session_key)
                    if detail is None:
                        self._send_json(
                            HTTPStatus.NOT_FOUND,
                            {"error": f"Không tìm thấy phiên: {session_key}"},
                        )
                        return
                    self._send_json(HTTPStatus.OK, detail)
                    return

                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {
                        "error": f"Endpoint không tồn tại: {path}",
                        "endpoints": [
                            "/health",
                            "/status",
                            "/daily-health",
                            "/anomalies",
                            "/routes",
                            "/trips/<session_key>",
                        ],
                    },
                )
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Tham số không hợp lệ: {exc}"})
            except Exception as exc:  # pragma: no cover - bảo vệ runtime
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    return ThreadingHTTPServer((host, port), PdmRequestHandler)
