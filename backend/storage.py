"""SQLite WAL store for Cielo Front Desk reconciliation with Cielo-date history.

Architecture:
- Active daily queue (`day_state`, `day_items`, `day_imports`):
  Holds the current operational day's reconciliation (06:00 -> 05:59).
- Permanent History (`history_days`, `history_items`):
  At 06:00 AM (or on startup after a power outage past 06:00), the final state
  of the active spreadsheet (both reconciled and pending items) is atomically
  archived into `history_days` / `history_items` keyed by each sale's real
  Cielo `Data da venda` (YYYY-MM-DD), with unlimited retention and editable
  reconciliation / TID merge for late adjustments.

Pure Python 3 standard library (`sqlite3`):
- PRAGMA journal_mode = WAL
- PRAGMA synchronous = FULL (power-loss safe)
- PRAGMA busy_timeout = 5000
- PRAGMA foreign_keys = ON
"""

from __future__ import annotations

import datetime
import json
import re
import sqlite3
import threading
import unicodedata
from pathlib import Path
from typing import Any, Callable

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VALID_SHIFTS = {"Faturamento", "Recepção"}
VALID_STATUSES = {"pendente", "lancado"}
MAX_IMPORT_ROWS = 20_000
MAX_IMPORT_HEADERS = 50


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


def parse_cielo_date_iso(val: Any) -> str | None:
    """Extract YYYY-MM-DD from Cielo 'Data da venda' cells (DD/MM/YYYY, YYYY-MM-DD, or Excel serial)."""
    if val is None or val == "":
        return None

    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if 25000 < val < 90000:
            base = datetime.date(1899, 12, 30)
            try:
                return (base + datetime.timedelta(days=int(val))).isoformat()
            except OverflowError:
                return None
        return None

    s = str(val).strip()
    m = re.match(r"^(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        day, mon, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(yr, mon, day).isoformat()
        except ValueError:
            return None

    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        yr, mon, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            return datetime.date(yr, mon, day).isoformat()
        except ValueError:
            return None

    return None


def validate_iso_date(date_str: str) -> str:
    if not isinstance(date_str, str) or not DATE_RE.match(date_str):
        raise ValueError("Data inválida. Use o formato YYYY-MM-DD.")
    try:
        datetime.date.fromisoformat(date_str)
    except ValueError as exc:
        raise ValueError("Data inexistente.") from exc
    return date_str


def business_day_for(dt: datetime.datetime, reset_hour: int = 6) -> str:
    """Return operational day YYYY-MM-DD (rolls over at `reset_hour`:00, e.g. 06:00)."""
    shifted = dt - datetime.timedelta(hours=reset_hour)
    return shifted.date().isoformat()


def _norm_header(name: str) -> str:
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    s = "".join(
        ch for ch in unicodedata.normalize("NFD", s) if unicodedata.category(ch) != "Mn"
    )
    return s.upper()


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
    lancado_por TEXT,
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

CREATE TABLE IF NOT EXISTS history_days (
    sale_date TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    headers_json TEXT NOT NULL DEFAULT '[]',
    ignored_count INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS history_items (
    sale_date TEXT NOT NULL,
    tid TEXT NOT NULL,
    position INTEGER NOT NULL,
    cells_json TEXT NOT NULL,
    valor_bruto REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pendente',
    turno TEXT,
    lancado_por TEXT,
    lancado_em TEXT,
    added_at TEXT,
    search_text TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (sale_date, tid),
    FOREIGN KEY (sale_date) REFERENCES history_days(sale_date) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_history_items_date_pos ON history_items (sale_date, position);
CREATE INDEX IF NOT EXISTS idx_history_items_tid ON history_items (tid);
CREATE INDEX IF NOT EXISTS idx_history_items_status_turno ON history_items (status, turno);
"""


def _build_search_text(
    sale_date: str,
    tid: str,
    cells: list[Any],
    status: str | None,
    turno: str | None,
    lancado_por: str | None,
) -> str:
    return " ".join(
        [
            sale_date or "",
            tid or "",
            status or "",
            turno or "",
            lancado_por or "",
            *(str(c) for c in (cells or [])),
        ]
    ).lower()


class SqliteDayStore:
    """Thread-safe SQLite WAL store with automatic 06:00 archiving into Cielo-date history."""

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
            self._ensure_columns_unlocked()
            self._conn.commit()
            self._ensure_current_day_unlocked()

    def _ensure_columns_unlocked(self) -> None:
        """Safe forward migration for existing SQLite databases."""
        for table in ("day_items", "history_items"):
            cols = {
                r["name"]
                for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "lancado_por" not in cols:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN lancado_por TEXT")

        hist_cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(history_items)").fetchall()
        }
        if "search_text" not in hist_cols:
            self._conn.execute(
                "ALTER TABLE history_items ADD COLUMN search_text TEXT NOT NULL DEFAULT ''"
            )
            # Backfill existing history rows once
            existing = self._conn.execute(
                "SELECT sale_date, tid, cells_json, status, turno, lancado_por FROM history_items"
            ).fetchall()
            for r in existing:
                st = _build_search_text(
                    r["sale_date"],
                    r["tid"],
                    json.loads(r["cells_json"]),
                    r["status"],
                    r["turno"],
                    r["lancado_por"],
                )
                self._conn.execute(
                    "UPDATE history_items SET search_text = ? WHERE sale_date = ? AND tid = ?",
                    (st, r["sale_date"], r["tid"]),
                )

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
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.Error:
                pass
            self._conn.close()

    def _align_headers_and_merge_history_day_unlocked(
        self,
        sale_date: str,
        incoming_headers: list[str],
        incoming_rows: list[dict[str, Any]],
        *,
        ignored_count: int,
        now_str: str,
        overwrite_pending_with_lancado: bool = True,
    ) -> dict[str, int]:
        """Insert or merge rows into a specific Cielo `sale_date` in history_days/history_items."""
        existing_day = self._conn.execute(
            "SELECT version, headers_json, ignored_count FROM history_days WHERE sale_date = ?",
            (sale_date,),
        ).fetchone()

        if existing_day is None:
            existing_headers = list(incoming_headers)
            next_version = 1
            self._conn.execute(
                """
                INSERT INTO history_days (sale_date, version, headers_json, ignored_count, archived_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    sale_date,
                    next_version,
                    json.dumps(existing_headers, ensure_ascii=False),
                    max(0, int(ignored_count or 0)),
                    now_str,
                    now_str,
                ),
            )
            existing_ignored = max(0, int(ignored_count or 0))
        else:
            existing_headers = json.loads(existing_day["headers_json"])
            next_version = int(existing_day["version"]) + 1
            existing_ignored = max(int(existing_day["ignored_count"]), max(0, int(ignored_count or 0)))

        existing_index = {_norm_header(h): idx for idx, h in enumerate(existing_headers)}
        incoming_to_target: list[int] = []
        headers_grew = False

        for in_header in incoming_headers:
            key = _norm_header(in_header)
            if key in existing_index:
                incoming_to_target.append(existing_index[key])
            else:
                new_idx = len(existing_headers)
                existing_headers.append(in_header)
                existing_index[key] = new_idx
                headers_grew = True
                incoming_to_target.append(new_idx)

        if headers_grew and existing_day is not None:
            target_len = len(existing_headers)
            for r_item in self._conn.execute(
                "SELECT tid, cells_json FROM history_items WHERE sale_date = ?",
                (sale_date,),
            ).fetchall():
                cells = json.loads(r_item["cells_json"])
                if len(cells) < target_len:
                    cells.extend([""] * (target_len - len(cells)))
                    self._conn.execute(
                        "UPDATE history_items SET cells_json = ? WHERE sale_date = ? AND tid = ?",
                        (json.dumps(cells, ensure_ascii=False), sale_date, r_item["tid"]),
                    )

        valor_col_idx = existing_index.get("VALOR BRUTO", -1)

        existing_by_tid = {
            r["tid"]: r["status"]
            for r in self._conn.execute(
                "SELECT tid, status FROM history_items WHERE sale_date = ?",
                (sale_date,),
            ).fetchall()
        }

        max_pos = self._conn.execute(
            "SELECT COALESCE(MAX(position), -1) AS m FROM history_items WHERE sale_date = ?",
            (sale_date,),
        ).fetchone()["m"]
        next_pos = int(max_pos) + 1

        seen: set[str] = set()
        added = 0
        preserved_done = 0
        preserved_pending = 0
        duplicates_in_file = 0

        to_insert: list[tuple[Any, ...]] = []
        for incoming in incoming_rows:
            tid = str(incoming.get("tid", "")).strip()
            if not tid:
                continue
            if tid in seen:
                duplicates_in_file += 1
                continue
            seen.add(tid)

            in_status = incoming.get("status")
            if in_status not in VALID_STATUSES:
                in_status = "pendente"

            if tid in existing_by_tid:
                cur_status = existing_by_tid[tid]
                if cur_status == "lancado":
                    preserved_done += 1
                else:
                    if overwrite_pending_with_lancado and in_status == "lancado":
                        cur_cells_row = self._conn.execute(
                            "SELECT cells_json FROM history_items WHERE sale_date = ? AND tid = ?",
                            (sale_date, tid),
                        ).fetchone()
                        cur_cells = json.loads(cur_cells_row["cells_json"]) if cur_cells_row else []
                        new_st = _build_search_text(
                            sale_date,
                            tid,
                            cur_cells,
                            "lancado",
                            incoming.get("turno"),
                            incoming.get("lancado_por"),
                        )
                        self._conn.execute(
                            """
                            UPDATE history_items
                            SET status = 'lancado', turno = ?, lancado_por = ?, lancado_em = ?, search_text = ?
                            WHERE sale_date = ? AND tid = ?
                            """,
                            (
                                incoming.get("turno"),
                                incoming.get("lancado_por"),
                                incoming.get("lancado_em"),
                                new_st,
                                sale_date,
                                tid,
                            ),
                        )
                        existing_by_tid[tid] = "lancado"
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

            item_turno = incoming.get("turno") if in_status == "lancado" else None
            item_por = incoming.get("lancado_por") if in_status == "lancado" else None
            item_search = _build_search_text(
                sale_date, tid, aligned_cells, in_status, item_turno, item_por
            )

            to_insert.append(
                (
                    sale_date,
                    tid,
                    next_pos,
                    json.dumps(aligned_cells, ensure_ascii=False),
                    valor_bruto,
                    in_status,
                    item_turno,
                    item_por,
                    incoming.get("lancado_em") if in_status == "lancado" else None,
                    incoming.get("added_at") or now_str,
                    item_search,
                )
            )
            existing_by_tid[tid] = in_status
            next_pos += 1
            added += 1

        if to_insert:
            self._conn.executemany(
                """
                INSERT INTO history_items
                    (sale_date, tid, position, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at, search_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                to_insert,
            )

        self._conn.execute(
            """
            UPDATE history_days
            SET version = ?, headers_json = ?, ignored_count = ?, updated_at = ?
            WHERE sale_date = ?
            """,
            (
                next_version,
                json.dumps(existing_headers, ensure_ascii=False),
                existing_ignored,
                now_str,
                sale_date,
            ),
        )

        return {
            "added": added,
            "preserved_total": preserved_done + preserved_pending,
            "preserved_done": preserved_done,
            "preserved_pending": preserved_pending,
            "duplicates_in_file": duplicates_in_file,
        }

    def _archive_active_day_to_history_unlocked(self, fallback_date: str, now_str: str) -> int:
        """Archive the final state of all rows in `day_items` grouped by Cielo `Data da venda`."""
        state = self._conn.execute("SELECT headers_json, ignored_count FROM day_state WHERE id = 1").fetchone()
        if state is None:
            return 0
        headers: list[str] = json.loads(state["headers_json"])
        ignored_count = int(state["ignored_count"])

        items = self._conn.execute(
            """
            SELECT tid, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at
            FROM day_items
            ORDER BY position ASC
            """
        ).fetchall()

        if not items:
            return 0

        date_col_idx = -1
        for idx, h in enumerate(headers):
            nh = _norm_header(h)
            if nh in ("DATA DA VENDA", "DATA DE VENDA", "DATA VENDA", "DATA"):
                date_col_idx = idx
                break

        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in items:
            cells = json.loads(row["cells_json"])
            sale_date = None
            if 0 <= date_col_idx < len(cells):
                sale_date = parse_cielo_date_iso(cells[date_col_idx])
            target_date = sale_date or fallback_date
            grouped.setdefault(target_date, []).append(
                {
                    "tid": row["tid"],
                    "cells": cells,
                    "valor_bruto": row["valor_bruto"],
                    "status": row["status"],
                    "turno": row["turno"],
                    "lancado_por": row["lancado_por"],
                    "lancado_em": row["lancado_em"],
                    "added_at": row["added_at"],
                }
            )

        archived_dates = 0
        for sale_date, group_rows in grouped.items():
            self._align_headers_and_merge_history_day_unlocked(
                sale_date,
                headers,
                group_rows,
                ignored_count=ignored_count if len(grouped) == 1 else 0,
                now_str=now_str,
                overwrite_pending_with_lancado=True,
            )
            archived_dates += 1

        return archived_dates

    def _ensure_current_day_unlocked(self) -> bool:
        """At >= 06:00, archive previous day's final spreadsheet to History (by Cielo date) and reset active view."""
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

        now_str = self._now().isoformat()
        old_day = row["business_day"]

        # Atomically archive final state into permanent History (keyed by Cielo Data da venda),
        # then reset the active screen for the new day.
        self._archive_active_day_to_history_unlocked(fallback_date=old_day, now_str=now_str)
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
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        return True

    def run_rollover_check(self) -> bool:
        """Public hook for periodic background check."""
        with self._lock:
            return self._ensure_current_day_unlocked()

    def _find_date_col_idx(self, headers: list[str]) -> int:
        for idx, h in enumerate(headers):
            nh = _norm_header(h)
            if nh in ("DATA DA VENDA", "DATA DE VENDA", "DATA VENDA", "DATA"):
                return idx
        return -1

    def _detect_active_cielo_date_unlocked(self, headers_json: str) -> str | None:
        headers: list[str] = json.loads(headers_json or "[]")
        date_col_idx = self._find_date_col_idx(headers)
        if date_col_idx < 0:
            return None
        row = self._conn.execute("SELECT cells_json FROM day_items ORDER BY position ASC LIMIT 1").fetchone()
        if row is None:
            return None
        cells = json.loads(row["cells_json"])
        if 0 <= date_col_idx < len(cells):
            return parse_cielo_date_iso(cells[date_col_idx])
        return None

    def _load_today_unlocked(self) -> dict[str, Any]:
        state = self._conn.execute("SELECT * FROM day_state WHERE id = 1").fetchone()
        if state is None:
            return _empty_day(self._current_day(), self.reset_hour)

        items = self._conn.execute(
            """
            SELECT tid, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at, import_id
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

        # Also keep track of the active Cielo sale date (derived from the rows' Data da venda)
        cielo_date = self._detect_active_cielo_date_unlocked(state["headers_json"])

        return {
            "date": state["business_day"],
            "cielo_date": cielo_date,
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
                    "lancado_por": r["lancado_por"],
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
        if not isinstance(headers, list) or not isinstance(rows, list):
            raise ValueError("Formato inválido para cabeçalhos ou linhas.")
        if len(headers) > MAX_IMPORT_HEADERS:
            raise ValueError(f"Limite máximo de {MAX_IMPORT_HEADERS} colunas excedido.")
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f"Limite máximo de {MAX_IMPORT_ROWS} linhas por importação excedido.")
        clean_headers = [str(h or "").strip() for h in headers]

        if not clean_headers:
            raise ValueError("Nenhuma coluna válida foi enviada na importação.")

        with self._lock:
            self._ensure_current_day_unlocked()
            now_str = self._now().isoformat()
            cur_business_day = self._current_day()

            state = self._conn.execute(
                "SELECT version, headers_json FROM day_state WHERE id = 1"
            ).fetchone()
            active_cielo_date = self._detect_active_cielo_date_unlocked(state["headers_json"])

            # Group incoming rows by their real Cielo `Data da venda` so different dates NEVER mix
            in_date_col = self._find_date_col_idx(clean_headers)
            grouped_incoming: dict[str, list[dict[str, Any]]] = {}
            for incoming in rows:
                in_cells = incoming.get("cells") or []
                sale_date = None
                if 0 <= in_date_col < len(in_cells):
                    sale_date = parse_cielo_date_iso(in_cells[in_date_col])
                target_date = sale_date or active_cielo_date or cur_business_day
                grouped_incoming.setdefault(target_date, []).append(incoming)

            sorted_dates = sorted(grouped_incoming.keys())
            newest_incoming_date = sorted_dates[-1] if sorted_dates else (active_cielo_date or cur_business_day)

            archived_previous_date: str | None = None
            routed_to_history: list[dict[str, Any]] = []
            active_rows_to_import: list[dict[str, Any]] = []

            if active_cielo_date is None:
                # Active screen is empty: newest date goes to active screen, any older dates in same file go to History
                active_target_date = newest_incoming_date
                active_rows_to_import = grouped_incoming.get(active_target_date, [])
                for older_date in sorted_dates:
                    if older_date != active_target_date:
                        stats = self._align_headers_and_merge_history_day_unlocked(
                            older_date,
                            clean_headers,
                            grouped_incoming[older_date],
                            ignored_count=0,
                            now_str=now_str,
                            overwrite_pending_with_lancado=False,
                        )
                        routed_to_history.append({"date": older_date, **stats})
            elif newest_incoming_date > active_cielo_date:
                # Incoming spreadsheet is for a NEWER Cielo date:
                # Automatically archive the currently open date into History and start active screen fresh with the newer date!
                self._archive_active_day_to_history_unlocked(fallback_date=active_cielo_date, now_str=now_str)
                self._conn.execute("DELETE FROM day_items")
                self._conn.execute("DELETE FROM day_imports")
                self._conn.execute(
                    "UPDATE day_state SET headers_json = '[]', ignored_count = 0 WHERE id = 1"
                )
                archived_previous_date = active_cielo_date

                active_target_date = newest_incoming_date
                active_rows_to_import = grouped_incoming.get(active_target_date, [])
                for older_date in sorted_dates:
                    if older_date != active_target_date:
                        stats = self._align_headers_and_merge_history_day_unlocked(
                            older_date,
                            clean_headers,
                            grouped_incoming[older_date],
                            ignored_count=0,
                            now_str=now_str,
                            overwrite_pending_with_lancado=False,
                        )
                        routed_to_history.append({"date": older_date, **stats})
            else:
                # Active screen already holds a date >= newest_incoming_date:
                # - Rows matching `active_cielo_date` merge into active screen as usual
                # - Rows from OLDER dates go directly into their respective History dates (never polluting active day!)
                active_rows_to_import = grouped_incoming.get(active_cielo_date, [])
                for d in sorted_dates:
                    if d != active_cielo_date:
                        stats = self._align_headers_and_merge_history_day_unlocked(
                            d,
                            clean_headers,
                            grouped_incoming[d],
                            ignored_count=ignored_count if len(sorted_dates) == 1 else 0,
                            now_str=now_str,
                            overwrite_pending_with_lancado=False,
                        )
                        routed_to_history.append({"date": d, **stats})

            # If ALL rows belonged to older Cielo dates (routed directly to History), keep active screen untouched!
            if not active_rows_to_import and routed_to_history:
                self._conn.commit()
                day_data = self._load_today_unlocked()
                total_added = sum(r["added"] for r in routed_to_history)
                total_pres_done = sum(r["preserved_done"] for r in routed_to_history)
                total_pres_pend = sum(r["preserved_pending"] for r in routed_to_history)
                total_dups = sum(r["duplicates_in_file"] for r in routed_to_history)
                return {
                    "day": day_data,
                    "summary": {
                        "added": total_added,
                        "preserved_total": total_pres_done + total_pres_pend,
                        "preserved_done": total_pres_done,
                        "preserved_pending": total_pres_pend,
                        "duplicates_in_file": total_dups,
                        "ignored_count": max(0, int(ignored_count or 0)),
                        "total_after": len(day_data["rows"]),
                        "filename": safe_filename,
                        "shift": safe_shift,
                        "at": now_str,
                        "archived_previous_date": archived_previous_date,
                        "routed_to_history": routed_to_history,
                    },
                }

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

            # Check permanent history ONLY for incoming TIDs (uses idx_history_items_tid instead of full scan)
            incoming_tids = list(
                {
                    str(r.get("tid", "")).strip()
                    for r in active_rows_to_import
                    if str(r.get("tid", "")).strip()
                }
            )
            history_launched_by_tid: dict[str, tuple[Any, Any, Any]] = {}
            chunk_size = 400
            for start in range(0, len(incoming_tids), chunk_size):
                chunk = incoming_tids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                for r in self._conn.execute(
                    f"SELECT tid, turno, lancado_por, lancado_em FROM history_items WHERE status = 'lancado' AND tid IN ({placeholders})",
                    chunk,
                ).fetchall():
                    history_launched_by_tid[r["tid"]] = (
                        r["turno"],
                        r["lancado_por"],
                        r["lancado_em"],
                    )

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
            for incoming in active_rows_to_import:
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

                if tid in history_launched_by_tid:
                    h_turno, h_lancado_por, h_lancado_em = history_launched_by_tid[tid]
                    init_status = "lancado"
                    init_turno = h_turno
                    init_lancado_por = h_lancado_por
                    init_lancado_em = h_lancado_em
                    preserved_done += 1
                else:
                    init_status = "pendente"
                    init_turno = None
                    init_lancado_por = None
                    init_lancado_em = None
                    added += 1

                to_insert.append(
                    (
                        tid,
                        next_pos,
                        json.dumps(aligned_cells, ensure_ascii=False),
                        valor_bruto,
                        init_status,
                        init_turno,
                        init_lancado_por,
                        init_lancado_em,
                        now_str,
                        import_seq,
                    )
                )
                existing_status_by_tid[tid] = init_status
                next_pos += 1

            if to_insert:
                self._conn.executemany(
                    """
                    INSERT INTO day_items
                        (tid, position, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at, import_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                "archived_previous_date": archived_previous_date,
                "routed_to_history": routed_to_history,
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
        lancado_por: str | None = None,
        allow_override: bool = True,
    ) -> dict[str, Any]:
        safe_tid = str(tid or "").strip()
        if not safe_tid:
            raise ValueError("TID obrigatório.")
        if status not in VALID_STATUSES:
            raise ValueError("Status inválido. Use 'lancado' ou 'pendente'.")
        safe_shift = str(shift or "").strip()[:40] or "Faturamento"
        safe_por = str(lancado_por or "").strip()[:80] or None

        with self._lock:
            self._ensure_current_day_unlocked()
            item_row = self._conn.execute(
                "SELECT * FROM day_items WHERE tid = ?",
                (safe_tid,),
            ).fetchone()
            if item_row is None:
                raise KeyError("TID não encontrado nas vendas de hoje.")

            owner_shift = item_row["turno"]
            if (
                not allow_override
                and item_row["status"] == "lancado"
                and owner_shift
                and owner_shift != safe_shift
            ):
                raise PermissionError(
                    f"Esta venda foi lançada pelo turno '{owner_shift}'. Somente '{owner_shift}', Supervisor ou Admin podem alterar."
                )

            state = self._conn.execute(
                "SELECT version FROM day_state WHERE id = 1"
            ).fetchone()
            next_version = int(state["version"]) + 1
            now_str = self._now().isoformat()
            turno = safe_shift if status == "lancado" else None
            por = safe_por if status == "lancado" else None
            lancado_em = now_str if status == "lancado" else None

            self._conn.execute(
                """
                UPDATE day_items
                SET status = ?, turno = ?, lancado_por = ?, lancado_em = ?
                WHERE tid = ?
                """,
                (status, turno, por, lancado_em, safe_tid),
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
                    "lancado_por": por,
                    "lancado_em": lancado_em,
                    "added_at": item_row["added_at"],
                    "import_id": int(item_row["import_id"]),
                },
                "version": next_version,
                "updated_at": now_str,
            }

    # =========================================================
    # HISTÓRICO PERMANENTE (POR DATA DA VENDA DA CIELO)
    # =========================================================

    def list_history_days(self) -> list[dict[str, Any]]:
        with self._lock:
            self._ensure_current_day_unlocked()
            rows = self._conn.execute(
                """
                SELECT
                    d.sale_date,
                    d.version,
                    d.ignored_count,
                    d.archived_at,
                    d.updated_at,
                    COUNT(i.tid) AS total_count,
                    COALESCE(SUM(CASE WHEN i.status = 'lancado' THEN 1 ELSE 0 END), 0) AS done_count,
                    COALESCE(SUM(CASE WHEN i.status != 'lancado' THEN 1 ELSE 0 END), 0) AS pending_count,
                    COALESCE(SUM(i.valor_bruto), 0.0) AS total_bruto,
                    COALESCE(SUM(CASE WHEN i.status = 'lancado' THEN i.valor_bruto ELSE 0.0 END), 0.0) AS total_lancado,
                    COALESCE(SUM(CASE WHEN i.status != 'lancado' THEN i.valor_bruto ELSE 0.0 END), 0.0) AS total_pendente,
                    COALESCE(SUM(CASE WHEN i.status = 'lancado' AND i.turno = 'Faturamento' THEN 1 ELSE 0 END), 0) AS faturamento_count,
                    COALESCE(SUM(CASE WHEN i.status = 'lancado' AND i.turno = 'Recepção' THEN 1 ELSE 0 END), 0) AS recepcao_count
                FROM history_days d
                LEFT JOIN history_items i ON i.sale_date = d.sale_date
                GROUP BY d.sale_date
                ORDER BY d.sale_date DESC
                """
            ).fetchall()

            return [
                {
                    "date": r["sale_date"],
                    "version": int(r["version"]),
                    "total_count": int(r["total_count"]),
                    "done_count": int(r["done_count"]),
                    "pending_count": int(r["pending_count"]),
                    "total_bruto": round(float(r["total_bruto"]), 2),
                    "total_lancado": round(float(r["total_lancado"]), 2),
                    "total_pendente": round(float(r["total_pendente"]), 2),
                    "faturamento_count": int(r["faturamento_count"]),
                    "recepcao_count": int(r["recepcao_count"]),
                    "ignored_count": int(r["ignored_count"]),
                    "archived_at": r["archived_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ]

    def _load_history_day_unlocked(self, sale_date: str) -> dict[str, Any] | None:
        d_row = self._conn.execute(
            "SELECT * FROM history_days WHERE sale_date = ?",
            (sale_date,),
        ).fetchone()
        if d_row is None:
            return None

        items = self._conn.execute(
            """
            SELECT tid, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at
            FROM history_items
            WHERE sale_date = ?
            ORDER BY position ASC
            """,
            (sale_date,),
        ).fetchall()

        return {
            "date": d_row["sale_date"],
            "version": int(d_row["version"]),
            "headers": json.loads(d_row["headers_json"]),
            "ignored_count": int(d_row["ignored_count"]),
            "archived_at": d_row["archived_at"],
            "updated_at": d_row["updated_at"],
            "rows": [
                {
                    "tid": r["tid"],
                    "cells": json.loads(r["cells_json"]),
                    "valor_bruto": round(float(r["valor_bruto"]), 2),
                    "status": r["status"],
                    "turno": r["turno"],
                    "lancado_por": r["lancado_por"],
                    "lancado_em": r["lancado_em"],
                    "added_at": r["added_at"],
                }
                for r in items
            ],
        }

    def get_history_day(
        self,
        sale_date: str,
        *,
        since_version: int | None = None,
    ) -> dict[str, Any]:
        safe_date = validate_iso_date(sale_date)
        with self._lock:
            self._ensure_current_day_unlocked()
            row = self._conn.execute(
                "SELECT version FROM history_days WHERE sale_date = ?",
                (safe_date,),
            ).fetchone()
            if row is None:
                raise KeyError("Data não encontrada no histórico.")

            cur_version = int(row["version"])
            if since_version is not None and since_version == cur_version:
                return {"changed": False, "date": safe_date, "version": cur_version}

            day = self._load_history_day_unlocked(safe_date)
            return {
                "changed": True,
                "date": safe_date,
                "version": cur_version,
                "day": day,
            }

    def toggle_history_item(
        self,
        sale_date: str,
        *,
        tid: str,
        status: str,
        shift: str,
        lancado_por: str | None = None,
        allow_override: bool = True,
    ) -> dict[str, Any]:
        safe_date = validate_iso_date(sale_date)
        safe_tid = str(tid or "").strip()
        if not safe_tid:
            raise ValueError("TID obrigatório.")
        if status not in VALID_STATUSES:
            raise ValueError("Status inválido. Use 'lancado' ou 'pendente'.")
        safe_shift = str(shift or "").strip()[:40] or "Faturamento"
        safe_por = str(lancado_por or "").strip()[:80] or None

        with self._lock:
            self._ensure_current_day_unlocked()
            d_row = self._conn.execute(
                "SELECT version FROM history_days WHERE sale_date = ?",
                (safe_date,),
            ).fetchone()
            if d_row is None:
                raise KeyError("Data não encontrada no histórico.")

            item_row = self._conn.execute(
                "SELECT * FROM history_items WHERE sale_date = ? AND tid = ?",
                (safe_date, safe_tid),
            ).fetchone()
            if item_row is None:
                raise KeyError("TID não encontrado nesta data do histórico.")

            owner_shift = item_row["turno"]
            if (
                not allow_override
                and item_row["status"] == "lancado"
                and owner_shift
                and owner_shift != safe_shift
            ):
                raise PermissionError(
                    f"Esta venda foi lançada pelo turno '{owner_shift}'. Somente '{owner_shift}', Supervisor ou Admin podem alterar."
                )

            next_version = int(d_row["version"]) + 1
            now_str = self._now().isoformat()
            turno = safe_shift if status == "lancado" else None
            por = safe_por if status == "lancado" else None
            lancado_em = now_str if status == "lancado" else None

            item_cells = json.loads(item_row["cells_json"])
            new_search_text = _build_search_text(
                safe_date, safe_tid, item_cells, status, turno, por
            )

            self._conn.execute(
                """
                UPDATE history_items
                SET status = ?, turno = ?, lancado_por = ?, lancado_em = ?, search_text = ?
                WHERE sale_date = ? AND tid = ?
                """,
                (status, turno, por, lancado_em, new_search_text, safe_date, safe_tid),
            )
            self._conn.execute(
                "UPDATE history_days SET version = ?, updated_at = ? WHERE sale_date = ?",
                (next_version, now_str, safe_date),
            )
            self._conn.commit()

            return {
                "item": {
                    "tid": item_row["tid"],
                    "cells": json.loads(item_row["cells_json"]),
                    "valor_bruto": round(float(item_row["valor_bruto"]), 2),
                    "status": status,
                    "turno": turno,
                    "lancado_por": por,
                    "lancado_em": lancado_em,
                    "added_at": item_row["added_at"],
                },
                "version": next_version,
                "updated_at": now_str,
            }

    def import_history_rows(
        self,
        sale_date: str,
        *,
        filename: str,
        shift: str,
        headers: list[str],
        rows: list[dict[str, Any]],
        ignored_count: int = 0,
    ) -> dict[str, Any]:
        """Allow late update/merge into a specific historical date (e.g. unexpected post-day adjustment)."""
        safe_date = validate_iso_date(sale_date)
        safe_shift = shift if shift in VALID_SHIFTS else "Faturamento"
        safe_filename = str(filename or "planilha.xlsx").strip()[:200]
        if not isinstance(headers, list) or not isinstance(rows, list):
            raise ValueError("Formato inválido para cabeçalhos ou linhas.")
        if len(headers) > MAX_IMPORT_HEADERS:
            raise ValueError(f"Limite máximo de {MAX_IMPORT_HEADERS} colunas excedido.")
        if len(rows) > MAX_IMPORT_ROWS:
            raise ValueError(f"Limite máximo de {MAX_IMPORT_ROWS} linhas por importação excedido.")
        clean_headers = [str(h or "").strip() for h in headers]

        if not clean_headers:
            raise ValueError("Nenhuma coluna válida foi enviada na importação.")

        with self._lock:
            self._ensure_current_day_unlocked()
            now_str = self._now().isoformat()
            merge_stats = self._align_headers_and_merge_history_day_unlocked(
                safe_date,
                clean_headers,
                rows,
                ignored_count=ignored_count,
                now_str=now_str,
                overwrite_pending_with_lancado=False,
            )
            self._conn.commit()

            day_data = self._load_history_day_unlocked(safe_date)
            summary = {
                **merge_stats,
                "ignored_count": max(0, int(ignored_count or 0)),
                "total_after": len(day_data["rows"]) if day_data else 0,
                "filename": safe_filename,
                "shift": safe_shift,
                "at": now_str,
            }
            return {
                "day": day_data,
                "summary": summary,
            }

    def search_history(
        self,
        *,
        q: str = "",
        status: str = "all",
        shift: str = "all",
        limit: int = 200,
    ) -> dict[str, Any]:
        """Global search across all archived Cielo dates using SQL-level filtering."""
        query_norm = str(q or "").strip().lower()
        safe_limit = max(1, min(int(limit or 200), 500))

        where_clauses: list[str] = []
        params: list[Any] = []

        if status == "lancado":
            where_clauses.append("i.status = 'lancado'")
        elif status == "pendente":
            where_clauses.append("i.status = 'pendente'")

        if shift in VALID_SHIFTS:
            where_clauses.append("i.turno = ?")
            params.append(shift)

        if query_norm:
            escaped = query_norm.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where_clauses.append("i.search_text LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._lock:
            self._ensure_current_day_unlocked()
            agg = self._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_matched,
                    COALESCE(SUM(i.valor_bruto), 0.0) AS total_valor,
                    COALESCE(SUM(CASE WHEN i.status = 'lancado' THEN 1 ELSE 0 END), 0) AS done_count,
                    COALESCE(SUM(CASE WHEN i.status != 'lancado' THEN 1 ELSE 0 END), 0) AS pending_count
                FROM history_items i
                {where_sql}
                """,
                params,
            ).fetchone()

            sql_rows = self._conn.execute(
                f"""
                SELECT
                    i.sale_date,
                    i.tid,
                    i.cells_json,
                    i.valor_bruto,
                    i.status,
                    i.turno,
                    i.lancado_por,
                    i.lancado_em,
                    d.headers_json
                FROM history_items i
                JOIN history_days d ON d.sale_date = i.sale_date
                {where_sql}
                ORDER BY i.sale_date DESC, i.position ASC
                LIMIT ?
                """,
                [*params, safe_limit],
            ).fetchall()

            results = [
                {
                    "sale_date": r["sale_date"],
                    "headers": json.loads(r["headers_json"]),
                    "tid": r["tid"],
                    "cells": json.loads(r["cells_json"]),
                    "valor_bruto": round(float(r["valor_bruto"]), 2),
                    "status": r["status"],
                    "turno": r["turno"],
                    "lancado_por": r["lancado_por"],
                    "lancado_em": r["lancado_em"],
                }
                for r in sql_rows
            ]

            total_matched = int(agg["total_matched"])
            return {
                "results": results,
                "total_matched": total_matched,
                "truncated": total_matched > len(results),
                "total_valor": round(float(agg["total_valor"]), 2),
                "done_count": int(agg["done_count"]),
                "pending_count": int(agg["pending_count"]),
            }
