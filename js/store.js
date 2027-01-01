(function (global) {
  "use strict";

  const CieloApp = (global.CieloApp = global.CieloApp || {});
  const LOCAL_STORAGE_KEY = "cielo_frontdesk_today_v2";
  const LOCAL_HISTORY_KEY = "cielo_frontdesk_history_v1";
  const DEFAULT_RESET_HOUR = 6;

  function normHeader(name) {
    return String(name || "")
      .replace(/\s+/g, " ")
      .trim()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toUpperCase();
  }

  function parseCieloDateISO(val) {
    if (val === null || val === undefined || val === "") return null;
    if (typeof val === "number" && Number.isFinite(val) && val > 25000 && val < 90000) {
      const d = new Date(Math.round((Math.floor(val) - 25569) * 86400 * 1000));
      if (!Number.isNaN(d.getTime())) {
        const y = d.getUTCFullYear();
        const m = String(d.getUTCMonth() + 1).padStart(2, "0");
        const day = String(d.getUTCDate()).padStart(2, "0");
        return `${y}-${m}-${day}`;
      }
    }
    const s = String(val).trim();
    let m = s.match(/^(\d{2})\/(\d{2})\/(\d{4})/);
    if (m) return `${m[3]}-${m[2]}-${m[1]}`;
    m = s.match(/^(\d{4})-(\d{2})-(\d{2})/);
    if (m) return `${m[1]}-${m[2]}-${m[3]}`;
    return null;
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
      const opts = Object.assign({ credentials: "same-origin" }, options || {});
      const headers = Object.assign({ "X-Requested-With": "CieloApp" }, opts.headers || {});
      opts.headers = headers;

      const res = await fetch(url, opts);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        const err = new Error(data.error || `Erro HTTP ${res.status}`);
        err.status = res.status;
        throw err;
      }
      return data;
    }

    return {
      mode: "api",
      async getShiftContext() {
        return requestJson("/api/shift/context");
      },
      async unlockShift(pin, action) {
        const body = action ? { pin, action } : { pin };
        return requestJson("/api/shift/unlock", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
      },
      async lockShift() {
        return requestJson("/api/shift/lock", { method: "POST" });
      },
      async listStations() {
        return requestJson("/api/stations");
      },
      async saveStation(payload) {
        return requestJson("/api/stations", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      },
      async deleteStation(ip) {
        return requestJson(`/api/stations/${encodeURIComponent(ip)}`, {
          method: "DELETE",
        });
      },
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
      async listHistoryDays() {
        const data = await requestJson("/api/history");
        return data.days || [];
      },
      async getHistoryDay(saleDate, sinceVersion) {
        const qs =
          sinceVersion !== undefined && sinceVersion !== null
            ? `?since_version=${encodeURIComponent(sinceVersion)}`
            : "";
        return requestJson(`/api/history/${encodeURIComponent(saleDate)}${qs}`);
      },
      async toggleHistoryItem(saleDate, tid, status, shift) {
        return requestJson(`/api/history/${encodeURIComponent(saleDate)}/toggle`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ tid, status, shift }),
        });
      },
      async importHistoryRows(saleDate, payload) {
        return requestJson(`/api/history/${encodeURIComponent(saleDate)}/import`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
      },
      async searchHistory(params) {
        const qs = new URLSearchParams();
        if (params.q) qs.set("q", params.q);
        if (params.status && params.status !== "all") qs.set("status", params.status);
        if (params.shift && params.shift !== "all") qs.set("shift", params.shift);
        return requestJson(`/api/history/search?${qs.toString()}`);
      },
    };
  }

  // ---- Adaptador LocalStorage (fallback quando aberto via file://) ----
  function createLocalStorageStore() {
    function readHistoryMap() {
      try {
        const raw = localStorage.getItem(LOCAL_HISTORY_KEY);
        return raw ? JSON.parse(raw) : {};
      } catch (_) {
        return {};
      }
    }

    function writeHistoryMap(map) {
      localStorage.setItem(LOCAL_HISTORY_KEY, JSON.stringify(map));
    }

    function mergeIntoHistoryMap(histMap, saleDate, headers, rows, ignoredCount, now) {
      let entry = histMap[saleDate];
      if (!entry) {
        entry = {
          date: saleDate,
          version: 0,
          headers: [...headers],
          rows: [],
          ignored_count: ignoredCount || 0,
          archived_at: now,
          updated_at: now,
        };
      }
      const existingByTid = new Map();
      entry.rows.forEach((r) => existingByTid.set(String(r.tid).trim(), r));

      let added = 0;
      let preservedDone = 0;
      let preservedPending = 0;
      let duplicatesInFile = 0;
      const seen = new Set();

      rows.forEach((r) => {
        const tid = String(r.tid || "").trim();
        if (!tid) return;
        if (seen.has(tid)) {
          duplicatesInFile++;
          return;
        }
        seen.add(tid);

        if (existingByTid.has(tid)) {
          const cur = existingByTid.get(tid);
          if (cur.status === "lancado") {
            preservedDone++;
          } else if (r.status === "lancado") {
            cur.status = "lancado";
            cur.turno = r.turno || null;
            cur.lancado_em = r.lancado_em || now;
            preservedDone++;
          } else {
            preservedPending++;
          }
          return;
        }

        const item = {
          tid,
          cells: r.cells || [],
          valor_bruto: r.valor_bruto || 0,
          status: r.status === "lancado" ? "lancado" : "pendente",
          turno: r.status === "lancado" ? r.turno || null : null,
          lancado_em: r.status === "lancado" ? r.lancado_em || null : null,
          added_at: r.added_at || now,
        };
        entry.rows.push(item);
        existingByTid.set(tid, item);
        added++;
      });

      entry.version = (entry.version || 0) + 1;
      entry.updated_at = now;
      histMap[saleDate] = entry;
      return {
        added,
        preserved_total: preservedDone + preservedPending,
        preserved_done: preservedDone,
        preserved_pending: preservedPending,
        duplicates_in_file: duplicatesInFile,
      };
    }

    function archiveDayLocally(oldDay) {
      if (!oldDay || !Array.isArray(oldDay.rows) || oldDay.rows.length === 0) return;
      const utils = CieloApp.utils;
      const now = utils.nowISOLocal();
      const headers = oldDay.headers || [];
      const dateColIdx = headers.findIndex((h) => {
        const nh = normHeader(h);
        return nh === "DATA DA VENDA" || nh === "DATA DE VENDA" || nh === "DATA VENDA" || nh === "DATA";
      });

      const grouped = {};
      oldDay.rows.forEach((r) => {
        const cellDate = dateColIdx >= 0 && r.cells ? parseCieloDateISO(r.cells[dateColIdx]) : null;
        const targetDate = cellDate || oldDay.date;
        if (!grouped[targetDate]) grouped[targetDate] = [];
        grouped[targetDate].push(r);
      });

      const histMap = readHistoryMap();
      const dates = Object.keys(grouped);
      dates.forEach((d) => {
        mergeIntoHistoryMap(
          histMap,
          d,
          headers,
          grouped[d],
          dates.length === 1 ? oldDay.ignored_count || 0 : 0,
          now
        );
      });
      writeHistoryMap(histMap);
    }

    function readDay() {
      const today = currentBusinessDay(DEFAULT_RESET_HOUR);
      try {
        const raw = localStorage.getItem(LOCAL_STORAGE_KEY);
        if (!raw) return createEmptyDay(today, DEFAULT_RESET_HOUR);
        const parsed = JSON.parse(raw);
        if (!parsed || parsed.date !== today) {
          archiveDayLocally(parsed);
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
      getShiftToken: () => "",
      setShiftToken: () => {},
      async getShiftContext() {
        return {
          enabled: false,
          authorized: true,
          registered: true,
          client_ip: "local",
          station: null,
          station_label: "",
          default_shift: "Faturamento",
          active_shift: "Faturamento",
          role: "open",
          can_write: true,
          can_switch_freely: true,
          can_override_locks: true,
          can_manage_stations: false,
          available_shifts: ["Faturamento", "Recepção", "Leitura"],
          expires_at: null,
        };
      },
      async unlockShift() {
        return { token: null, context: await this.getShiftContext() };
      },
      async lockShift() {
        return { context: await this.getShiftContext() };
      },
      async listStations() {
        return { client_ip: "local", default_shift: "Recepção", available_shifts: ["Faturamento", "Recepção"], stations: [] };
      },
      async saveStation() {
        throw new Error("Gerenciamento de estações disponível apenas com servidor ativo.");
      },
      async deleteStation() {
        throw new Error("Gerenciamento de estações disponível apenas com servidor ativo.");
      },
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

        const histMap = readHistoryMap();
        const histLaunched = new Map();
        Object.values(histMap).forEach((hd) => {
          (hd.rows || []).forEach((r) => {
            if (r.status === "lancado") histLaunched.set(String(r.tid).trim(), r);
          });
        });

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

          const prevLaunched = histLaunched.get(tid);
          const newItem = {
            tid,
            cells: alignedCells,
            valor_bruto: incoming.valor_bruto || 0,
            status: prevLaunched ? "lancado" : "pendente",
            turno: prevLaunched ? prevLaunched.turno : null,
            lancado_em: prevLaunched ? prevLaunched.lancado_em : null,
            added_at: now,
            import_id: importId,
          };
          day.rows.push(newItem);
          existingByTid.set(tid, newItem);
          if (prevLaunched) preservedDone++;
          else added++;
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
        target.turno = status === "lancado" ? shift : null;
        target.lancado_em = status === "lancado" ? now : null;
        day.version = (day.version || 0) + 1;
        day.updated_at = now;
        writeDay(day);
        return { item: target, version: day.version, updated_at: now };
      },
      async listHistoryDays() {
        readDay(); // garante arquivamento se virou 06:00
        const utils = CieloApp.utils;
        const histMap = readHistoryMap();
        return Object.keys(histMap)
          .sort((a, b) => (a < b ? 1 : -1))
          .map((date) => {
            const d = histMap[date];
            let totalBruto = 0;
            let totalLancado = 0;
            let totalPendente = 0;
            let doneCount = 0;
            let pendingCount = 0;
            let fatCount = 0;
            let recCount = 0;
            (d.rows || []).forEach((r) => {
              const v = utils.parseValorBR(r.valor_bruto) || 0;
              totalBruto += v;
              if (r.status === "lancado") {
                doneCount++;
                totalLancado += v;
                if (r.turno === "Faturamento") fatCount++;
                else if (r.turno === "Recepção") recCount++;
              } else {
                pendingCount++;
                totalPendente += v;
              }
            });
            return {
              date,
              version: d.version || 1,
              total_count: (d.rows || []).length,
              done_count: doneCount,
              pending_count: pendingCount,
              total_bruto: Math.round(totalBruto * 100) / 100,
              total_lancado: Math.round(totalLancado * 100) / 100,
              total_pendente: Math.round(totalPendente * 100) / 100,
              faturamento_count: fatCount,
              recepcao_count: recCount,
              ignored_count: d.ignored_count || 0,
              archived_at: d.archived_at || null,
              updated_at: d.updated_at || null,
            };
          });
      },
      async getHistoryDay(saleDate, sinceVersion) {
        readDay();
        const histMap = readHistoryMap();
        const entry = histMap[saleDate];
        if (!entry) throw new Error("Data não encontrada no histórico.");
        const curVersion = entry.version || 1;
        if (sinceVersion !== undefined && sinceVersion !== null && sinceVersion === curVersion) {
          return { changed: false, date: saleDate, version: curVersion };
        }
        return { changed: true, date: saleDate, version: curVersion, day: entry };
      },
      async toggleHistoryItem(saleDate, tid, status, shift) {
        const utils = CieloApp.utils;
        const histMap = readHistoryMap();
        const entry = histMap[saleDate];
        if (!entry) throw new Error("Data não encontrada no histórico.");
        const target = entry.rows.find((r) => String(r.tid).trim() === String(tid).trim());
        if (!target) throw new Error("TID não encontrado nesta data.");
        const now = utils.nowISOLocal();
        target.status = status;
        target.turno = status === "lancado" ? shift : null;
        target.lancado_em = status === "lancado" ? now : null;
        entry.version = (entry.version || 1) + 1;
        entry.updated_at = now;
        histMap[saleDate] = entry;
        writeHistoryMap(histMap);
        return { item: target, version: entry.version, updated_at: now };
      },
      async importHistoryRows(saleDate, payload) {
        const utils = CieloApp.utils;
        const histMap = readHistoryMap();
        const now = utils.nowISOLocal();
        const stats = mergeIntoHistoryMap(
          histMap,
          saleDate,
          payload.headers || [],
          payload.rows || [],
          payload.ignored_count || 0,
          now
        );
        writeHistoryMap(histMap);
        const day = histMap[saleDate];
        return {
          day,
          summary: {
            ...stats,
            ignored_count: payload.ignored_count || 0,
            total_after: day.rows.length,
            filename: payload.filename || "planilha.xlsx",
            shift: payload.shift || "Faturamento",
            at: now,
          },
        };
      },
      async searchHistory(params) {
        readDay();
        const q = String((params && params.q) || "").trim().toLowerCase();
        const status = (params && params.status) || "all";
        const shift = (params && params.shift) || "all";
        const histMap = readHistoryMap();
        const results = [];
        let totalMatched = 0;
        let totalValor = 0;
        let doneCount = 0;
        let pendingCount = 0;

        Object.keys(histMap)
          .sort((a, b) => (a < b ? 1 : -1))
          .forEach((saleDate) => {
            const d = histMap[saleDate];
            (d.rows || []).forEach((r) => {
              if (status === "lancado" && r.status !== "lancado") return;
              if (status === "pendente" && r.status !== "pendente") return;
              if ((shift === "Faturamento" || shift === "Recepção") && r.turno !== shift) return;
              if (q) {
                const hay = [saleDate, r.tid, r.status, r.turno || "", ...(r.cells || [])]
                  .join(" ")
                  .toLowerCase();
                if (!hay.includes(q)) return;
              }
              totalMatched++;
              const v = Number(r.valor_bruto) || 0;
              totalValor += v;
              if (r.status === "lancado") doneCount++;
              else pendingCount++;
              if (results.length < 200) {
                results.push({
                  sale_date: saleDate,
                  headers: d.headers || [],
                  tid: r.tid,
                  cells: r.cells || [],
                  valor_bruto: v,
                  status: r.status,
                  turno: r.turno,
                  lancado_em: r.lancado_em,
                });
              }
            });
          });

        return {
          results,
          total_matched: totalMatched,
          truncated: totalMatched > results.length,
          total_valor: Math.round(totalValor * 100) / 100,
          done_count: doneCount,
          pending_count: pendingCount,
        };
      },
    };
  }

  async function initStore() {
    // Em modo servidor (HTTP/HTTPS), nunca faz fallback silencioso para localStorage
    // para evitar gravar dados financeiros de vendas no disco local do computador cliente.
    if (global.location.protocol === "http:" || global.location.protocol === "https:") {
      return createApiStore();
    }
    return createLocalStorageStore();
  }

  CieloApp.store = {
    initStore,
    createEmptyDay,
    LOCAL_STORAGE_KEY,
    LOCAL_HISTORY_KEY,
  };
})(window);
