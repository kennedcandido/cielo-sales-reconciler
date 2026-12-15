# Cielo Sales Reconciler

> **Zero-dependency, offline-first LAN web application** for daily reconciliation of Cielo card sales spreadsheets (`.xlsx` / `.xls`) across multiple shifts and workstations.
>
> *Built for Brazilian hotel Front Desk operations (`pt-BR` UI and Brazilian currency/spreadsheet formats).*

![Python](https://img.shields.io/badge/Python-3.10%2B%20Stdlib-3776AB?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?logo=sqlite&logoColor=white)
![Dependencies](https://img.shields.io/badge/Dependencies-Zero-059669)
![Offline First](https://img.shields.io/badge/Network-LAN%20%2F%20Offline--First-2563EB)

---

## Background & Problem

This project was built to solve a real operational bottleneck in hotel **Front Desk / Pre-Check-in** reconciliation (inspired by daily workflows at Costão do Santinho Resort):

- Card sales reports exported from **Cielo** include dozens of administrative columns and automated order rows (`res*` / `PAY*`) that must be excluded from manual PMS posting.
- Reconciliation is split across two shifts on different workstations: **Billing (`Faturamento`)** until 18:00 and **Reception (`Recepção`)** until 00:00.
- Previously, uploading an updated spreadsheet later in the day wiped out progress already checked off by the earlier shift.
- Because the reports contain sensitive financial data, the app could **not** be hosted publicly on the internet—it needed to run locally inside a private LAN on modest hardware and recover automatically after power outages.

---

## Key Features

- **Idempotent TID smart merge**: subsequent uploads on the same day preserve **100% of existing `TID`s intact** (keeping reconciled status, shift, and timestamp), append only new `TID`s as `Pending`, and display a merge summary banner.
- **Multi-workstation sync without login**: lightweight shift selector (`Faturamento` / `Recepção`) stored in the browser, with automatic versioned polling (`since_version` + `since_day`) across all open PCs.
- **Automatic Cielo spreadsheet filtering**: dynamically locates the header row (`Número do pedido`), truncates all columns after `TID`, strips redundant administrative columns, and filters out `res*` / `PAY*` orders.
- **Real-time totals & instant filtering**: live KPI cards for **Gross Total**, **Reconciled Total** (with progress bar and per-shift breakdown), and **Pending Total**, plus quick status pills (`All` / `Pending` / `Reconciled`) and live search.
- **Desk-ready UX & safety fixes**: accurate Brazilian currency parsing with thousand separators (`1.234,56`, `R$ 12.345,67`), HTML escaping across all table rendering, and **1-click cell copy** with an automatic `execCommand` fallback for non-HTTPS LAN environments.
- **Light & Dark themes**: built-in theme toggle (ideal for night shifts) respecting `prefers-color-scheme` while keeping print output clean white paper with dark ink.
- **A4 landscape print & `.xlsx` export**: dedicated print layout outputting **only reconciled items** (even when UI filters are active) and formatted Excel export (`#,##0.00`) including `Status`, `Shift`, `Reconciled At`, and summary total rows.
- **Operational day window (`06:00 → 05:59`)**: protects after-midnight shift closing and silently wipes the previous day's records at **06:00 AM** followed by `VACUUM` + WAL checkpoint to keep disk usage minimal.

---

## Architecture & Engineering Decisions

| Decision | Rationale |
| --- | --- |
| **Pure Python 3 standard library** (`ThreadingHTTPServer` + `sqlite3`) | Zero `pip install`, zero runtime dependency drift, and minimal RAM/CPU footprint on any internal machine. |
| **SQLite WAL mode + `PRAGMA synchronous = FULL`** | Allows concurrent reads from multiple workstations without blocking and protects against database corruption during sudden power loss. |
| **Self-hosted SheetJS (`vendor/xlsx.full.min.js`)** | No external CDN calls—works 100% inside isolated corporate intranets without internet access. |
| **Conditional version polling (`?since_version=&since_day=`)** | Synchronizes open browsers every 4 seconds using ~30-byte responses when unchanged, avoiding WebSocket complexity. |
| **Automatic `localStorage` fallback** | Opening `index.html` directly via `file://` still works seamlessly offline in single-machine mode. |

---

## Quickstart Demo (1 Minute with Fictional Spreadsheets)

Two **100% fictional** sample spreadsheets are included under `examples/` so you can test filtering and shift-handoff merging immediately:

1. Clone the repository and start the server (requires only Python 3.10+):
   ```bash
   python3 server.py
   ```
2. Open `http://localhost:8080` in your browser.
3. Keep the shift set to **Faturamento** and import **`examples/demo_turno_14h.xlsx`**:
   - Administrative columns and columns after `TID` are stripped automatically, and 2 rows (`res-*` / `PAY-*`) are filtered out.
   - Check off 2–3 rows as reconciled and click any cell to test 1-click copy.
4. Switch the shift to **Recepção** and import **`examples/demo_turno_18h.xlsx`**:
   - Previously reconciled `TID`s remain **100% untouched** (retaining shift and timestamp), while only the **3 new `TID`s** are added as pending with a detailed merge summary banner.

---

## Project Structure

```text
cielo-sales-reconciler/
├── server.py                      # Multithreaded HTTP server, REST API, and 06:00 AM rollover watcher
├── backend/
│   └── storage.py                 # SQLite WAL store (synchronous=FULL), TID smart merge, and VACUUM
├── index.html                     # Main UI + dedicated A4 landscape print markup
├── css/
│   └── styles.css                 # Responsive design system (Light/Dark themes) + @media print A4
├── js/
│   ├── utils.js                   # Brazilian currency parser (1.234,56), escapeHtml, LAN copy fallback
│   ├── excel.js                   # Cielo spreadsheet filter/parser and .xlsx exporter with totals
│   ├── store.js                   # HTTP sync adapter + automatic localStorage fallback
│   └── app.js                     # UI controller (filters, live KPIs, shift/theme toggles, print)
├── vendor/
│   └── xlsx.full.min.js           # Self-hosted SheetJS (zero CDN)
├── examples/
│   ├── demo_turno_14h.xlsx        # Fictional sample 1 (Billing shift)
│   └── demo_turno_18h.xlsx        # Fictional sample 2 (Reception handoff / TID merge)
├── deploy/
│   ├── windows/                   # Power-loss auto-recovery scripts (Windows Task Scheduler + Firewall)
│   └── linux/                     # systemd service unit with Restart=always
└── tests/
    └── test_app.py                # Automated test suite (SQLite WAL, TID merge, 06:00 AM reset, security)
```

---

## Automated Tests

```bash
python3 -m unittest discover -s tests -v
```

Test coverage includes:
- Brazilian and US currency parsing with thousand separators (`1.234,56`, `R$ 12.345,67`, `1,234.56`, numeric cells).
- SQLite WAL mode verification.
- End-to-end **Faturamento → Recepção** shift handoff with full `TID` preservation and in-file deduplication.
- Simulated clock rollover proving data stays intact after midnight (`00:45`) and silently resets at `06:00 AM`.
- HTTP static allowlist security blocking access to internal backend files and path traversal.

---

## LAN Deployment (Auto-Recovery After Power Outage)

Ready-to-use deployment scripts in `deploy/` configure the server to boot automatically before user login and restart on failure:

- **Windows (run PowerShell as Administrator)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\deploy\windows\instalar_servico_windows.ps1 -Port 8080
  ```
  Registers a native **Task Scheduler** task running as `SYSTEM` on startup (`AtStartup`), configures automatic failure restarts, enables bounded rotating logs (`data\server.log`), and opens the port in Windows Firewall strictly for `Private`/`Domain` networks.
- **Linux (`systemd`)**:
  ```bash
  sudo cp deploy/linux/cielo-frontdesk.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now cielo-frontdesk.service
  ```

---

## Screenshots

### Light Mode
![Light Mode](docs/screenshots/themelight.png)

### Dark Mode
![Dark Mode](docs/screenshots/themedark.png)
