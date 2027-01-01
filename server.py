#!/usr/bin/env python3
"""Ultra-lightweight pure-stdlib backend server for Cielo Front Desk reconciliation.

Pure Python 3 standard library:
- http.server.ThreadingHTTPServer
- sqlite3 (WAL mode, synchronous=FULL for power-loss safety)
- Silent automatic daily cleanup at 06:00 AM (configurable via --reset-hour)

Usage:
    python3 server.py [--host 127.0.0.1] [--port 8080] [--reset-hour 6]
"""

from __future__ import annotations

import argparse
import datetime
import getpass
import gzip
import hashlib
import json
import logging
import logging.handlers
import mimetypes
import signal
import socket
import sys
import threading
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from backend.auth import ShiftAuthManager, _normalize_ip, hash_pin
from backend.storage import SqliteDayStore

BASE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 15 * 1024 * 1024  # 15 MB safety limit
MAX_CONCURRENT_REQUESTS = 64
REQUEST_SOCKET_TIMEOUT = 15
ROLLOVER_CHECK_INTERVAL_SEC = 300  # 5 min background check
GZIP_MIN_BYTES = 1024
COMPRESSIBLE_CONTENT_PREFIXES = ("text/", "application/javascript", "application/json")
SESSION_COOKIE_NAME = "cielo_shift_token"
CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

ALLOWED_STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
}
ALLOWED_STATIC_PREFIXES = ("/css/", "/js/", "/vendor/")

mimetypes.add_type("application/javascript; charset=utf-8", ".js")
mimetypes.add_type("text/css; charset=utf-8", ".css")
mimetypes.add_type("text/html; charset=utf-8", ".html")

logger = logging.getLogger("cielo.server")
audit_logger = logging.getLogger("cielo.audit")


class CieloHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: SqliteDayStore,
        static_root: Path = BASE_DIR,
        auth: ShiftAuthManager | None = None,
        trusted_proxies: set[str] | None = None,
    ) -> None:
        self.store = store
        self.auth = auth if auth is not None else ShiftAuthManager(store.data_dir)
        self.trusted_proxies: set[str] = {
            _normalize_ip(ip) for ip in (trusted_proxies or set()) if str(ip).strip()
        }
        self.static_root = static_root.resolve()
        self._vendor_cache: dict[Path, dict[str, Any]] = {}
        self._vendor_cache_lock = threading.Lock()
        self._conn_sem = threading.Semaphore(MAX_CONCURRENT_REQUESTS)
        super().__init__(server_address, CieloRequestHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(timeout=2.0):
            logger.warning("Limite de conexões simultâneas atingido (%d); recusando %s", MAX_CONCURRENT_REQUESTS, client_address)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def get_static_asset(self, candidate: Path, *, cache_in_memory: bool = False) -> dict[str, Any]:
        st = candidate.stat()
        if cache_in_memory:
            with self._vendor_cache_lock:
                cached = self._vendor_cache.get(candidate)
                if cached and cached["mtime_ns"] == st.st_mtime_ns and cached["size"] == st.st_size:
                    return cached
            raw = candidate.read_bytes()
            etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
            gz = gzip.compress(raw, compresslevel=6)
            entry = {
                "raw": raw,
                "gz": gz,
                "etag": etag,
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
            }
            with self._vendor_cache_lock:
                self._vendor_cache[candidate] = entry
            return entry

        return {
            "raw": None,
            "gz": None,
            "etag": f'"{st.st_mtime_ns:x}-{st.st_size:x}"',
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
        }


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.strip()
    for part in if_none_match.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == target:
            return True
    return False


class CieloRequestHandler(BaseHTTPRequestHandler):
    server: CieloHTTPServer
    server_version = "CieloApp"
    sys_version = ""
    timeout = REQUEST_SOCKET_TIMEOUT

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.info("%s - %s", self.address_string(), format % args)

    def _is_https_request(self) -> bool:
        peer_ip = _normalize_ip(str(self.client_address[0] if self.client_address else "127.0.0.1"))
        if peer_ip in self.server.trusted_proxies:
            proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
            if proto == "https":
                return True
        return False

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=(), payment=(), usb=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP_POLICY)
        if self._is_https_request():
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")

    def _build_session_cookie(self, value: str, *, max_age: int) -> str:
        parts = [
            f"{SESSION_COOKIE_NAME}={value}",
            "Path=/",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={max_age}",
        ]
        if self._is_https_request():
            parts.append("Secure")
        return "; ".join(parts)

    def _verify_csrf_protection(self) -> None:
        sec_fetch = self.headers.get("Sec-Fetch-Site", "").strip().lower()
        if sec_fetch and sec_fetch not in ("same-origin", "none"):
            raise PermissionError("Requisição cross-site bloqueada (CSRF).")

        origin = self.headers.get("Origin", "").strip()
        if origin:
            origin_host = urlparse(origin).netloc.lower()
            req_host = self.headers.get("Host", "").strip().lower()
            if not origin_host or not req_host or origin_host != req_host:
                raise PermissionError("Origem não autorizada (CSRF).")

        xrw = self.headers.get("X-Requested-With", "").strip()
        if not xrw:
            raise PermissionError("Cabeçalho X-Requested-With obrigatório para esta operação.")

    def _get_client_ip(self) -> str:
        peer_ip = _normalize_ip(str(self.client_address[0] if self.client_address else "127.0.0.1"))
        if peer_ip not in self.server.trusted_proxies:
            return peer_ip

        # Reverse proxy mode (only trusted when connection comes from a configured proxy IP):
        # Walk X-Forwarded-For right-to-left to pick the last non-proxy IP (prevents header spoofing).
        xff = self.headers.get("X-Forwarded-For", "").strip()
        if xff:
            parts = [_normalize_ip(p) for p in xff.split(",") if p.strip()]
            for candidate in reversed(parts):
                if candidate and candidate not in self.server.trusted_proxies:
                    return candidate
            if parts:
                return parts[0]

        x_real = self.headers.get("X-Real-IP", "").strip()
        if x_real:
            return _normalize_ip(x_real)

        return peer_ip

    def _get_shift_token(self) -> str | None:
        cookie_hdr = self.headers.get("Cookie", "")
        if cookie_hdr:
            jar = SimpleCookie()
            try:
                jar.load(cookie_hdr)
                morsel = jar.get(SESSION_COOKIE_NAME)
                if morsel and morsel.value.strip():
                    return morsel.value.strip()
            except Exception:  # noqa: BLE001
                pass
        token = self.headers.get("X-Shift-Token")
        return token.strip() if token else None

    def _client_accepts_gzip(self) -> bool:
        accept = self.headers.get("Accept-Encoding", "")
        for part in accept.lower().split(","):
            pieces = [p.strip() for p in part.split(";")]
            if not pieces or pieces[0] != "gzip":
                continue
            q_val = 1.0
            for param in pieces[1:]:
                if param.startswith("q="):
                    try:
                        q_val = float(param[2:].strip())
                    except ValueError:
                        q_val = 0.0
            if q_val > 0:
                return True
        return False

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: list[tuple[str, str]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        use_gzip = len(body) >= GZIP_MIN_BYTES and self._client_accepts_gzip()
        if use_gzip:
            body = gzip.compress(body, compresslevel=6)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_internal_error(self, exc: Exception) -> None:
        logger.exception("Erro interno em %s %s: %s", self.command, self.path, exc)
        self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Erro interno no servidor."})

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Cabeçalho Content-Length inválido.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Tamanho da requisição excede o limite permitido.")
        if length == 0:
            return {}
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("Content-Type deve ser application/json.")
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("JSON inválido no corpo da requisição.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("O corpo da requisição deve ser um objeto JSON.")
        return parsed

    def _serve_static(self, req_path: str) -> None:
        rel_path: str | None = None
        if req_path in ALLOWED_STATIC_FILES:
            rel_path = ALLOWED_STATIC_FILES[req_path]
        elif any(req_path.startswith(prefix) for prefix in ALLOWED_STATIC_PREFIXES):
            rel_path = req_path.lstrip("/")

        if rel_path is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Recurso não encontrado."})
            return

        candidate = (self.server.static_root / rel_path).resolve()
        try:
            candidate.relative_to(self.server.static_root)
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Acesso negado."})
            return

        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Arquivo não encontrado."})
            return

        content_type, _ = mimetypes.guess_type(str(candidate))
        if not content_type:
            content_type = "application/octet-stream"
        elif content_type.startswith(("text/", "application/javascript")) and "charset" not in content_type:
            content_type += "; charset=utf-8"

        is_vendor = req_path.startswith("/vendor/")
        asset = self.server.get_static_asset(candidate, cache_in_memory=is_vendor)
        etag = asset["etag"]
        cache_control = "public, max-age=86400" if is_vendor else "no-cache"

        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self.send_response(HTTPStatus.NOT_MODIFIED)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Vary", "Accept-Encoding")
            self._send_security_headers()
            self.end_headers()
            return

        raw = asset["raw"] if asset["raw"] is not None else candidate.read_bytes()
        use_gzip = (
            content_type.startswith(COMPRESSIBLE_CONTENT_PREFIXES)
            and len(raw) >= GZIP_MIN_BYTES
            and self._client_accepts_gzip()
        )
        data = (
            asset["gz"]
            if (use_gzip and asset["gz"] is not None)
            else (gzip.compress(raw, compresslevel=6) if use_gzip else raw)
        )

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding")
        self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self._send_security_headers()
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "storage": "sqlite-wal",
                        "reset_hour": self.server.store.reset_hour,
                        "shift_locks_enabled": self.server.auth.enabled,
                        "server_time": datetime.datetime.now().replace(microsecond=0).isoformat(),
                    },
                )
                return

            if path == "/api/shift/context":
                ctx = self.server.auth.get_context(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                self._send_json(HTTPStatus.OK, ctx)
                return

            if path == "/api/stations":
                data = self.server.auth.list_stations(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                self._send_json(HTTPStatus.OK, data)
                return

            if path == "/api/today":
                self.server.auth.require_authorized_read(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                since_raw = query.get("since_version", [None])[0]
                since_day = query.get("since_day", [None])[0]
                since_version = None
                if since_raw is not None and since_raw != "":
                    try:
                        since_version = int(since_raw)
                    except ValueError:
                        raise ValueError("Parâmetro since_version inválido.")
                result = self.server.store.get_today(
                    since_version=since_version,
                    since_day=since_day if since_day else None,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/history":
                self.server.auth.require_authorized_read(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                days = self.server.store.list_history_days()
                self._send_json(HTTPStatus.OK, {"days": days})
                return

            if path == "/api/history/search":
                self.server.auth.require_authorized_read(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                q = query.get("q", [""])[0]
                status_filter = query.get("status", ["all"])[0]
                shift_filter = query.get("shift", ["all"])[0]
                result = self.server.store.search_history(
                    q=q,
                    status=status_filter,
                    shift=shift_filter,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            parts = [p for p in path.split("/") if p]
            # GET /api/history/<YYYY-MM-DD>
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "history":
                self.server.auth.require_authorized_read(
                    self._get_client_ip(),
                    self._get_shift_token(),
                )
                sale_date = parts[2]
                since_raw = query.get("since_version", [None])[0]
                since_version = None
                if since_raw is not None and since_raw != "":
                    try:
                        since_version = int(since_raw)
                    except ValueError:
                        raise ValueError("Parâmetro since_version inválido.")
                result = self.server.store.get_history_day(sale_date, since_version=since_version)
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": exc.args[0] if exc.args else "Registro não encontrado."})
        except Exception as exc:  # noqa: BLE001
            self._send_internal_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        client_ip = self._get_client_ip()
        token = self._get_shift_token()

        try:
            self._verify_csrf_protection()

            if path == "/api/shift/unlock":
                body = self._read_json_body()
                try:
                    result = self.server.auth.unlock(
                        client_ip,
                        action=body.get("action", ""),
                        pin=body.get("pin", ""),
                        current_token=token,
                    )
                except PermissionError as exc:
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": str(exc)})
                    return

                extra_headers: list[tuple[str, str]] = []
                new_token = result.get("token")
                if new_token:
                    cookie_val = self._build_session_cookie(
                        new_token,
                        max_age=self.server.auth.session_ttl_seconds,
                    )
                    extra_headers.append(("Set-Cookie", cookie_val))

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "authenticated": bool(new_token or result.get("matched") == "open"),
                        "matched": result.get("matched"),
                        "context": result.get("context"),
                    },
                    extra_headers=extra_headers,
                )
                return

            if path == "/api/shift/lock":
                result = self.server.auth.lock(client_ip, token)
                clear_cookie = self._build_session_cookie("", max_age=0)
                self._send_json(
                    HTTPStatus.OK,
                    result,
                    extra_headers=[("Set-Cookie", clear_cookie)],
                )
                return

            if path == "/api/stations":
                body = self._read_json_body()
                result = self.server.auth.upsert_station(
                    client_ip,
                    token,
                    ip=body.get("ip"),
                    shift=body.get("shift", ""),
                    label=body.get("label", ""),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/today/import":
                body = self._read_json_body()
                authz = self.server.auth.authorize_action(
                    client_ip,
                    requested_shift=body.get("shift", "Faturamento"),
                    token=token,
                )
                result = self.server.store.import_rows(
                    filename=body.get("filename", "planilha.xlsx"),
                    shift=authz["shift"],
                    headers=body.get("headers") or [],
                    rows=body.get("rows") or [],
                    ignored_count=body.get("ignored_count", 0),
                )
                audit_logger.info(
                    "AUDIT | event=import_today ip=%s shift=%s file=%r added=%d preserved=%d",
                    client_ip,
                    authz["shift"],
                    result["summary"]["filename"],
                    result["summary"]["added"],
                    result["summary"]["preserved_total"],
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/today/toggle":
                body = self._read_json_body()
                authz = self.server.auth.authorize_action(
                    client_ip,
                    requested_shift=body.get("shift", "Faturamento"),
                    token=token,
                )
                result = self.server.store.toggle_item(
                    tid=body.get("tid", ""),
                    status=body.get("status", ""),
                    shift=authz["shift"],
                    lancado_por=authz["lancado_por"],
                    allow_override=authz["allow_override"],
                )
                self._send_json(HTTPStatus.OK, result)
                return

            parts = [p for p in path.split("/") if p]
            # POST /api/history/<YYYY-MM-DD>/toggle
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "history" and parts[3] == "toggle":
                sale_date = parts[2]
                body = self._read_json_body()
                authz = self.server.auth.authorize_action(
                    client_ip,
                    requested_shift=body.get("shift", "Faturamento"),
                    token=token,
                )
                result = self.server.store.toggle_history_item(
                    sale_date,
                    tid=body.get("tid", ""),
                    status=body.get("status", ""),
                    shift=authz["shift"],
                    lancado_por=authz["lancado_por"],
                    allow_override=authz["allow_override"],
                )
                audit_logger.info(
                    "AUDIT | event=history_toggle ip=%s date=%s tid=%s status=%s shift=%s role=%s",
                    client_ip,
                    sale_date,
                    result["item"]["tid"],
                    result["item"]["status"],
                    authz["shift"],
                    authz["role"],
                )
                self._send_json(HTTPStatus.OK, result)
                return

            # POST /api/history/<YYYY-MM-DD>/import
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "history" and parts[3] == "import":
                sale_date = parts[2]
                body = self._read_json_body()
                authz = self.server.auth.authorize_action(
                    client_ip,
                    requested_shift=body.get("shift", "Faturamento"),
                    token=token,
                )
                result = self.server.store.import_history_rows(
                    sale_date,
                    filename=body.get("filename", "planilha.xlsx"),
                    shift=authz["shift"],
                    headers=body.get("headers") or [],
                    rows=body.get("rows") or [],
                    ignored_count=body.get("ignored_count", 0),
                )
                audit_logger.info(
                    "AUDIT | event=history_import ip=%s date=%s shift=%s file=%r added=%d preserved=%d",
                    client_ip,
                    sale_date,
                    authz["shift"],
                    result["summary"]["filename"],
                    result["summary"]["added"],
                    result["summary"]["preserved_total"],
                )
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": exc.args[0] if exc.args else "Registro não encontrado."})
        except Exception as exc:  # noqa: BLE001
            self._send_internal_error(exc)

    def do_DELETE(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        parts = [p for p in path.split("/") if p]

        try:
            self._verify_csrf_protection()

            # DELETE /api/stations/<ip>
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "stations":
                target_ip = parts[2]
                result = self.server.auth.delete_station(
                    self._get_client_ip(),
                    self._get_shift_token(),
                    ip=target_ip,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_internal_error(exc)


def _get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _configure_logging(log_file: str | None) -> None:
    fmt = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    root = logging.getLogger("cielo")
    root.setLevel(logging.INFO)
    root.handlers.clear()

    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(fmt)
    root.addHandler(stderr_handler)

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            str(log_path),
            maxBytes=2 * 1024 * 1024,  # 2 MB máx por arquivo
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)


def _start_rollover_watcher(store: SqliteDayStore, stop_event: threading.Event) -> threading.Thread:
    def _loop() -> None:
        while not stop_event.wait(ROLLOVER_CHECK_INTERVAL_SEC):
            try:
                if store.run_rollover_check():
                    logger.info("Limpeza silenciosa automática concluída (novo dia operacional iniciado).")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Falha na verificação periódica de limpeza: %s", exc)

    t = threading.Thread(target=_loop, name="cielo-rollover", daemon=True)
    t.start()
    return t


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Servidor local para Conferência de Vendas Cielo (Front Desk)"
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Endereço de escuta (padrão: 127.0.0.1; use 0.0.0.0 para rede local)",
    )
    parser.add_argument("--port", type=int, default=8080, help="Porta HTTP (padrão: 8080)")
    parser.add_argument("--data-dir", default=str(BASE_DIR / "data"), help="Diretório do banco SQLite")
    parser.add_argument(
        "--reset-hour",
        type=int,
        default=6,
        help="Hora da limpeza silenciosa automática do dia anterior (padrão: 6 = 06:00)",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Arquivo de log rotativo opcional (ex: ./data/server.log)",
    )
    parser.add_argument(
        "--trust-proxy",
        default="",
        help="IPs de proxy reverso confiáveis separados por vírgula para ler X-Forwarded-For (ex: 127.0.0.1). Desativado por padrão.",
    )
    parser.add_argument(
        "--hash-pin",
        action="store_true",
        help="Gera um hash scrypt seguro para usar no arquivo data/shift_config.json e encerra.",
    )
    args = parser.parse_args()

    if args.hash_pin:
        raw_pin = getpass.getpass("Digite o PIN/senha para gerar o hash scrypt: ") if sys.stdin.isatty() else sys.stdin.read().strip()
        if not raw_pin.strip():
            print("Erro: PIN/senha vazio.", file=sys.stderr)
            sys.exit(1)
        print(hash_pin(raw_pin))
        return

    _configure_logging(args.log_file)
    trusted_proxies = {
        ip.strip() for ip in str(args.trust_proxy or "").split(",") if ip.strip()
    }
    store = SqliteDayStore(args.data_dir, reset_hour=args.reset_hour)
    httpd = CieloHTTPServer(
        (args.host, args.port),
        store=store,
        static_root=BASE_DIR,
        trusted_proxies=trusted_proxies,
    )

    stop_event = threading.Event()
    _start_rollover_watcher(store, stop_event)

    def _graceful_shutdown(signum: int, _frame: Any) -> None:
        logger.info("Sinal %s recebido — encerrando com segurança...", signum)
        stop_event.set()
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _graceful_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _graceful_shutdown)

    logger.info(
        "Conferência Cielo iniciada em http://localhost:%s (SQLite WAL · limpeza automática às %02d:00)",
        args.port,
        args.reset_hour,
    )
    if args.host == "0.0.0.0":
        logger.info("Acesso na rede local: http://%s:%s", _get_local_ip(), args.port)
    logger.info("Banco de dados: %s", store.db_path)

    try:
        httpd.serve_forever()
    finally:
        stop_event.set()
        httpd.server_close()
        store.close()
        logger.info("Servidor encerrado e banco salvo com segurança.")


if __name__ == "__main__":
    main()
