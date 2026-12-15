"""Automated tests for Cielo Front Desk (SQLite WAL, TID merge, silent 06:00 AM reset, API)."""

from __future__ import annotations

import datetime
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from backend.storage import SqliteDayStore, business_day_for, parse_valor_br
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
        self.assertAlmostEqual(parse_valor_br("1,234.56"), 1234.56)
        self.assertAlmostEqual(parse_valor_br("1.234"), 1234.0)
        self.assertAlmostEqual(parse_valor_br(1850.5), 1850.5)
        self.assertAlmostEqual(parse_valor_br(""), 0.0)

    def test_business_day_rollover_at_6am(self) -> None:
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 14, 14, 0), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 0, 30), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 5, 59), 6), "2026-12-14")
        self.assertEqual(business_day_for(datetime.datetime(2026, 12, 15, 6, 0), 6), "2026-12-15")


class TestSingleDayWalAndApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.clock = FakeClock(datetime.datetime(2026, 12, 14, 14, 0, 0))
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

    def _req(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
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

    def test_faturamento_to_recepcao_merge_and_silent_6am_reset(self) -> None:
        headers = ["Data da venda", "Bandeira", "Valor Bruto", "TID"]

        # 14:00 - Faturamento imports initial spreadsheet
        st1, imp1 = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo_14h.xlsx",
                "shift": "Faturamento",
                "headers": headers,
                "ignored_count": 3,
                "rows": [
                    {"tid": "TID-001", "cells": ["14/12/2026", "VISA", "1.850,00", "TID-001"], "valor_bruto": 1850.0},
                    {"tid": "TID-002", "cells": ["14/12/2026", "MASTER", "2.490,50", "TID-002"], "valor_bruto": 2490.5},
                    {"tid": "TID-003", "cells": ["14/12/2026", "ELO", "420,00", "TID-003"], "valor_bruto": 420.0},
                ],
            },
        )
        self.assertEqual(st1, 200)
        self.assertEqual(imp1["summary"]["added"], 3)
        self.assertEqual(imp1["day"]["date"], "2026-12-14")

        # Faturamento launches TID-001 and TID-002
        st_t1, t1 = self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-001", "status": "lancado", "shift": "Faturamento"},
        )
        self.assertEqual(st_t1, 200)
        orig_ts = t1["item"]["lancado_em"]

        self._req(
            "POST",
            "/api/today/toggle",
            {"tid": "TID-002", "status": "lancado", "shift": "Faturamento"},
        )

        # 18:15 - Recepção merges updated spreadsheet (existing TIDs preserved 100% intact)
        self.clock.current = datetime.datetime(2026, 12, 14, 18, 15, 0)
        st2, imp2 = self._req(
            "POST",
            "/api/today/import",
            {
                "filename": "cielo_18h.xlsx",
                "shift": "Recepção",
                "headers": headers,
                "ignored_count": 5,
                "rows": [
                    {"tid": "TID-001", "cells": ["14/12/2026", "VISA", "9.999,99", "TID-001"], "valor_bruto": 9999.99},
                    {"tid": "TID-002", "cells": ["14/12/2026", "MASTER", "2.490,50", "TID-002"], "valor_bruto": 2490.5},
                    {"tid": "TID-003", "cells": ["14/12/2026", "ELO", "420,00", "TID-003"], "valor_bruto": 420.0},
                    {"tid": "TID-004", "cells": ["14/12/2026", "VISA", "1.100,00", "TID-004"], "valor_bruto": 1100.0},
                    {"tid": "TID-004", "cells": ["14/12/2026", "VISA", "1.100,00", "TID-004"], "valor_bruto": 1100.0},
                ],
            },
        )
        self.assertEqual(st2, 200)
        self.assertEqual(imp2["summary"]["added"], 1)
        self.assertEqual(imp2["summary"]["preserved_done"], 2)
        self.assertEqual(imp2["summary"]["preserved_pending"], 1)
        self.assertEqual(imp2["summary"]["duplicates_in_file"], 1)

        by_tid = {r["tid"]: r for r in imp2["day"]["rows"]}
        self.assertEqual(by_tid["TID-001"]["turno"], "Faturamento")
        self.assertEqual(by_tid["TID-001"]["lancado_em"], orig_ts)
        self.assertAlmostEqual(by_tid["TID-001"]["valor_bruto"], 1850.0)
        cur_version = imp2["day"]["version"]

        # 00:45 next morning (still before 06:00) -> data MUST remain intact!
        self.clock.current = datetime.datetime(2026, 12, 15, 0, 45, 0)
        st_poll, poll = self._req(
            "GET", f"/api/today?since_version={cur_version}&since_day=2026-12-14"
        )
        self.assertEqual(st_poll, 200)
        self.assertFalse(poll["changed"])

        # 06:00 next morning -> silent automatic cleanup clears everything for the new day!
        self.clock.current = datetime.datetime(2026, 12, 15, 6, 0, 0)
        st_new, new_day = self._req(
            "GET", f"/api/today?since_version={cur_version}&since_day=2026-12-14"
        )
        self.assertEqual(st_new, 200)
        self.assertTrue(new_day["changed"])
        self.assertEqual(new_day["date"], "2026-12-15")
        self.assertEqual(new_day["version"], 0)
        self.assertEqual(new_day["day"]["rows"], [])
        self.assertEqual(new_day["day"]["imports"], [])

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


if __name__ == "__main__":
    unittest.main()
