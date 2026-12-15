(function (global) {
  "use strict";

  const CieloApp = (global.CieloApp = global.CieloApp || {});
  const LOCAL_STORAGE_KEY = "cielo_frontdesk_today_v2";
  const DEFAULT_RESET_HOUR = 6;

  function normHeader(name) {
    return String(name || "").trim().toUpperCase();
  }

  function currentBusinessDay(resetHour) {
    const h = typeof resetHour === "number" ? resetHour : DEFAULT_RESET_HOUR;
    const shifted = new Date(Date.now() - h * 3600 * 1000);
    const y = shifted.getFullYear();
    const m = String(shifted.getMonth() + 1).padStart(2, "0");
    const d = String(shifted.getDate()).padStart(2, "0");
    return `${y}-${m}-${d}`;
  }

  function createEmptyDay(date, resetHour) {
    return {
      date: date || currentBusinessDay(resetHour),
      reset_hour: typeof resetHour === "number" ? resetHour : DEFAULT_RESET_HOUR,
      version: 0,
      headers: [],
      rows: [],
      imports: [],
      ignored_count: 0,
      updated_at: null,
    };
  }

  // ---- Adaptador HTTP (Backend Python SQLite WAL) ----
  function createApiStore() {
    async function requestJson(url, options) {
      const res = await fetch(url, options);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.error || `Erro HTTP ${res.status}`);
      }
      return data;
    }

    return {
      mode: "api",
      async getToday(sinceVersion, sinceDay) {
        const params = new URLSearchParams();
        if (sinceVersion !== undefined && sinceVersion !== null) {
          params.set("since_version", String(sinceVersion));
        }
        if (sinceDay) {
          params.set("since_day", sinceDay);
        }
        const qs = params.toString();
        return requestJson(`/api/today${qs ? "?" + qs : ""}`);
      },
      async importRows(payload) {
        return requestJson("/api/today/import", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      },
      async toggleItem(tid, status, shift) {
        return requestJson("/api/today/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ tid, status, shift }),
        });
      },
    };
  }

  // ---- Adaptador LocalStorage (fallback quando aberto via file://) ----
  function createLocalStorageStore() {
    function readDay() {
      const today = currentBusinessDay(DEFAULT_RESET_HOUR);
      try {
        const raw = localStorage.getItem(LOCAL_STORAGE_KEY);
        if (!raw) return createEmptyDay(today, DEFAULT_RESET_HOUR);
        const parsed = JSON.parse(raw);
        if (!parsed || parsed.date !== today) {
          // Limpeza silenciosa às 06:00 também no modo local
          const fresh = createEmptyDay(today, DEFAULT_RESET_HOUR);
          localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(fresh));
          return fresh;
        }
        return parsed;
      } catch (_) {
        return createEmptyDay(today, DEFAULT_RESET_HOUR);
      }
    }

    function writeDay(dayObj) {
      localStorage.setItem(LOCAL_STORAGE_KEY, JSON.stringify(dayObj));
    }

    return {
      mode: "local",
      async getToday(sinceVersion, sinceDay) {
        const day = readDay();
        const curVersion = day.version || 0;
        if (
          sinceVersion !== undefined &&
          sinceVersion !== null &&
          sinceVersion === curVersion &&
          (!sinceDay || sinceDay === day.date)
        ) {
          return { changed: false, date: day.date, version: curVersion };
        }
        return { changed: true, date: day.date, version: curVersion, day };
      },
      async importRows(payload) {
        const utils = CieloApp.utils;
        const day = readDay();
        const now = utils.nowISOLocal();
        const cleanHeaders = (payload.headers || []).map((h) => String(h || "").trim());
        if (day.headers.length === 0) {
          day.headers = [...cleanHeaders];
        }

        const existingIndex = {};
        day.headers.forEach((h, i) => {
          existingIndex[normHeader(h)] = i;
        });

        const incomingToTarget = [];
        cleanHeaders.forEach((h) => {
          const k = normHeader(h);
          if (k in existingIndex) {
            incomingToTarget.push(existingIndex[k]);
          } else {
            const newIdx = day.headers.length;
            day.headers.push(h);
            existingIndex[k] = newIdx;
            day.rows.forEach((r) => r.cells.push(""));
            incomingToTarget.push(newIdx);
          }
        });

        const existingByTid = new Map();
        day.rows.forEach((r) => existingByTid.set(String(r.tid).trim(), r));

        const importId = (day.imports || []).length + 1;
        const seen = new Set();
        let added = 0;
        let preservedDone = 0;
        let preservedPending = 0;
        let duplicatesInFile = 0;

        (payload.rows || []).forEach((incoming) => {
          const tid = String(incoming.tid || "").trim();
          if (!tid) return;
          if (seen.has(tid)) {
            duplicatesInFile++;
            return;
          }
          seen.add(tid);

          if (existingByTid.has(tid)) {
            if (existingByTid.get(tid).status === "lancado") preservedDone++;
            else preservedPending++;
            return;
          }

          const alignedCells = new Array(day.headers.length).fill("");
          const inCells = incoming.cells || [];
          incomingToTarget.forEach((targetIdx, inIdx) => {
            if (inIdx < inCells.length && inCells[inIdx] !== null && inCells[inIdx] !== undefined) {
              alignedCells[targetIdx] = inCells[inIdx];
            }
          });

          const newItem = {
            tid,
            cells: alignedCells,
            valor_bruto: incoming.valor_bruto || 0,
            status: "pendente",
            turno: null,
            lancado_em: null,
            added_at: now,
            import_id: importId,
          };
          day.rows.push(newItem);
          existingByTid.set(tid, newItem);
          added++;
        });

        const ignoredCount = Math.max(0, parseInt(payload.ignored_count || 0, 10) || 0);
        const summary = {
          added,
          preserved_total: preservedDone + preservedPending,
          preserved_done: preservedDone,
          preserved_pending: preservedPending,
          duplicates_in_file: duplicatesInFile,
          ignored_count: ignoredCount,
          total_after: day.rows.length,
          filename: payload.filename || "planilha.xlsx",
          shift: payload.shift || "Faturamento",
          at: now,
        };

        day.ignored_count = ignoredCount;
        day.imports.push({
          id: importId,
          filename: summary.filename,
          shift: summary.shift,
          at: now,
          added,
          preserved: summary.preserved_total,
          preserved_done: preservedDone,
          preserved_pending: preservedPending,
          ignored_count: ignoredCount,
        });
        day.version = (day.version || 0) + 1;
        day.updated_at = now;

        writeDay(day);
        return { day, summary };
      },
      async toggleItem(tid, status, shift) {
        const utils = CieloApp.utils;
        const day = readDay();
        const target = day.rows.find((r) => String(r.tid).trim() === String(tid).trim());
        if (!target) throw new Error("TID não encontrado nas vendas de hoje.");
        const now = utils.nowISOLocal();
        target.status = status;
        if (status === "lancado") {
          target.turno = shift;
          target.lancado_em = now;
        } else {
          target.turno = null;
          target.lancado_em = null;
        }
        day.version = (day.version || 0) + 1;
        day.updated_at = now;
        writeDay(day);
        return { item: target, version: day.version, updated_at: now };
      },
    };
  }

  async function initStore() {
    if (global.location.protocol === "http:" || global.location.protocol === "https:") {
      try {
        const res = await fetch("/api/health", { cache: "no-store" });
        if (res.ok) {
          return createApiStore();
        }
      } catch (_) {
        // Fallback local
      }
    }
    return createLocalStorageStore();
  }

  CieloApp.store = {
    initStore,
    createEmptyDay,
    LOCAL_STORAGE_KEY,
  };
})(window);
