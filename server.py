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
import json
import logging
import logging.handlers
import mimetypes
import signal
import socket
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from backend.storage import SqliteDayStore

BASE_DIR = Path(__file__).resolve().parent
MAX_BODY_BYTES = 15 * 1024 * 1024  # 15 MB safety limit
ROLLOVER_CHECK_INTERVAL_SEC = 300  # 5 min background check

ALLOWED_STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
}
ALLOWED_STATIC_PREFIXES = ("/css/", "/js/", "/vendor/")

mimetypes.add_type("application/javascript; charset=utf-8", ".js")
mimetypes.add_type("text/css; charset=utf-8", ".css")
mimetypes.add_type("text/html; charset=utf-8", ".html")

logger = logging.getLogger("cielo.server")


class CieloHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: SqliteDayStore,
        static_root: Path = BASE_DIR,
    ) -> None:
        self.store = store
        self.static_root = static_root.resolve()
        super().__init__(server_address, CieloRequestHandler)


class CieloRequestHandler(BaseHTTPRequestHandler):
    server: CieloHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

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

        data = candidate.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if req_path.startswith("/vendor/"):
            self.send_header("Cache-Control", "public, max-age=86400")
        else:
            self.send_header("Cache-Control", "no-cache")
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
                        "server_time": datetime.datetime.now().replace(microsecond=0).isoformat(),
                    },
                )
                return

            if path == "/api/today":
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

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Erro interno: {exc}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = unquote(parsed.path)

        try:
            if path == "/api/today/import":
                body = self._read_json_body()
                result = self.server.store.import_rows(
                    filename=body.get("filename", "planilha.xlsx"),
                    shift=body.get("shift", "Faturamento"),
                    headers=body.get("headers") or [],
                    rows=body.get("rows") or [],
                    ignored_count=body.get("ignored_count", 0),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/today/toggle":
                body = self._read_json_body()
                result = self.server.store.toggle_item(
                    tid=body.get("tid", ""),
                    status=body.get("status", ""),
                    shift=body.get("shift", "Faturamento"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except KeyError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": exc.args[0] if exc.args else "Registro não encontrado."})
        except Exception as exc:  # noqa: BLE001
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Erro interno: {exc}"})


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
    args = parser.parse_args()

    _configure_logging(args.log_file)
    store = SqliteDayStore(args.data_dir, reset_hour=args.reset_hour)
    httpd = CieloHTTPServer((args.host, args.port), store=store, static_root=BASE_DIR)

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
