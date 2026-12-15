"""Minimal SQLite WAL store for single-day Cielo Front Desk reconciliation.

Automatically and silently clears previous day's records at `reset_hour` (default 06:00),
reclaiming disk space via VACUUM + WAL checkpoint.

Pure Python 3 standard library (`sqlite3`):
- PRAGMA journal_mode = WAL
- PRAGMA synchronous = FULL (power-loss safe)
- PRAGMA busy_timeout = 5000
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

VALID_SHIFTS = {"Faturamento", "Recepção"}
VALID_STATUSES = {"pendente", "lancado"}


def parse_valor_br(val: Any) -> float:
    """Parse Brazilian/US currency values including thousand separators (e.g. '1.234,56')."""
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if val is None:
        return 0.0
    s = str(val).replace("R$", "").replace("r$", "").replace("\u00a0", "").strip()
    s = re.sub(r"\s+", "", s)
    if not s:
        return 0.0

    last_comma = s.rfind(",")
    last_dot = s.rfind(".")
    if last_comma > -1 and last_dot > -1:
        if last_comma > last_dot:
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif last_comma > -1:
        if s.count(",") > 1:
            parts = s.split(",")
            if len(parts[-1]) == 2:
                s = "".join(parts[:-1]) + "." + parts[-1]
            else:
                s = s.replace(",", "")
        else:
            s = s.replace(",", ".")
    elif last_dot > -1:
        if re.match(r"^-?\d{1,3}(\.\d{3})+$", s):
            s = s.replace(".", "")

    try:
        return float(s)
    except ValueError:
        return 0.0


def business_day_for(dt: datetime.datetime, reset_hour: int = 6) -> str:
    """Return operational day YYYY-MM-DD (rolls over at `reset_hour`:00, e.g. 06:00)."""
    shifted = dt - datetime.timedelta(hours=reset_hour)
    return shifted.date().isoformat()


def _norm_header(name: str) -> str:
    return str(name or "").strip().upper()


def _empty_day(day: str, reset_hour: int) -> dict[str, Any]:
    return {
        "date": day,
        "reset_hour": reset_hour,
        "version": 0,
        "headers": [],
        "rows": [],
        "imports": [],
        "ignored_count": 0,
        "updated_at": None,
    }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS day_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    business_day TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 0,
    headers_json TEXT NOT NULL DEFAULT '[]',
    ignored_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS day_items (
    tid TEXT PRIMARY KEY,
    position INTEGER NOT NULL,
    cells_json TEXT NOT NULL,
    valor_bruto REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pendente',
    turno TEXT,
    lancado_em TEXT,
    added_at TEXT,
    import_id INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_day_items_pos ON day_items (position);

CREATE TABLE IF NOT EXISTS day_imports (
    seq INTEGER PRIMARY KEY,
    filename TEXT NOT NULL,
    shift TEXT NOT NULL,
    at TEXT NOT NULL,
    added INTEGER NOT NULL DEFAULT 0,
    preserved INTEGER NOT NULL DEFAULT 0,
    preserved_done INTEGER NOT NULL DEFAULT 0,
    preserved_pending INTEGER NOT NULL DEFAULT 0,
    ignored_count INTEGER NOT NULL DEFAULT 0
);
"""


class SqliteDayStore:
    """Thread-safe single-day SQLite WAL store with silent automatic reset at 06:00."""

    def __init__(
        self,
        data_dir: Path | str,
        *,
        db_filename: str = "cielo.db",
        reset_hour: int = 6,
        clock: Callable[[], datetime.datetime] | None = None,
    ) -> None:
        if not (0 <= reset_hour <= 23):
            raise ValueError("reset_hour deve estar entre 0 e 23.")
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / db_filename
        self.reset_hour = reset_hour
        self._clock = clock or datetime.datetime.now
        self._lock = threading.RLock()
        self._conn = self._open_connection()

        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            # Clean up legacy multi-batch tables if upgrading from an older local test DB
            self._conn.executescript(
                """
                DROP TABLE IF EXISTS imports;
                DROP TABLE IF EXISTS items;
                DROP TABLE IF EXISTS batches;
                """
            )
            self._conn.commit()
            self._ensure_current_day_unlocked()

    def _now(self) -> datetime.datetime:
        return self._clock().replace(microsecond=0)

    def _current_day(self) -> str:
        return business_day_for(self._now(), self.reset_hour)

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
            isolation_level="DEFERRED",
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = FULL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            self._conn.close()

    def _ensure_current_day_unlocked(self) -> bool:
        """Silently wipe previous day data once the clock passes `reset_hour` (06:00).

        Returns True if a rollover cleanup occurred.
        """
        today = self._current_day()
        row = self._conn.execute(
            "SELECT business_day FROM day_state WHERE id = 1"
        ).fetchone()

        if row is None:
            self._conn.execute(
                """
                INSERT INTO day_state (id, business_day, version, headers_json, ignored_count, updated_at)
                VALUES (1, ?, 0, '[]', 0, NULL)
                """,
                (today,),
            )
            self._conn.commit()
            return False

        if row["business_day"] == today:
            return False

        # New operational day started (>= 06:00): silently clear yesterday's data and reclaim space
        self._conn.execute("DELETE FROM day_items")
        self._conn.execute("DELETE FROM day_imports")
        self._conn.execute(
            """
            UPDATE day_state
            SET business_day = ?, version = 0, headers_json = '[]', ignored_count = 0, updated_at = NULL
            WHERE id = 1
            """,
            (today,),
        )
        self._conn.commit()
        self._conn.execute("VACUUM;")
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        return True

    def run_rollover_check(self) -> bool:
        """Public hook for periodic background check."""
        with self._lock:
            return self._ensure_current_day_unlocked()

    def _load_today_unlocked(self) -> dict[str, Any]:
        state = self._conn.execute("SELECT * FROM day_state WHERE id = 1").fetchone()
        if state is None:
            return _empty_day(self._current_day(), self.reset_hour)

        items = self._conn.execute(
            """
            SELECT tid, cells_json, valor_bruto, status, turno, lancado_em, added_at, import_id
            FROM day_items
            ORDER BY position ASC
            """
        ).fetchall()

        imports = self._conn.execute(
            """
            SELECT seq, filename, shift, at, added, preserved, preserved_done, preserved_pending, ignored_count
            FROM day_imports
            ORDER BY seq ASC
            """
        ).fetchall()

        return {
            "date": state["business_day"],
            "reset_hour": self.reset_hour,
            "version": int(state["version"]),
            "headers": json.loads(state["headers_json"]),
            "ignored_count": int(state["ignored_count"]),
            "updated_at": state["updated_at"],
            "rows": [
                {
                    "tid": r["tid"],
                    "cells": json.loads(r["cells_json"]),
                    "valor_bruto": round(float(r["valor_bruto"]), 2),
                    "status": r["status"],
                    "turno": r["turno"],
                    "lancado_em": r["lancado_em"],
                    "added_at": r["added_at"],
                    "import_id": int(r["import_id"]),
                }
                for r in items
            ],
            "imports": [
                {
                    "id": int(im["seq"]),
                    "filename": im["filename"],
                    "shift": im["shift"],
                    "at": im["at"],
                    "added": int(im["added"]),
                    "preserved": int(im["preserved"]),
                    "preserved_done": int(im["preserved_done"]),
                    "preserved_pending": int(im["preserved_pending"]),
                    "ignored_count": int(im["ignored_count"]),
                }
                for im in imports
            ],
        }

    def get_today(
        self,
        *,
        since_version: int | None = None,
        since_day: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._ensure_current_day_unlocked()
            state = self._conn.execute(
                "SELECT business_day, version FROM day_state WHERE id = 1"
            ).fetchone()
            cur_day = state["business_day"]
            cur_version = int(state["version"])

            if (
                since_version is not None
                and since_version == cur_version
                and (since_day is None or since_day == cur_day)
            ):
                return {"changed": False, "date": cur_day, "version": cur_version}

            data = self._load_today_unlocked()
            return {
                "changed": True,
                "date": cur_day,
                "version": cur_version,
                "day": data,
            }

    def import_rows(
        self,
        *,
        filename: str,
        shift: str,
        headers: list[str],
        rows: list[dict[str, Any]],
        ignored_count: int = 0,
    ) -> dict[str, Any]:
        safe_shift = shift if shift in VALID_SHIFTS else "Faturamento"
        safe_filename = str(filename or "planilha.xlsx").strip()[:200]
        clean_headers = [str(h or "").strip() for h in headers]

        if not clean_headers:
            raise ValueError("Nenhuma coluna válida foi enviada na importação.")

        with self._lock:
            self._ensure_current_day_unlocked()
            now_str = self._now().isoformat()

            state = self._conn.execute(
                "SELECT version, headers_json FROM day_state WHERE id = 1"
            ).fetchone()
            existing_headers: list[str] = json.loads(state["headers_json"])
            next_version = int(state["version"]) + 1

            is_first_import = len(existing_headers) == 0
            if is_first_import:
                existing_headers = list(clean_headers)

            existing_index = {_norm_header(h): idx for idx, h in enumerate(existing_headers)}
            incoming_to_target: list[int] = []
            headers_grew = False

            for in_header in clean_headers:
                key = _norm_header(in_header)
                if key in existing_index:
                    incoming_to_target.append(existing_index[key])
                else:
                    new_idx = len(existing_headers)
                    existing_headers.append(in_header)
                    existing_index[key] = new_idx
                    headers_grew = True
                    incoming_to_target.append(new_idx)

            if headers_grew and not is_first_import:
                target_len = len(existing_headers)
                for row_item in self._conn.execute("SELECT tid, cells_json FROM day_items").fetchall():
                    cells = json.loads(row_item["cells_json"])
                    if len(cells) < target_len:
                        cells.extend([""] * (target_len - len(cells)))
                        self._conn.execute(
                            "UPDATE day_items SET cells_json = ? WHERE tid = ?",
                            (json.dumps(cells, ensure_ascii=False), row_item["tid"]),
                        )

            valor_col_idx = existing_index.get("VALOR BRUTO", -1)

            existing_status_by_tid = {
                r["tid"]: r["status"]
                for r in self._conn.execute("SELECT tid, status FROM day_items").fetchall()
            }

            max_pos = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS m FROM day_items"
            ).fetchone()["m"]
            next_pos = int(max_pos) + 1

            max_seq = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS m FROM day_imports"
            ).fetchone()["m"]
            import_seq = int(max_seq) + 1

            seen_in_upload: set[str] = set()
            added = 0
            preserved_done = 0
            preserved_pending = 0
            duplicates_in_file = 0

            to_insert: list[tuple[Any, ...]] = []
            for incoming in rows:
                tid = str(incoming.get("tid", "")).strip()
                if not tid:
                    continue

                if tid in seen_in_upload:
                    duplicates_in_file += 1
                    continue
                seen_in_upload.add(tid)

                if tid in existing_status_by_tid:
                    if existing_status_by_tid[tid] == "lancado":
                        preserved_done += 1
                    else:
                        preserved_pending += 1
                    continue

                aligned_cells = [""] * len(existing_headers)
                in_cells = incoming.get("cells") or []
                for in_i, target_i in enumerate(incoming_to_target):
                    if in_i < len(in_cells):
                        val = in_cells[in_i]
                        aligned_cells[target_i] = "" if val is None else val

                if "valor_bruto" in incoming and incoming["valor_bruto"] is not None:
                    valor_bruto = round(parse_valor_br(incoming["valor_bruto"]), 2)
                elif 0 <= valor_col_idx < len(aligned_cells):
                    valor_bruto = round(parse_valor_br(aligned_cells[valor_col_idx]), 2)
                else:
                    valor_bruto = 0.0

                to_insert.append(
                    (
                        tid,
                        next_pos,
                        json.dumps(aligned_cells, ensure_ascii=False),
                        valor_bruto,
                        "pendente",
                        None,
                        None,
                        now_str,
                        import_seq,
                    )
                )
                existing_status_by_tid[tid] = "pendente"
                next_pos += 1
                added += 1

            if to_insert:
                self._conn.executemany(
                    """
                    INSERT INTO day_items
                        (tid, position, cells_json, valor_bruto, status, turno, lancado_em, added_at, import_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    to_insert,
                )

            safe_ignored = max(0, int(ignored_count or 0))
            self._conn.execute(
                """
                INSERT INTO day_imports
                    (seq, filename, shift, at, added, preserved, preserved_done, preserved_pending, ignored_count)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    import_seq,
                    safe_filename,
                    safe_shift,
                    now_str,
                    added,
                    preserved_done + preserved_pending,
                    preserved_done,
                    preserved_pending,
                    safe_ignored,
                ),
            )
            self._conn.execute(
                """
                UPDATE day_state
                SET version = ?, headers_json = ?, ignored_count = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    next_version,
                    json.dumps(existing_headers, ensure_ascii=False),
                    safe_ignored,
                    now_str,
                ),
            )
            self._conn.commit()

            day_data = self._load_today_unlocked()
            summary = {
                "added": added,
                "preserved_total": preserved_done + preserved_pending,
                "preserved_done": preserved_done,
                "preserved_pending": preserved_pending,
                "duplicates_in_file": duplicates_in_file,
                "ignored_count": safe_ignored,
                "total_after": len(day_data["rows"]),
                "filename": safe_filename,
                "shift": safe_shift,
                "at": now_str,
            }

            return {
                "day": day_data,
                "summary": summary,
            }

    def toggle_item(
        self,
        *,
        tid: str,
        status: str,
        shift: str,
    ) -> dict[str, Any]:
        safe_tid = str(tid or "").strip()
        if not safe_tid:
            raise ValueError("TID obrigatório.")
        if status not in VALID_STATUSES:
            raise ValueError("Status inválido. Use 'lancado' ou 'pendente'.")
        safe_shift = shift if shift in VALID_SHIFTS else "Faturamento"

        with self._lock:
            self._ensure_current_day_unlocked()
            item_row = self._conn.execute(
                "SELECT * FROM day_items WHERE tid = ?",
                (safe_tid,),
            ).fetchone()
            if item_row is None:
                raise KeyError("TID não encontrado nas vendas de hoje.")

            state = self._conn.execute(
                "SELECT version FROM day_state WHERE id = 1"
            ).fetchone()
            next_version = int(state["version"]) + 1
            now_str = self._now().isoformat()
            turno = safe_shift if status == "lancado" else None
            lancado_em = now_str if status == "lancado" else None

            self._conn.execute(
                """
                UPDATE day_items
                SET status = ?, turno = ?, lancado_em = ?
                WHERE tid = ?
                """,
                (status, turno, lancado_em, safe_tid),
            )
            self._conn.execute(
                "UPDATE day_state SET version = ?, updated_at = ? WHERE id = 1",
                (next_version, now_str),
            )
            self._conn.commit()

            return {
                "item": {
                    "tid": item_row["tid"],
                    "cells": json.loads(item_row["cells_json"]),
                    "valor_bruto": round(float(item_row["valor_bruto"]), 2),
                    "status": status,
                    "turno": turno,
                    "lancado_em": lancado_em,
                    "added_at": item_row["added_at"],
                    "import_id": int(item_row["import_id"]),
                },
                "version": next_version,
                "updated_at": now_str,
            }
