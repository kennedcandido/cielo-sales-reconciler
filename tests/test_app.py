"""Automated tests for Cielo Sales Reconciler (SQLite WAL, TID merge, 06:00 AM archiving & editable history)."""

from __future__ import annotations

import datetime
import gzip
import http.cookiejar
import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from backend.auth import ShiftAuthManager, hash_pin, is_hashed_pin, verify_pin
from backend.storage import (
    SqliteDayStore,
    business_day_for,
    parse_cielo_date_iso,
    parse_valor_br,
)
from server import BASE_DIR, CieloHTTPServer


class FakeClock:
    def __init__(self, dt: datetime.datetime) -> None:
        self.current = dt

    def __call__(self) -> datetime.datetime:
        return self.current


class TestHelpers(unittest.TestCase):
    def test_br_currency_with_thousands(self) -> None:
        self.assertAlmostEqual(parse_valor_br("1.234,56"), 1234.56)
        self.assertAlmostEqual(parse_valor_br("R$ 12.345,67"), 12345.67)
        self.assertAlmostEqual(parse_valor_br("1.234.567,89"), 1234567.89)
        self.assertAlmostEqual(parse_valor_br("420,00"), 420.0)
        self.assertAlmostEqual(parse_valor_br("R$ 15,188.37"), 15188.37)
        self.assertAlmostEqual(parse_valor_br("1.234"), 1234.0)
        self.assertAlmostEqual(parse_valor_br(1850.5), 1850.5)
        self.assertAlmostEqual(parse_valor_br(""), 0.0)

    def test_cielo_date_parsing(self) -> None:
        self.assertEqual(parse_cielo_date_iso("14/12/2026"), "2026-12-14")
        self.assertEqual(parse_cielo_date_iso("2026-12-15"), "2026-12-15")
        self.assertEqual(parse_cielo_date_iso(46371), "2026-12-15")
        self.assertIsNone(parse_cielo_date_iso(""))
        self.assertIsNone(parse_cielo_date_iso("invalid"))

    def test_business_day_rollover_at_6am(self) -> None:
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 14, 14, 0), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 0, 30), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 5, 59), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 6, 0), 6), "2026-12-15")


class TestWalHistoryAndApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.clock = FakeClock(datetime.datetime(2026, 12, 15, 14, 0, 0))
        self.store = SqliteDayStore(Path(self.tmpdir.name), reset_hour=6, clock=self.clock)
        self.server = CieloHTTPServer(("127.0.0.1", 0), store=self.store, static_root=BASE_DIR)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.store.close()
        self.tmpdir.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = None
        headers = dict(extra_headers or {})
        if method in ("POST", "DELETE") and "X-Requested-With" not in headers:
            headers["X-Requested-With"] = "CieloApp"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_sqlite_wal_mode(self) -> None:
        status, health = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["storage"], "sqlite-wal")
        self.assertEqual(health["reset_hour"], 6)

        with sqlite3.connect(str(self.store.db_path)) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")

    def test_handoff_merge_6am_cielo_date_archiving_and_editable_history(self) -> None:
        headers = [
            "Data da venda",
            "Hora da venda",
            "Forma de pagamento",
            "Quantidade total de parcelas",
            "Bandeira",
            "Valor bruto",
            "TID",
        ]

        # 15/12 14:00 - Faturamento imports spreadsheet containing sales from 14/12 and 15/12
        # -> 15/12 (newest date) goes to active screen; 14/12 (older date) goes straight to History!
        st1, imp1 = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo_14h.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "ignored_count": 3,
                "rows": [
                    {
                        "tid": "TID-001",
                        "cells": ["15/12/2026", "09:10", "Crédito parcelado loja", 10, "Visa", 1850.0, "TID-001"],
                        "valor_bruto": 1850.0,
                    },
                    {
                        "tid": "TID-002",
                        "cells": ["15/12/2026", "10:20", "Crédito à vista", "", "Mastercard", 2490.5, "TID-002"],
                        "valor_bruto": 2490.5,
                    },
                    {
                        "tid": "TID-OLD",
                        "cells": ["14/12/2026", "23:40", "Crédito parcelado loja", 6, "Elo", 420.0, "TID-OLD"],
                        "valor_bruto": 420.0,
                    },
                ],
            },
        )
        self.assertEqual(st1, 200)
        self.assertEqual(imp1["summary"]["added"], 2)  # Only 15/12 rows in active screen
        self.assertEqual(imp1["day"]["cielo_date"], "2026-12-15")
        self.assertEqual(len(imp1["summary"]["routed_to_history"]), 1)
        self.assertEqual(imp1["summary"]["routed_to_history"][0]["date"], "2026-12-14")

        # Mark TID-OLD as launched directly in History (2026-12-14)
        self._req(
            "POST",
            "/api/history/2026-12-14/toggle",
            {"tid": "TID-OLD", "status": "lancado", "shift": "Faturamento"},
        )

        # Faturamento launches TID-001 on active screen; TID-002 stays pending
        st_t1, t1 = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-001", "status": "lancado", "shift": "Faturamento"},
        )
        self.assertEqual(st_t1, 200)
        orig_ts = t1["item"]["lancado_em"]

        # 15/12 18:15 - Recepção uploads updated spreadsheet (merges without losing TID-001)
        self.clock.current = datetime.datetime(2026, 12, 15, 18, 15, 0)
        st2, imp2 = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo_18h.xlsx",
                "shift": "Recepção",
                "headers": headers,
                "ignored_count": 5,
                "rows": [
                    {
                        "tid": "TID-001",
                        "cells": ["15/12/2026", "09:10", "Crédito parcelado loja", 10, "Visa", 9999.99, "TID-001"],
                        "valor_bruto": 9999.99,
                    },
                    {
                        "tid": "TID-003",
                        "cells": ["15/12/2026", "18:05", "Crédito parcelado loja", 3, "Visa", 1100.0, "TID-003"],
                        "valor_bruto": 1100.0,
                    },
                ],
            },
        )
        self.assertEqual(st2, 200)
        self.assertEqual(imp2["summary"]["added"], 1)
        self.assertEqual(imp2["summary"]["preserved_done"], 1)

        # 16/12 00:45 (still before 06:00) -> stays on active screen, not archived yet
        self.clock.current = datetime.datetime(2026, 12, 16, 0, 45, 0)
        _, poll = self._req(
            "GET", f"/api/today?since_version={imp2['day']['version']}&since_day=2026-12-15"
        )
        self.assertFalse(poll["changed"])

        # 16/12 06:00 -> active screen clears AND final state is archived by Cielo Data da venda!
        self.clock.current = datetime.datetime(2026, 12, 16, 6, 0, 0)
        st_new, new_day = self._req(
            "GET", f"/api/today?since_version={imp2['day']['version']}&since_day=2026-12-15"
        )
        self.assertEqual(st_new, 200)
        self.assertTrue(new_day["changed"])
        self.assertEqual(new_day["date"], "2026-12-16")
        self.assertEqual(new_day["day"]["rows"], [])

        # Check History list: BOTH Cielo dates (2026-12-15 and 2026-12-14) were archived accurately!
        st_h, hist = self._req("GET", "/api/history")
        self.assertEqual(st_h, 200)
        days_by_date = {d["date"]: d for d in hist["days"]}
        self.assertIn("2026-12-15", days_by_date)
        self.assertIn("2026-12-14", days_by_date)

        # 2026-12-14 has 1 launched, 0 pending
        self.assertEqual(days_by_date["2026-12-14"]["done_count"], 1)
        self.assertEqual(days_by_date["2026-12-14"]["pending_count"], 0)

        # 2026-12-15 has 1 launched (TID-001) and 2 pending (TID-002, TID-003) clearly identified!
        self.assertEqual(days_by_date["2026-12-15"]["done_count"], 1)
        self.assertEqual(days_by_date["2026-12-15"]["pending_count"], 2)

        # Open 2026-12-15 in History and verify original timestamp preserved
        st_hd, hd = self._req("GET", "/api/history/2026-12-15")
        self.assertEqual(st_hd, 200)
        h_by_tid = {r["tid"]: r for r in hd["day"]["rows"]}
        self.assertEqual(h_by_tid["TID-001"]["status"], "lancado")
        self.assertEqual(h_by_tid["TID-001"]["lancado_em"], orig_ts)
        self.assertEqual(h_by_tid["TID-002"]["status"], "pendente")

        # Editability: regularize TID-002 in History as Recepção
        st_ht, ht = self._req(
            "POST",
            "/api/history/2026-12-15/toggle",
            {"tid": "TID-002", "status": "lancado", "shift": "Recepção"},
        )
        self.assertEqual(st_ht, 200)
        self.assertEqual(ht["item"]["status"], "lancado")
        self.assertEqual(ht["item"]["turno"], "Recepção")

        # Late merge inside History for 2026-12-15: preserves TID-001 & TID-002, adds TID-LATE
        st_hi, hi = self._req(
            "POST",
            "/api/history/2026-12-15/import",
            {
                "filename": "cielo_15dez_revisado.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "rows": [
                    {
                        "tid": "TID-001",
                        "cells": ["15/12/2026", "09:10", "Crédito parcelado loja", 10, "Visa", 1850.0, "TID-001"],
                        "valor_bruto": 1850.0,
                    },
                    {
                        "tid": "TID-LATE",
                        "cells": ["15/12/2026", "23:55", "Crédito à vista", "", "Amex", 800.0, "TID-LATE"],
                        "valor_bruto": 800.0,
                    },
                ],
            },
        )
        self.assertEqual(st_hi, 200)
        self.assertEqual(hi["summary"]["added"], 1)
        self.assertEqual(hi["summary"]["preserved_done"], 1)

        # Global search across all archived dates
        st_s1, s1 = self._req("GET", "/api/history/search?q=Amex")
        self.assertEqual(st_s1, 200)
        self.assertEqual(s1["total_matched"], 1)
        self.assertEqual(s1["results"][0]["tid"], "TID-LATE")
        self.assertEqual(s1["results"][0]["sale_date"], "2026-12-15")

        st_s2, s2 = self._req("GET", "/api/history/search?status=pendente")
        self.assertEqual(st_s2, 200)
        self.assertEqual(s2["total_matched"], 2)  # TID-003 and TID-LATE

        # Cross-day duplicate protection + date routing:
        # Uploading a spreadsheet with 16/12 (new) + 15/12 (already in history) routes 15/12 to History
        # and keeps only 16/12 on the active screen!
        st_dup, dup = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo_16dez.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "rows": [
                    {
                        "tid": "TID-001",
                        "cells": ["15/12/2026", "09:10", "Crédito parcelado loja", 10, "Visa", 1850.0, "TID-001"],
                        "valor_bruto": 1850.0,
                    },
                    {
                        "tid": "TID-NEW-16",
                        "cells": ["16/12/2026", "09:00", "Crédito à vista", "", "Visa", 500.0, "TID-NEW-16"],
                        "valor_bruto": 500.0,
                    },
                ],
            },
        )
        self.assertEqual(st_dup, 200)
        self.assertEqual(dup["summary"]["added"], 1)
        self.assertEqual(dup["day"]["cielo_date"], "2026-12-16")
        self.assertEqual(len(dup["day"]["rows"]), 1)
        self.assertEqual(dup["day"]["rows"][0]["tid"], "TID-NEW-16")
        self.assertEqual(dup["summary"]["routed_to_history"][0]["date"], "2026-12-15")
        self.assertEqual(dup["summary"]["routed_to_history"][0]["preserved_done"], 1)

        # Now upload an older date (15/12) alone while 16/12 is open -> MUST NOT mix into 16/12!
        st_old_only, old_only = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "demo_dia_15dez.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "rows": [
                    {
                        "tid": "TID-15-EXTRA",
                        "cells": ["15/12/2026", "22:00", "Crédito à vista", "", "Visa", 300.0, "TID-15-EXTRA"],
                        "valor_bruto": 300.0,
                    }
                ],
            },
        )
        self.assertEqual(st_old_only, 200)
        # Active screen still has ONLY 16/12 (1 row)!
        self.assertEqual(old_only["day"]["cielo_date"], "2026-12-16")
        self.assertEqual(len(old_only["day"]["rows"]), 1)
        self.assertEqual(old_only["summary"]["routed_to_history"][0]["date"], "2026-12-15")
        self.assertEqual(old_only["summary"]["routed_to_history"][0]["added"], 1)

        # Now upload a NEWER date (17/12) while 16/12 is open -> auto-archives 16/12 to History!
        st_newer, newer = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "demo_dia_17dez.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "rows": [
                    {
                        "tid": "TID-17-1",
                        "cells": ["17/12/2026", "09:30", "Crédito à vista", "", "Visa", 750.0, "TID-17-1"],
                        "valor_bruto": 750.0,
                    }
                ],
            },
        )
        self.assertEqual(st_newer, 200)
        self.assertEqual(newer["summary"]["archived_previous_date"], "2026-12-16")
        self.assertEqual(newer["day"]["cielo_date"], "2026-12-17")
        self.assertEqual(len(newer["day"]["rows"]), 1)
        _, h_after = self._req("GET", "/api/history")
        self.assertIn("2026-12-16", {d["date"] for d in h_after["days"]})

    def test_static_security_and_assets(self) -> None:
        for url in ("/", "/index.html", "/css/styles.css", "/js/app.js", "/vendor/xlsx.full.min.js"):
            with urllib.request.urlopen(f"{self.base_url}{url}", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertGreater(len(resp.read()), 0)

        for blocked in (
            "/server.py",
            "/backend/storage.py",
            "/data/cielo.db",
            "/deploy/windows/start_cielo.bat",
            "/../etc/passwd",
        ):
            st, _ = self._req("GET", blocked)
            self.assertIn(st, (403, 404))

    def test_gzip_etag_and_vendor_cache(self) -> None:
        vendor_path = (BASE_DIR / "vendor" / "xlsx.full.min.js").resolve()
        raw_expected = vendor_path.read_bytes()

        # 1. Request /vendor/xlsx.full.min.js with Accept-Encoding: gzip
        req_gz = urllib.request.Request(
            f"{self.base_url}/vendor/xlsx.full.min.js",
            headers={"Accept-Encoding": "gzip, deflate"},
        )
        with urllib.request.urlopen(req_gz, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            self.assertEqual(resp.headers.get("Vary"), "Accept-Encoding")
            etag = resp.headers.get("ETag")
            self.assertTrue(etag)
            compressed = resp.read()
            self.assertLess(len(compressed), len(raw_expected) // 2)
            self.assertEqual(gzip.decompress(compressed), raw_expected)

        self.assertIn(vendor_path, self.server._vendor_cache)

        # 2. Conditional GET with matching If-None-Match -> 304 Not Modified
        req_304 = urllib.request.Request(
            f"{self.base_url}/vendor/xlsx.full.min.js",
            headers={"If-None-Match": etag, "Accept-Encoding": "gzip"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req_304, timeout=5)
        self.assertEqual(ctx.exception.code, 304)
        ctx.exception.close()

        # 3. Large JSON API response (> 1 KB) compressed with gzip when requested
        headers = ["Data da venda", "Bandeira", "Valor bruto", "TID"]
        rows = [
            {
                "tid": f"TID-GZ-{i:03d}",
                "cells": ["15/12/2026", "Mastercard", 100.0 + i, f"TID-GZ-{i:03d}"],
                "valor_bruto": 100.0 + i,
            }
            for i in range(25)
        ]
        st_imp, _ = self._req(
            "POST",
            "/api/today/import",
            {"filename": "bulk.xlsx", "shift": "Faturamento", "headers": headers, "rows": rows},
        )
        self.assertEqual(st_imp, 200)

        req_json_gz = urllib.request.Request(
            f"{self.base_url}/api/today",
            headers={"Accept-Encoding": "gzip"},
        )
        with urllib.request.urlopen(req_json_gz, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
            payload = json.loads(gzip.decompress(resp.read()).decode("utf-8"))
            self.assertEqual(len(payload["day"]["rows"]), 25)

    def test_sql_search_history_and_legacy_backfill(self) -> None:
        # Simulate a legacy database missing the new `search_text` column in `history_items`
        with tempfile.TemporaryDirectory() as legacy_dir:
            legacy_db = Path(legacy_dir) / "cielo.db"
            conn = sqlite3.connect(str(legacy_db))
            conn.executescript(
                """
                CREATE TABLE history_days (
                    sale_date TEXT PRIMARY KEY,
                    version INTEGER NOT NULL DEFAULT 1,
                    headers_json TEXT NOT NULL DEFAULT '[]',
                    ignored_count INTEGER NOT NULL DEFAULT 0,
                    archived_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE history_items (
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
                    PRIMARY KEY (sale_date, tid)
                );
                """
            )
            conn.execute(
                "INSERT INTO history_days (sale_date, version, headers_json, ignored_count, archived_at, updated_at) VALUES (?, 1, ?, 0, ?, ?)",
                (
                    "2026-12-10",
                    json.dumps(["Data da venda", "Bandeira", "Valor bruto", "TID"]),
                    "2026-12-11T06:00:00",
                    "2026-12-11T06:00:00",
                ),
            )
            conn.execute(
                """
                INSERT INTO history_items
                (sale_date, tid, position, cells_json, valor_bruto, status, turno, lancado_por, lancado_em, added_at)
                VALUES (?, ?, 0, ?, ?, 'lancado', 'Faturamento', ?, '2026-12-10T15:30:00', '2026-12-10T14:00:00')
                """,
                (
                    "2026-12-10",
                    "TID-LEG-99",
                    json.dumps(["10/12/2026", "Mastercard", 1500.0, "TID-LEG-99"]),
                    1500.0,
                    "Maria — Fat 02",
                ),
            )
            conn.commit()
            conn.close()

            legacy_store = SqliteDayStore(Path(legacy_dir), reset_hour=6)
            try:
                # Backfilled search_text should find by nickname, card brand, date, and TID
                r_nick = legacy_store.search_history(q="Maria")
                self.assertEqual(r_nick["total_matched"], 1)
                self.assertAlmostEqual(r_nick["total_valor"], 1500.0)
                self.assertEqual(r_nick["results"][0]["tid"], "TID-LEG-99")

                r_brand = legacy_store.search_history(q="mastercard", status="lancado", shift="Faturamento")
                self.assertEqual(r_brand["total_matched"], 1)

                # SQL LIKE wildcards must be escaped so "%" does not match unrelated rows
                r_wild = legacy_store.search_history(q="%")
                self.assertEqual(r_wild["total_matched"], 0)

                # Toggling back to pendente clears lancado_por and refreshes search_text
                legacy_store.toggle_history_item(
                    "2026-12-10",
                    tid="TID-LEG-99",
                    status="pendente",
                    shift="Faturamento",
                )
                r_after = legacy_store.search_history(q="Maria")
                self.assertEqual(r_after["total_matched"], 0)
            finally:
                legacy_store.close()

    def test_security_headers_csrf_and_sanitized_errors(self) -> None:
        # 1. Security headers + hidden Python version banner
        with urllib.request.urlopen(f"{self.base_url}/", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
            self.assertEqual(resp.headers.get("Referrer-Policy"), "no-referrer")
            self.assertIn("script-src 'self'", resp.headers.get("Content-Security-Policy", ""))
            self.assertNotIn("unsafe-inline", resp.headers.get("Content-Security-Policy", "").split("script-src")[1].split(";")[0])
            self.assertNotIn("Python", resp.headers.get("Server", ""))

        # HSTS sent only when behind trusted proxy with X-Forwarded-Proto: https
        self.server.trusted_proxies = {"127.0.0.1"}
        req_https = urllib.request.Request(
            f"{self.base_url}/api/health",
            headers={"X-Forwarded-Proto": "https"},
        )
        with urllib.request.urlopen(req_https, timeout=5) as resp:
            self.assertIn("max-age=", resp.headers.get("Strict-Transport-Security", ""))
        self.server.trusted_proxies = set()

        # 2. CSRF protection: missing X-Requested-With -> 403
        req_no_xrw = urllib.request.Request(
            f"{self.base_url}/api/today/toggle",
            data=json.dumps({"tid": "X", "status": "lancado", "shift": "Faturamento"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx_no_xrw:
            urllib.request.urlopen(req_no_xrw, timeout=5)
        self.assertEqual(ctx_no_xrw.exception.code, 403)
        ctx_no_xrw.exception.close()

        # Cross-site Sec-Fetch-Site -> 403
        st_cs, _ = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "X", "status": "lancado", "shift": "Faturamento"},
            extra_headers={"Sec-Fetch-Site": "cross-site"},
        )
        self.assertEqual(st_cs, 403)

        # Foreign Origin -> 403
        st_orig, _ = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "X", "status": "lancado", "shift": "Faturamento"},
            extra_headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(st_orig, 403)

        # Non-JSON Content-Type -> 400
        st_ct, _ = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "X", "status": "lancado", "shift": "Faturamento"},
            extra_headers={"Content-Type": "text/plain"},
        )
        self.assertEqual(st_ct, 400)

        # 3. Import column limit enforced
        too_many_headers = [f"Col{i}" for i in range(60)]
        st_lim, _ = self._req(
            "POST",
            "/api/today/import",
            {"filename": "bad.xlsx", "shift": "Faturamento", "headers": too_many_headers, "rows": []},
        )
        self.assertEqual(st_lim, 400)

        # 4. Internal 500 errors must NOT leak exception details
        orig_get_today = self.store.get_today
        def _boom(**_kwargs: object) -> dict:
            raise RuntimeError("secret-internal-path-/opt/private.db")
        self.store.get_today = _boom  # type: ignore[method-assign]
        try:
            st_500, body_500 = self._req("GET", "/api/today")
            self.assertEqual(st_500, 500)
            self.assertNotIn("secret-internal-path", body_500.get("error", ""))
            self.assertEqual(body_500.get("error"), "Erro interno no servidor.")
        finally:
            self.store.get_today = orig_get_today  # type: ignore[method-assign]


class TestShiftAuthAndStationLocks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name)
        config = {
            "enabled": True,
            "localhost_default_shift": None,
            "pins": {
                "faturamento": "1111",
                "recepcao": "2222",
                "leitura": "",
                "supervisor": "3333",
                "admin": "9999",
            },
            "stations": [
                {"ip": "192.168.1.101", "shift": "Faturamento", "label": "Ana — Fat 01"},
                {"ip": "192.168.1.201", "shift": "Recepção", "label": ""},
                {"ip": "192.168.1.250", "shift": "Leitura", "label": "Gerência"},
            ],
            "session_ttl_hours": 8,
        }
        (self.data_dir / "shift_config.json").write_text(
            json.dumps(config, ensure_ascii=False), encoding="utf-8"
        )
        self.auth = ShiftAuthManager(self.data_dir)
        self.store = SqliteDayStore(self.data_dir, reset_hour=6)
        self.server = CieloHTTPServer(
            ("127.0.0.1", 0),
            store=self.store,
            static_root=BASE_DIR,
            auth=self.auth,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.store.close()
        self.tmpdir.cleanup()

    def _req(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        token: str | None = None,
        *,
        use_cookies: bool = True,
    ) -> tuple[int, dict]:
        data = None
        headers = {}
        if method in ("POST", "DELETE"):
            headers["X-Requested-With"] = "CieloApp"
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["X-Shift-Token"] = token
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        open_fn = self.opener.open if use_cookies else urllib.request.urlopen
        try:
            with open_fn(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    def test_ip_default_shifts_and_pin_isolation(self) -> None:
        # Registered Faturamento IP -> authorized as Faturamento with nickname
        ctx_fat = self.auth.get_context("192.168.1.101")
        self.assertTrue(ctx_fat["authorized"])
        self.assertEqual(ctx_fat["active_shift"], "Faturamento")
        self.assertEqual(ctx_fat["station_label"], "Ana — Fat 01")
        self.assertTrue(ctx_fat["can_write"])

        # Registered Recepção IP -> authorized as Recepção
        ctx_rec = self.auth.get_context("192.168.1.201")
        self.assertTrue(ctx_rec["authorized"])
        self.assertEqual(ctx_rec["active_shift"], "Recepção")
        self.assertTrue(ctx_rec["can_write"])

        # Registered Leitura IP -> authorized for reading, CANNOT write!
        ctx_read = self.auth.get_context("192.168.1.250")
        self.assertTrue(ctx_read["authorized"])
        self.assertEqual(ctx_read["active_shift"], "Leitura")
        self.assertFalse(ctx_read["can_write"])
        with self.assertRaises(PermissionError):
            self.auth.authorize_action("192.168.1.250", requested_shift="Faturamento")

        # Unregistered external IP -> NOT authorized at all!
        ctx_ext = self.auth.get_context("192.168.1.99")
        self.assertFalse(ctx_ext["authorized"])
        self.assertFalse(ctx_ext["registered"])
        with self.assertRaises(PermissionError):
            self.auth.require_authorized_read("192.168.1.99")

        # Normal shift PIN rejected on unregistered IP (only Supervisor or Admin allowed)
        with self.assertRaises(PermissionError):
            self.auth.unlock("192.168.1.99", pin="1111")

        # Admin PIN grants temporary access on unregistered IP
        adm = self.auth.unlock("192.168.1.99", pin="9999")
        self.assertTrue(adm["context"]["authorized"])
        self.assertTrue(adm["context"]["can_switch_freely"])

        # Registered Recepção PC can unlock Faturamento with Faturamento PIN (IP-bound token)
        unlocked = self.auth.unlock("192.168.1.201", pin="1111")
        token = unlocked["token"]
        self.assertEqual(unlocked["context"]["active_shift"], "Faturamento")
        authz = self.auth.authorize_action(
            "192.168.1.201", requested_shift="Faturamento", token=token
        )
        self.assertEqual(authz["shift"], "Faturamento")
        self.assertIsNone(authz["lancado_por"])  # Different shift from station -> no misattribution
        with self.assertRaises(PermissionError):
            self.auth.authorize_action(
                "192.168.1.101", requested_shift="Recepção", token=token
            )

    def test_unregistered_gate_leitura_nickname_and_roles(self) -> None:
        # 127.0.0.1 is NOT registered and localhost_default_shift=None -> blocked on all data routes!
        st, ctx = self._req("GET", "/api/shift/context")
        self.assertEqual(st, 200)
        self.assertTrue(ctx["enabled"])
        self.assertFalse(ctx["authorized"])

        st_today_blocked, _ = self._req("GET", "/api/today")
        self.assertEqual(st_today_blocked, 403)
        st_hist_blocked, _ = self._req("GET", "/api/history")
        self.assertEqual(st_hist_blocked, 403)

        # Normal shift PIN cannot unlock unregistered station
        st_unreg_pin, _ = self._req("POST", "/api/shift/unlock", {"pin": "1111"})
        self.assertEqual(st_unreg_pin, 401)

        # Supervisor unlocks on the gate screen -> sets HttpOnly cookie (raw token NOT leaked in JSON!)
        st_sup, sup = self._req("POST", "/api/shift/unlock", {"pin": "3333"})
        self.assertEqual(st_sup, 200)
        self.assertTrue(sup["authenticated"])
        self.assertNotIn("token", sup)
        self.assertFalse(sup["context"]["authorized"])
        self.assertTrue(sup["context"]["can_manage_stations"])

        # Cookie automatically authenticates POST /api/stations
        st_reg, reg_res = self._req(
            "POST",
            "/api/stations",
            {"ip": "127.0.0.1", "shift": "Faturamento", "label": "Ana — Fat 01"},
        )
        self.assertEqual(st_reg, 200)
        self.assertTrue(reg_res["context"]["authorized"])

        # Lock supervisor session (clears HttpOnly cookie) -> 127.0.0.1 now runs cleanly as registered Faturamento ("Ana — Fat 01")
        self._req("POST", "/api/shift/lock")

        headers = ["Data da venda", "Valor bruto", "TID"]
        st_imp, _ = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "rows": [
                    {"tid": "TID-LOCK-1", "cells": ["15/12/2026", 1000.0, "TID-LOCK-1"], "valor_bruto": 1000.0},
                    {"tid": "TID-LOCK-2", "cells": ["15/12/2026", 500.0, "TID-LOCK-2"], "valor_bruto": 500.0},
                ],
            },
        )
        self.assertEqual(st_imp, 200)

        # Launching as Faturamento stamps BOTH turno="Faturamento" AND lancado_por="Ana — Fat 01"!
        st_l, toggled = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-LOCK-1", "status": "lancado", "shift": "Faturamento"},
        )
        self.assertEqual(st_l, 200)
        self.assertEqual(toggled["item"]["turno"], "Faturamento")
        self.assertEqual(toggled["item"]["lancado_por"], "Ana — Fat 01")

        # Switch to Recepção via PIN (2222) -> cannot unmark Faturamento's row (403),
        # and launching TID-LOCK-2 does NOT stamp "Ana — Fat 01"!
        st_ur, _ = self._req("POST", "/api/shift/unlock", {"pin": "2222"})
        self.assertEqual(st_ur, 200)

        st_forb, _ = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-LOCK-1", "status": "pendente", "shift": "Recepção"},
        )
        self.assertEqual(st_forb, 403)

        st_rec_ok, rec_item = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-LOCK-2", "status": "lancado", "shift": "Recepção"},
        )
        self.assertEqual(st_rec_ok, 200)
        self.assertEqual(rec_item["item"]["turno"], "Recepção")
        self.assertIsNone(rec_item["item"]["lancado_por"])

        # Re-register 127.0.0.1 as "Leitura" via Admin -> can read (200), cannot toggle (403)!
        self._req("POST", "/api/shift/unlock", {"pin": "9999"})
        self._req(
            "POST",
            "/api/stations",
            {"ip": "127.0.0.1", "shift": "Leitura", "label": "Host Servidor"},
        )
        self._req("POST", "/api/shift/lock")

        st_ro_get, _ = self._req("GET", "/api/today")
        self.assertEqual(st_ro_get, 200)
        st_ro_post, _ = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-LOCK-2", "status": "pendente", "shift": "Leitura"},
        )
        self.assertEqual(st_ro_post, 403)

    def test_trust_proxy_header_and_spoofing_protection(self) -> None:
        # 1. Without trusted_proxies configured, X-Forwarded-For MUST be completely ignored
        req_spoof = urllib.request.Request(
            f"{self.base_url}/api/shift/context",
            headers={"X-Forwarded-For": "192.168.1.101"},
        )
        with urllib.request.urlopen(req_spoof, timeout=5) as resp:
            ctx_ignored = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(ctx_ignored["client_ip"], "127.0.0.1")
        self.assertFalse(ctx_ignored["authorized"])

        # 2. Enable trusted_proxies={'127.0.0.1'} -> resolves real client IP from X-Forwarded-For
        self.server.trusted_proxies = {"127.0.0.1"}
        req_proxy = urllib.request.Request(
            f"{self.base_url}/api/shift/context",
            headers={"X-Forwarded-For": "192.168.1.101"},
        )
        with urllib.request.urlopen(req_proxy, timeout=5) as resp:
            ctx_ok = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(ctx_ok["client_ip"], "192.168.1.101")
        self.assertTrue(ctx_ok["authorized"])
        self.assertEqual(ctx_ok["active_shift"], "Faturamento")
        self.assertEqual(ctx_ok["station_label"], "Ana — Fat 01")

        # 3. Spoofed chain ("attacker_fake, real_client") -> right-to-left picks real_client (unregistered)
        req_chain = urllib.request.Request(
            f"{self.base_url}/api/shift/context",
            headers={"X-Forwarded-For": "192.168.1.101, 192.168.1.99"},
        )
        with urllib.request.urlopen(req_chain, timeout=5) as resp:
            ctx_chain = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(ctx_chain["client_ip"], "192.168.1.99")
        self.assertFalse(ctx_chain["authorized"])

    def test_expired_sessions_and_failures_pruning(self) -> None:
        # Inject an expired session and an expired lockout record
        self.auth._sessions["stale.deadbeef"] = {
            "ip": "192.168.1.101",
            "role": "shift_override",
            "active_shift": "Recepção",
            "expires_at": time.time() - 60,
        }
        self.auth._failures["192.168.1.55"] = {
            "count": 0,
            "locked_until": time.time() - 10,
            "last_attempt": time.time() - 100,
        }

        # Unlocking a valid session triggers pruning of expired sessions and expired lockouts
        res = self.auth.unlock("192.168.1.201", pin="1111")
        active_token = res["token"]
        self.assertNotIn("stale.deadbeef", self.auth._sessions)
        self.assertNotIn("192.168.1.55", self.auth._failures)
        self.assertIn(active_token, self.auth._sessions)

    def test_pin_hashing_fail_closed_progressive_lockout_and_shift_allowlist(self) -> None:
        # 1. Plaintext PINs written in setUp MUST have been auto-migrated to salted scrypt hashes on disk
        raw_disk = (self.data_dir / "shift_config.json").read_text(encoding="utf-8")
        self.assertNotIn('"1111"', raw_disk)
        self.assertNotIn('"9999"', raw_disk)
        parsed_disk = json.loads(raw_disk)
        self.assertTrue(is_hashed_pin(parsed_disk["pins"]["admin"]))
        self.assertTrue(verify_pin("9999", parsed_disk["pins"]["admin"]))
        self.assertFalse(verify_pin("0000", parsed_disk["pins"]["admin"]))
        self.assertTrue(is_hashed_pin(hash_pin("secret-pin-123")))

        # 2. HttpOnly + SameSite=Strict cookie set on HTTP unlock
        req_unlock = urllib.request.Request(
            f"{self.base_url}/api/shift/unlock",
            data=json.dumps({"pin": "9999"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Requested-With": "CieloApp"},
            method="POST",
        )
        with urllib.request.urlopen(req_unlock, timeout=5) as resp:
            set_cookie = resp.headers.get("Set-Cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Strict", set_cookie)
            body = json.loads(resp.read().decode("utf-8"))
            self.assertNotIn("token", body)

        # 3. Progressive lockout backoff: 1st lockout = 30s, 2nd lockout = 120s
        ip_bf = "192.168.1.77"
        for _ in range(5):
            with self.assertRaises(PermissionError):
                self.auth.unlock(ip_bf, pin="wrong")
        with self.assertRaises(RuntimeError) as lock1:
            self.auth.unlock(ip_bf, pin="wrong")
        self.assertIn("Aguarde", str(lock1.exception))
        self.assertEqual(self.auth._failures[ip_bf]["strikes"], 1)

        # Expire 1st lockout and trigger 2nd lockout -> duration must escalate to 120s
        self.auth._failures[ip_bf]["locked_until"] = time.time() - 1
        for _ in range(5):
            with self.assertRaises(PermissionError):
                self.auth.unlock(ip_bf, pin="wrong")
        self.assertEqual(self.auth._failures[ip_bf]["strikes"], 2)
        self.assertGreater(self.auth._failures[ip_bf]["locked_until"] - time.time(), 100)

        # 4. Strict shift allowlist in upsert_station
        adm_tok = self.auth.unlock("192.168.1.101", pin="9999")["token"]
        with self.assertRaises(ValueError):
            self.auth.upsert_station("192.168.1.101", adm_tok, ip="192.168.1.50", shift="PerfilInvalido")

        # 5. Fail-Closed when shift_config.json is corrupt
        with tempfile.TemporaryDirectory() as bad_dir:
            bad_path = Path(bad_dir) / "shift_config.json"
            bad_path.write_text("{ invalid json !!!", encoding="utf-8")
            bad_auth = ShiftAuthManager(bad_dir)
            self.assertTrue(bad_auth.enabled)
            ctx = bad_auth.get_context("127.0.0.1")
            self.assertFalse(ctx["authorized"])
            with self.assertRaises(PermissionError):
                bad_auth.require_authorized_read("127.0.0.1")


if __name__ == "__main__":
    unittest.main()
