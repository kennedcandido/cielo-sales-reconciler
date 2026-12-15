(function (global) {
  "use strict";

  const CieloApp = (global.CieloApp = global.CieloApp || {});
  const SHIFT_STORAGE_KEY = "cielo_frontdesk_shift_v1";
  const THEME_STORAGE_KEY = "cielo_frontdesk_theme_v1";
  const POLL_INTERVAL_MS = 4000;

  let store = null;
  let currentDay = null;
  let currentShift = "Faturamento";
  let currentTheme = "light";
  let currentFilter = "all";
  let searchQuery = "";
  let latestImportId = null;
  let pollTimer = null;
  let toastTimer = null;
  let isSyncing = false;

  const els = {};

  function cacheElements() {
    const ids = [
      "syncBadge",
      "syncText",
      "dayBadgeLabel",
      "btnTheme",
      "themeIcon",
      "themeLabel",
      "fileInput",
      "btnImport",
      "btnImportLabel",
      "btnRefresh",
      "btnPrint",
      "btnExcel",
      "mergeBanner",
      "mergeFileMeta",
      "mergeStats",
      "btnCloseMergeBanner",
      "kpiTotalCount",
      "kpiTotalValue",
      "kpiDayInfo",
      "kpiIgnoredInfo",
      "kpiDoneCount",
      "kpiDoneValue",
      "kpiProgressBar",
      "kpiShiftSplit",
      "kpiPendingCount",
      "kpiPendingValue",
      "activeShiftInline",
      "cntAll",
      "cntPending",
      "cntDone",
      "searchInput",
      "visibleRowsNote",
      "emptyState",
      "btnEmptyImport",
      "tableWrap",
      "tableHead",
      "tableBody",
      "importLogBar",
      "toast",
      "toastIcon",
      "toastText",
      "printMeta",
      "printTotal",
      "printTableHead",
      "printTableBody",
    ];
    ids.forEach((id) => {
      els[id] = document.getElementById(id);
    });
  }

  function showToast(message, type) {
    els.toast.classList.remove("hidden", "toast-success", "toast-error");
    if (type === "error") {
      els.toast.classList.add("toast-error");
      els.toastIcon.textContent = "!";
    } else if (type === "success") {
      els.toast.classList.add("toast-success");
      els.toastIcon.textContent = "✓";
    } else {
      els.toastIcon.textContent = "✓";
    }
    els.toastText.textContent = message;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      els.toast.classList.add("hidden");
    }, 2000);
  }

  function setSyncStatus(state, label) {
    els.syncBadge.classList.remove("sync-online", "sync-offline", "sync-error");
    els.syncBadge.classList.add("sync-" + state);
    els.syncText.textContent = label;
  }

  function loadInitialTheme() {
    try {
      const saved = localStorage.getItem(THEME_STORAGE_KEY);
      if (saved === "dark" || saved === "light") return saved;
    } catch (_) {
      // ignora erro de storage
    }
    if (global.matchMedia && global.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "light";
  }

  function applyTheme(theme, persist) {
    currentTheme = theme === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", currentTheme);
    if (persist) {
      try {
        localStorage.setItem(THEME_STORAGE_KEY, currentTheme);
      } catch (_) {
        // ignora erro de storage
      }
    }
    if (currentTheme === "dark") {
      els.themeIcon.textContent = "☀️";
      els.themeLabel.textContent = "Claro";
      els.btnTheme.title = "Mudar para tema claro";
    } else {
      els.themeIcon.textContent = "🌙";
      els.themeLabel.textContent = "Escuro";
      els.btnTheme.title = "Mudar para tema escuro";
    }
  }

  function loadInitialShift() {
    try {
      const saved = localStorage.getItem(SHIFT_STORAGE_KEY);
      if (saved === "Faturamento" || saved === "Recepção") {
        return saved;
      }
    } catch (_) {
      // ignora erro de storage
    }
    return new Date().getHours() >= 18 ? "Recepção" : "Faturamento";
  }

  function setShift(shift, announce) {
    currentShift = shift === "Recepção" ? "Recepção" : "Faturamento";
    try {
      localStorage.setItem(SHIFT_STORAGE_KEY, currentShift);
    } catch (_) {
      // ignora erro de storage
    }
    document.querySelectorAll(".shift-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.shift === currentShift);
    });
    els.activeShiftInline.textContent = currentShift;
    if (announce) {
      showToast(`Turno ativo: ${currentShift}`, "success");
    }
  }

  function getValorBrutoColIdx(headers) {
    return (headers || []).findIndex(
      (h) => String(h || "").trim().toUpperCase() === "VALOR BRUTO"
    );
  }

  function getTidColIdx(headers) {
    return (headers || []).findIndex(
      (h) => String(h || "").trim().toUpperCase() === "TID"
    );
  }

  function renderAll() {
    const utils = CieloApp.utils;
    const day = currentDay || CieloApp.store.createEmptyDay();
    const headers = day.headers || [];
    const rows = day.rows || [];
    const dateBR = utils.formatDateBR(day.date);

    els.dayBadgeLabel.textContent = `Vendas do dia ${dateBR}`;
    els.btnImportLabel.textContent =
      rows.length > 0
        ? "Atualizar / Mesclar Planilha (.xlsx)"
        : "Importar Planilha (.xlsx / .xls)";

    let totalBruto = 0;
    let totalLancado = 0;
    let totalPendente = 0;
    let doneCount = 0;
    let pendingCount = 0;
    let fatCount = 0;
    let recCount = 0;

    rows.forEach((row) => {
      const v = utils.parseValorBR(row.valor_bruto);
      const safeV = Number.isFinite(v) ? v : 0;
      totalBruto += safeV;
      if (row.status === "lancado") {
        doneCount++;
        totalLancado += safeV;
        if (row.turno === "Faturamento") fatCount++;
        else if (row.turno === "Recepção") recCount++;
      } else {
        pendingCount++;
        totalPendente += safeV;
      }
    });

    const totalCount = rows.length;
    const pct = totalCount > 0 ? Math.round((doneCount / totalCount) * 100) : 0;

    els.kpiTotalCount.textContent = `${totalCount} venda${totalCount === 1 ? "" : "s"}`;
    els.kpiTotalValue.textContent = utils.formatBRL(totalBruto);
    els.kpiDayInfo.textContent = `Dia ${dateBR}`;
    els.kpiIgnoredInfo.textContent =
      day.ignored_count > 0
        ? `${day.ignored_count} res/PAY filtrada${day.ignored_count === 1 ? "" : "s"}`
        : "";

    els.kpiDoneCount.textContent = `${doneCount} / ${totalCount} (${pct}%)`;
    els.kpiDoneValue.textContent = utils.formatBRL(totalLancado);
    els.kpiProgressBar.style.width = `${pct}%`;
    els.kpiShiftSplit.innerHTML =
      `<span>Faturamento: <strong>${fatCount}</strong></span>` +
      `<span>Recepção: <strong>${recCount}</strong></span>`;

    els.kpiPendingCount.textContent = `${pendingCount} pendente${pendingCount === 1 ? "" : "s"}`;
    els.kpiPendingValue.textContent = utils.formatBRL(totalPendente);

    els.cntAll.textContent = String(totalCount);
    els.cntPending.textContent = String(pendingCount);
    els.cntDone.textContent = String(doneCount);
    document.querySelectorAll(".filter-btn").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.filter === currentFilter);
    });

    if (totalCount === 0) {
      els.emptyState.classList.remove("hidden");
      els.tableWrap.classList.add("hidden");
      els.importLogBar.classList.add("hidden");
      els.visibleRowsNote.textContent = "0 registros";
      return;
    }

    els.emptyState.classList.add("hidden");
    els.tableWrap.classList.remove("hidden");

    const idxValor = getValorBrutoColIdx(headers);
    const idxTid = getTidColIdx(headers);

    let headHtml = '<tr><th class="chk-col" title="Marcar como lançado">✓</th>';
    headers.forEach((h, colIdx) => {
      const cls = colIdx === idxValor ? ' class="cell-num"' : "";
      headHtml += `<th${cls}>${utils.escapeHtml(h)}</th>`;
    });
    headHtml += "<th>Conferência</th></tr>";
    els.tableHead.innerHTML = headHtml;

    const q = searchQuery.trim().toLowerCase();
    const visibleRows = rows.filter((row) => {
      if (currentFilter === "pending" && row.status !== "pendente") return false;
      if (currentFilter === "done" && row.status !== "lancado") return false;
      if (!q) return true;

      const cellText = (row.cells || []).map((c) => String(c ?? "")).join(" ");
      const hay = `${cellText} ${row.tid || ""} ${row.turno || ""} ${row.status || ""}`.toLowerCase();
      return hay.includes(q);
    });

    els.visibleRowsNote.textContent = `Exibindo ${visibleRows.length} de ${totalCount} registros`;

    if (visibleRows.length === 0) {
      els.tableBody.innerHTML = `<tr><td colspan="${headers.length + 2}" class="no-match-cell">Nenhuma venda encontrada para o filtro/busca atual.</td></tr>`;
    } else {
      const parts = [];
      visibleRows.forEach((row) => {
        const isDone = row.status === "lancado";
        const isNewlyAdded =
          !isDone &&
          latestImportId !== null &&
          row.import_id === latestImportId &&
          (day.imports || []).length > 1;

        let tr = `<tr data-tid="${utils.escapeHtml(row.tid)}" class="${isDone ? "done" : ""}">`;
        tr += `<td class="chk-col"><button type="button" class="chk-btn ${isDone ? "checked" : ""}" aria-label="${isDone ? "Desmarcar lançamento" : "Marcar como lançado"}" title="${isDone ? "Desmarcar lançamento" : "Marcar como lançado (" + utils.escapeHtml(currentShift) + ")"}">${isDone ? "✓" : ""}</button></td>`;

        headers.forEach((_, colIdx) => {
          const rawVal = row.cells && colIdx < row.cells.length ? row.cells[colIdx] : "";
          let displayVal = String(rawVal ?? "");
          let copyVal = displayVal;
          let extraCls = "";

          if (colIdx === idxValor) {
            const num = utils.parseValorBR(rawVal);
            if (Number.isFinite(num)) {
              displayVal = utils.formatValorCell(num);
              copyVal = utils.formatValorCopy(num);
            }
            extraCls = " cell-num";
          } else if (colIdx === idxTid) {
            extraCls = " cell-mono";
          }

          tr += `<td class="data-cell${extraCls}" data-copy="${utils.escapeHtml(copyVal)}" title="Clique para copiar">${utils.escapeHtml(displayVal)}</td>`;
        });

        let badgeHtml = "";
        if (isDone) {
          const timeStr = row.lancado_em ? utils.formatTimeShort(row.lancado_em) : "";
          badgeHtml = `<span class="status-badge badge-done">${utils.escapeHtml(row.turno || "Lançado")}${timeStr ? ` <span class="badge-time">${utils.escapeHtml(timeStr)}</span>` : ""}</span>`;
        } else if (isNewlyAdded) {
          badgeHtml = '<span class="status-badge badge-new">Pendente · Novo</span>';
        } else {
          badgeHtml = '<span class="status-badge badge-pending">Pendente</span>';
        }

        tr += `<td>${badgeHtml}</td></tr>`;
        parts.push(tr);
      });
      els.tableBody.innerHTML = parts.join("");
    }

    const imports = day.imports || [];
    if (imports.length > 0) {
      const last = imports[imports.length - 1];
      els.importLogBar.innerHTML =
        `<span>Última importação: <strong>${utils.escapeHtml(last.filename)}</strong> (${utils.escapeHtml(last.shift)} · ${utils.escapeHtml(utils.formatDateTimeBR(last.at))})</span>` +
        `<span>Importações hoje: <strong>${imports.length}</strong></span>`;
      els.importLogBar.classList.remove("hidden");
    } else {
      els.importLogBar.classList.add("hidden");
    }
  }

  function showMergeSummary(summary) {
    const utils = CieloApp.utils;
    els.mergeFileMeta.textContent = `${summary.filename} · Turno: ${summary.shift} · ${utils.formatDateTimeBR(summary.at)}`;

    const items = [
      `<span class="stat-added">+${summary.added} novo(s) TID(s) adicionado(s) como Pendente</span>`,
      `<span class="stat-preserved"><strong>${summary.preserved_total}</strong> TID(s) preservado(s) intacto(s) (${summary.preserved_done} Lançado · ${summary.preserved_pending} Pendente)</span>`,
    ];

    if (summary.ignored_count > 0) {
      items.push(
        `<span class="stat-ignored">${summary.ignored_count} linha(s) res/PAY ignorada(s)</span>`
      );
    }
    if (summary.duplicates_in_file > 0) {
      items.push(
        `<span class="stat-ignored">${summary.duplicates_in_file} TID(s) repetido(s) no arquivo ignorado(s)</span>`
      );
    }

    els.mergeStats.innerHTML = items.join("");
    els.mergeBanner.classList.remove("hidden");
  }

  async function loadToday(options) {
    const opts = options || {};
    const silent = Boolean(opts.silent);
    const sinceVersion = opts.useSinceVersion && currentDay ? currentDay.version : null;
    const sinceDay = opts.useSinceVersion && currentDay ? currentDay.date : null;

    if (isSyncing && silent) return;
    isSyncing = true;

    try {
      const res = await store.getToday(sinceVersion, sinceDay);
      if (store.mode === "api") {
        setSyncStatus("online", "Online · Sincronizado");
      } else {
        setSyncStatus("offline", "Modo Local (Navegador)");
      }

      if (res.changed) {
        const prevDate = currentDay ? currentDay.date : null;
        currentDay = res.day || CieloApp.store.createEmptyDay(res.date);
        // Se houve virada automática às 06:00, limpa também o banner da mesclagem anterior
        if (prevDate && prevDate !== currentDay.date) {
          latestImportId = null;
          els.mergeBanner.classList.add("hidden");
        }
        renderAll();
      }
    } catch (err) {
      setSyncStatus("error", "Sem conexão com servidor");
      if (!silent) {
        showToast(err.message || "Falha ao carregar dados.", "error");
      }
    } finally {
      isSyncing = false;
    }
  }

  async function handleFileImport(file) {
    if (!file) return;
    els.btnImport.disabled = true;
    try {
      const buffer = await file.arrayBuffer();
      const parsed = CieloApp.excel.parseCieloWorkbook(buffer);

      if (parsed.rows.length === 0) {
        showToast(
          `Nenhuma venda válida encontrada (${parsed.ignoredCount} linhas res/PAY filtradas).`,
          "error"
        );
        return;
      }

      const result = await store.importRows({
        filename: file.name,
        shift: currentShift,
        headers: parsed.headers,
        rows: parsed.rows,
        ignored_count: parsed.ignoredCount,
      });

      currentDay = result.day;
      const imports = currentDay.imports || [];
      latestImportId = imports.length > 0 ? imports[imports.length - 1].id : null;

      renderAll();
      showMergeSummary(result.summary);

      if (result.summary.added > 0) {
        showToast(`+${result.summary.added} venda(s) adicionada(s)!`, "success");
      } else {
        showToast("Planilha conferida: nenhum TID novo — lançamentos preservados.", "success");
      }
    } catch (err) {
      showToast(err.message || "Erro ao importar planilha.", "error");
    } finally {
      els.btnImport.disabled = false;
      els.fileInput.value = "";
    }
  }

  async function handleToggleRow(tid) {
    if (!currentDay) return;
    const row = (currentDay.rows || []).find(
      (r) => String(r.tid).trim() === String(tid).trim()
    );
    if (!row) return;

    const nextStatus = row.status === "lancado" ? "pendente" : "lancado";
    const prevSnapshot = {
      status: row.status,
      turno: row.turno,
      lancado_em: row.lancado_em,
    };

    row.status = nextStatus;
    row.turno = nextStatus === "lancado" ? currentShift : null;
    row.lancado_em = nextStatus === "lancado" ? CieloApp.utils.nowISOLocal() : null;
    renderAll();

    try {
      const res = await store.toggleItem(tid, nextStatus, currentShift);
      if (res.item) {
        row.status = res.item.status;
        row.turno = res.item.turno;
        row.lancado_em = res.item.lancado_em;
      }
      if (typeof res.version === "number") {
        currentDay.version = res.version;
      }
      if (res.updated_at) {
        currentDay.updated_at = res.updated_at;
      }
      renderAll();
    } catch (err) {
      row.status = prevSnapshot.status;
      row.turno = prevSnapshot.turno;
      row.lancado_em = prevSnapshot.lancado_em;
      renderAll();
      showToast(err.message || "Erro ao salvar marcação.", "error");
    }
  }

  function prepareAndPrint() {
    const utils = CieloApp.utils;
    const day = currentDay;
    if (!day || !day.rows || day.rows.length === 0) {
      showToast("Importe uma planilha antes de imprimir.", "error");
      return;
    }

    const doneRows = day.rows.filter((r) => r.status === "lancado");
    if (doneRows.length === 0) {
      alert(
        "Nenhuma linha marcada como lançada ainda. Clique na caixinha à esquerda das linhas já conferidas antes de imprimir."
      );
      return;
    }

    const headers = day.headers || [];
    const idxValor = getValorBrutoColIdx(headers);
    const totalDone = doneRows.reduce((acc, r) => {
      const v = utils.parseValorBR(r.valor_bruto);
      return acc + (Number.isFinite(v) ? v : 0);
    }, 0);

    els.printMeta.textContent =
      `Gerado em ${new Date().toLocaleString("pt-BR")} — ${doneRows.length} lançamento(s)`;
    els.printTotal.textContent = utils.formatBRL(totalDone);

    let headHtml = "<tr>";
    headers.forEach((h, i) => {
      const align = i === idxValor ? ' style="text-align:right"' : "";
      headHtml += `<th${align}>${utils.escapeHtml(h)}</th>`;
    });
    headHtml += "<th>TURNO</th></tr>";
    els.printTableHead.innerHTML = headHtml;

    const bodyParts = doneRows.map((row, idx) => {
      const zebra = idx % 2 === 0 ? "print-row-a" : "print-row-b";
      let tr = `<tr class="${zebra}">`;
      headers.forEach((_, colIdx) => {
        const rawVal = row.cells && colIdx < row.cells.length ? row.cells[colIdx] : "";
        let displayVal = String(rawVal ?? "");
        let style = "";
        if (colIdx === idxValor) {
          const num = utils.parseValorBR(rawVal);
          if (Number.isFinite(num)) {
            displayVal = utils.formatValorCell(num);
          }
          style = ' style="text-align:right;font-weight:700"';
        }
        tr += `<td${style}>${utils.escapeHtml(displayVal)}</td>`;
      });
      const timeStr = row.lancado_em ? ` (${utils.formatTimeShort(row.lancado_em)})` : "";
      tr += `<td>${utils.escapeHtml((row.turno || "") + timeStr)}</td></tr>`;
      return tr;
    });

    els.printTableBody.innerHTML = bodyParts.join("");
    global.print();
  }

  function startSyncLoop() {
    if (pollTimer) clearInterval(pollTimer);
    if (store.mode === "api") {
      pollTimer = setInterval(() => {
        if (!document.hidden) {
          loadToday({ silent: true, useSinceVersion: true });
        }
      }, POLL_INTERVAL_MS);

      document.addEventListener("visibilitychange", () => {
        if (!document.hidden) {
          loadToday({ silent: true, useSinceVersion: true });
        }
      });
    } else {
      global.addEventListener("storage", (ev) => {
        if (ev.key === CieloApp.store.LOCAL_STORAGE_KEY) {
          loadToday({ silent: true, useSinceVersion: false });
        }
      });
    }
  }

  function bindEvents() {
    document.querySelectorAll(".shift-btn").forEach((btn) => {
      btn.addEventListener("click", () => setShift(btn.dataset.shift, true));
    });

    els.btnTheme.addEventListener("click", () => {
      const next = currentTheme === "dark" ? "light" : "dark";
      applyTheme(next, true);
      showToast(`Tema ${next === "dark" ? "escuro" : "claro"} ativado`);
    });

    const triggerFilePicker = () => els.fileInput.click();
    els.btnImport.addEventListener("click", triggerFilePicker);
    els.btnEmptyImport.addEventListener("click", triggerFilePicker);
    els.fileInput.addEventListener("change", (ev) => {
      const file = ev.target.files && ev.target.files[0];
      if (file) handleFileImport(file);
    });

    els.btnRefresh.addEventListener("click", async () => {
      await loadToday({ silent: false, useSinceVersion: false });
      showToast("Dados atualizados", "success");
    });

    els.btnCloseMergeBanner.addEventListener("click", () => {
      els.mergeBanner.classList.add("hidden");
    });

    document.querySelectorAll(".filter-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        currentFilter = btn.dataset.filter;
        renderAll();
      });
    });

    els.searchInput.addEventListener("input", (ev) => {
      searchQuery = ev.target.value;
      renderAll();
    });

    els.tableBody.addEventListener("click", async (ev) => {
      const chkBtn = ev.target.closest(".chk-btn");
      if (chkBtn) {
        const tr = chkBtn.closest("tr");
        if (tr && tr.dataset.tid) {
          await handleToggleRow(tr.dataset.tid);
        }
        return;
      }

      const cell = ev.target.closest("td.data-cell");
      if (cell) {
        const textToCopy = cell.getAttribute("data-copy") ?? cell.textContent;
        cell.classList.remove("copy-flash");
        void cell.offsetWidth;
        cell.classList.add("copy-flash");
        const ok = await CieloApp.utils.copyText(textToCopy);
        if (ok) {
          showToast(`Copiado: ${textToCopy}`, "success");
        } else {
          showToast("Não foi possível copiar automaticamente.", "error");
        }
      }
    });

    els.btnPrint.addEventListener("click", prepareAndPrint);

    els.btnExcel.addEventListener("click", () => {
      try {
        CieloApp.excel.exportBatchToExcel(currentDay);
        showToast("Planilha Excel exportada!", "success");
      } catch (err) {
        showToast(err.message || "Erro ao exportar Excel.", "error");
      }
    });
  }

  async function bootstrap() {
    cacheElements();
    applyTheme(loadInitialTheme(), false);
    setShift(loadInitialShift(), false);
    bindEvents();

    store = await CieloApp.store.initStore();
    await loadToday({ silent: false, useSinceVersion: false });
    startSyncLoop();
  }

  document.addEventListener("DOMContentLoaded", bootstrap);
})(window);
