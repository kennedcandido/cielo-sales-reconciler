(function (global) {
  "use strict";

  const CieloApp = (global.CieloApp = global.CieloApp || {});

  // Únicas colunas exibidas na tabela, na ordem exata do relatório Cielo
  const COLUNAS_PERMITIDAS = [
    { label: "Data da venda", keys: ["DATA DA VENDA"] },
    { label: "Hora da venda", keys: ["HORA DA VENDA", "HORA"] },
    { label: "Forma de pagamento", keys: ["FORMA DE PAGAMENTO"] },
    {
      label: "Quantidade total de parcelas",
      keys: ["QUANTIDADE TOTAL DE PARCELAS", "PARCELAS"],
    },
    { label: "Bandeira", keys: ["BANDEIRA"] },
    { label: "Valor bruto", keys: ["VALOR BRUTO"] },
    { label: "TID", keys: ["TID"] },
  ];

  function normalizeHeader(val) {
    return String(val ?? "")
      .replace(/\s+/g, " ")
      .trim()
      .normalize("NFD")
      .replace(/[\u0300-\u036f]/g, "")
      .toUpperCase();
  }

  function formatExcelCell(val, primaryKey) {
    if (val === undefined || val === null) return "";
    if (
      primaryKey === "DATA DA VENDA" &&
      typeof val === "number" &&
      Number.isFinite(val) &&
      val > 25000 &&
      val < 90000
    ) {
      const d = new Date(Math.round((Math.floor(val) - 25569) * 86400 * 1000));
      if (!Number.isNaN(d.getTime())) {
        const dd = String(d.getUTCDate()).padStart(2, "0");
        const mm = String(d.getUTCMonth() + 1).padStart(2, "0");
        const yyyy = d.getUTCFullYear();
        return `${dd}/${mm}/${yyyy}`;
      }
    }
    if (
      primaryKey === "HORA DA VENDA" &&
      typeof val === "number" &&
      Number.isFinite(val) &&
      val >= 0 &&
      val < 1
    ) {
      const totalMinutes = Math.round(val * 24 * 60);
      const hh = String(Math.floor(totalMinutes / 60) % 24).padStart(2, "0");
      const mm = String(totalMinutes % 60).padStart(2, "0");
      return `${hh}:${mm}`;
    }
    return val;
  }

  function parseCieloWorkbook(arrayBuffer) {
    const utils = CieloApp.utils;
    if (typeof global.XLSX === "undefined") {
      throw new Error("Biblioteca XLSX local não carregada.");
    }

    const wb = global.XLSX.read(new Uint8Array(arrayBuffer), { type: "array" });
    if (!wb.SheetNames || wb.SheetNames.length === 0) {
      throw new Error("A planilha não possui abas válidas.");
    }

    const ws = wb.Sheets[wb.SheetNames[0]];
    const rawRows = global.XLSX.utils.sheet_to_json(ws, { header: 1, defval: "" });

    // Localiza a linha REAL do cabeçalho da tabela (célula exata "Número do pedido"),
    // evitando falso positivo em linhas de título/filtros no topo do relatório Cielo.
    let headerRow = -1;
    for (let i = 0; i < rawRows.length; i++) {
      const row = rawRows[i];
      if (!Array.isArray(row)) continue;
      const normalizedCells = Array.from(row, normalizeHeader);
      if (normalizedCells.includes("NUMERO DO PEDIDO")) {
        headerRow = i;
        if (normalizedCells.includes("TID") || normalizedCells.includes("VALOR BRUTO")) {
          break;
        }
      }
    }

    if (headerRow < 0) {
      throw new Error("Cabeçalho 'Número do pedido' não encontrado na planilha.");
    }

    const allHeaders = Array.from(rawRows[headerRow], (v) =>
      String(v ?? "").replace(/\s+/g, " ").trim()
    );
    const allHeadersNorm = allHeaders.map(normalizeHeader);
    const dataRows = rawRows.slice(headerRow + 1);

    const idxPedido = allHeadersNorm.indexOf("NUMERO DO PEDIDO");
    const idxTid = allHeadersNorm.indexOf("TID");

    // Seleciona EXCLUSIVAMENTE as 7 colunas definidas em COLUNAS_PERMITIDAS, na ordem fixa
    const selectedCols = [];
    COLUNAS_PERMITIDAS.forEach((spec) => {
      let foundIdx = -1;
      for (let k = 0; k < spec.keys.length; k++) {
        const idx = allHeadersNorm.indexOf(spec.keys[k]);
        if (idx >= 0) {
          foundIdx = idx;
          break;
        }
      }
      if (foundIdx >= 0) {
        selectedCols.push({
          colIdx: foundIdx,
          header: spec.label,
          primaryKey: spec.keys[0],
        });
      }
    });

    if (selectedCols.length === 0) {
      throw new Error("Nenhuma das colunas esperadas da Cielo foi encontrada na planilha.");
    }

    const headers = selectedCols.map((c) => c.header);
    const idxValorBrutoInKept = selectedCols.findIndex(
      (c) => c.primaryKey === "VALOR BRUTO"
    );

    let ignoredCount = 0;
    const rows = [];
    const fallbackCounter = Object.create(null);

    for (let rIdx = 0; rIdx < dataRows.length; rIdx++) {
      const r = dataRows[rIdx];
      if (!Array.isArray(r)) continue;

      // Ignora linhas completamente vazias
      const hasAnyValue = r.some(
        (v) => v !== undefined && v !== null && String(v).trim() !== ""
      );
      if (!hasAnyValue) continue;

      const pedido = idxPedido >= 0 ? String(r[idxPedido] ?? "").trim() : "";
      if (pedido.startsWith("res") || pedido.startsWith("PAY")) {
        ignoredCount++;
        continue;
      }

      const cells = selectedCols.map((col) =>
        formatExcelCell(r[col.colIdx], col.primaryKey)
      );

      let tid = idxTid >= 0 ? String(r[idxTid] ?? "").trim() : "";
      if (!tid) {
        const sig = cells.map((c) => String(c)).join("|");
        const baseHash = utils.hashString(sig);
        fallbackCounter[baseHash] = (fallbackCounter[baseHash] || 0) + 1;
        tid = `SEM_TID_${baseHash}_${fallbackCounter[baseHash]}`;
      }

      let valorBruto = 0;
      if (idxValorBrutoInKept >= 0) {
        const parsed = utils.parseValorBR(cells[idxValorBrutoInKept]);
        if (Number.isFinite(parsed)) {
          valorBruto = Math.round(parsed * 100) / 100;
        }
      }

      rows.push({
        tid,
        cells,
        valor_bruto: valorBruto,
      });
    }

    return {
      headers,
      rows,
      ignoredCount,
    };
  }

  function sanitizeExcelCell(val) {
    if (typeof val !== "string") return val;
    // Mitiga Formula Injection (CSV/Excel Injection) em planilhas exportadas
    if (/^[\t\r\n]*[=+\-@]/.test(val)) {
      return "'" + val;
    }
    return val;
  }

  function exportBatchToExcel(batch) {
    const utils = CieloApp.utils;
    if (typeof global.XLSX === "undefined") {
      throw new Error("Biblioteca XLSX local não carregada.");
    }
    if (!batch || !Array.isArray(batch.rows) || batch.rows.length === 0) {
      throw new Error("Importe uma planilha antes de exportar.");
    }

    const baseHeaders = batch.headers || [];
    const idxValor = baseHeaders.findIndex(
      (h) => String(h || "").trim().toUpperCase() === "VALOR BRUTO"
    );

    const exportHeaders = [...baseHeaders, "Status", "Turno", "Lançado por", "Lançado em"].map(
      sanitizeExcelCell
    );
    const aoa = [exportHeaders];

    let totalGeral = 0;
    let totalLancado = 0;
    let totalPendente = 0;
    let qtdLancada = 0;
    let qtdPendente = 0;

    batch.rows.forEach((row) => {
      const isDone = row.status === "lancado";
      const line = baseHeaders.map((_, colIdx) => {
        const raw = row.cells && colIdx < row.cells.length ? row.cells[colIdx] : "";
        if (colIdx === idxValor) {
          const n = utils.parseValorBR(raw);
          if (Number.isFinite(n)) {
            totalGeral += n;
            if (isDone) totalLancado += n;
            else totalPendente += n;
            return n;
          }
        }
        return sanitizeExcelCell(raw);
      });

      line.push(isDone ? "Lançado" : "Pendente");
      line.push(sanitizeExcelCell(isDone && row.turno ? row.turno : ""));
      line.push(sanitizeExcelCell(isDone ? (row.lancado_por || row.turno || "") : ""));
      line.push(isDone && row.lancado_em ? utils.formatDateTimeBR(row.lancado_em) : "");

      if (isDone) qtdLancada++;
      else qtdPendente++;

      aoa.push(line);
    });

    if (idxValor >= 0) {
      const emptyRow = () => new Array(exportHeaders.length).fill("");

      const rTotal = emptyRow();
      rTotal[0] = "TOTAL GERAL";
      rTotal[idxValor] = Math.round(totalGeral * 100) / 100;

      const rDone = emptyRow();
      rDone[0] = `TOTAL LANÇADO (${qtdLancada})`;
      rDone[idxValor] = Math.round(totalLancado * 100) / 100;

      const rPending = emptyRow();
      rPending[0] = `TOTAL PENDENTE (${qtdPendente})`;
      rPending[idxValor] = Math.round(totalPendente * 100) / 100;

      aoa.push([], rTotal, rDone, rPending);
    }

    const ws = global.XLSX.utils.aoa_to_sheet(aoa);

    if (idxValor >= 0) {
      for (let r = 1; r < aoa.length; r++) {
        const ref = global.XLSX.utils.encode_cell({ r, c: idxValor });
        if (ws[ref] && ws[ref].t === "n") {
          ws[ref].z = "#,##0.00";
        }
      }
    }

    ws["!cols"] = exportHeaders.map((h, c) => {
      let width = String(h).length;
      aoa.forEach((l) => {
        const v = l[c];
        if (v !== undefined && v !== null) {
          width = Math.max(width, String(v).length);
        }
      });
      return { wch: Math.min(width + 3, 42) };
    });

    const wb = global.XLSX.utils.book_new();
    global.XLSX.utils.book_append_sheet(wb, ws, "Vendas");

    const now = new Date();
    const hhmm =
      String(now.getHours()).padStart(2, "0") +
      String(now.getMinutes()).padStart(2, "0");
    const datePart = batch.date || utils.todayISODate();

    global.XLSX.writeFile(wb, `Relatorio_Vendas_${datePart}_${hhmm}.xlsx`);
  }

  CieloApp.excel = {
    COLUNAS_PERMITIDAS,
    parseCieloWorkbook,
    exportBatchToExcel,
  };
})(window);
