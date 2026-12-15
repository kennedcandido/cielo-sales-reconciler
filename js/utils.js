(function (global) {
  "use strict";

  const CieloApp = (global.CieloApp = global.CieloApp || {});

  function parseValorBR(val) {
    if (typeof val === "number" && Number.isFinite(val)) return val;
    if (val === null || val === undefined) return NaN;

    let s = String(val)
      .replace(/R\$/gi, "")
      .replace(/[\s\u00a0]/g, "");

    if (!s) return NaN;

    const lastComma = s.lastIndexOf(",");
    const lastDot = s.lastIndexOf(".");

    if (lastComma > -1 && lastDot > -1) {
      if (lastComma > lastDot) {
        // Formato BR: 1.234,56
        s = s.replace(/\./g, "").replace(",", ".");
      } else {
        // Formato US: 1,234.56
        s = s.replace(/,/g, "");
      }
    } else if (lastComma > -1) {
      const parts = s.split(",");
      if (parts.length > 2) {
        if (parts[parts.length - 1].length === 2) {
          s = parts.slice(0, -1).join("") + "." + parts[parts.length - 1];
        } else {
          s = s.replace(/,/g, "");
        }
      } else {
        s = s.replace(",", ".");
      }
    } else if (lastDot > -1) {
      // Ex: 1.234 ou 1.234.567 (apenas separadores de milhar)
      if (/^-?\d{1,3}(\.\d{3})+$/.test(s)) {
        s = s.replace(/\./g, "");
      }
    }

    const n = parseFloat(s);
    return Number.isFinite(n) ? n : NaN;
  }

  function formatBRL(num) {
    const safe = Number.isFinite(Number(num)) ? Number(num) : 0;
    return (
      "R$ " +
      safe.toLocaleString("pt-BR", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      })
    );
  }

  function formatValorCell(num) {
    const safe = Number.isFinite(Number(num)) ? Number(num) : 0;
    return safe.toLocaleString("pt-BR", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    });
  }

  function formatValorCopy(num) {
    const safe = Number.isFinite(Number(num)) ? Number(num) : 0;
    return safe.toFixed(2).replace(".", ",");
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  async function copyText(text) {
    const str = String(text ?? "");
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(str);
        return true;
      } catch (_) {
        // Cai para o fallback abaixo
      }
    }

    const ta = document.createElement("textarea");
    ta.value = str;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function todayISODate() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function nowISOLocal() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    const h = String(d.getHours()).padStart(2, "0");
    const min = String(d.getMinutes()).padStart(2, "0");
    const s = String(d.getSeconds()).padStart(2, "0");
    return `${y}-${m}-${day}T${h}:${min}:${s}`;
  }

  function formatDateBR(isoDate) {
    if (!isoDate || typeof isoDate !== "string") return "";
    const parts = isoDate.split("-");
    if (parts.length !== 3) return isoDate;
    return `${parts[2]}/${parts[1]}/${parts[0]}`;
  }

  function formatTimeShort(isoDatetime) {
    if (!isoDatetime || typeof isoDatetime !== "string") return "";
    const idx = isoDatetime.indexOf("T");
    if (idx === -1) return isoDatetime;
    return isoDatetime.slice(idx + 1, idx + 6);
  }

  function formatDateTimeBR(isoDatetime) {
    if (!isoDatetime || typeof isoDatetime !== "string") return "";
    const parts = isoDatetime.split("T");
    if (parts.length < 2) return isoDatetime;
    const dParts = parts[0].split("-");
    const time = parts[1].slice(0, 5);
    if (dParts.length === 3) {
      return `${dParts[2]}/${dParts[1]} ${time}`;
    }
    return `${parts[0]} ${time}`;
  }

  function hashString(str) {
    let h = 2166136261;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0).toString(16).padStart(8, "0");
  }

  CieloApp.utils = {
    parseValorBR,
    formatBRL,
    formatValorCell,
    formatValorCopy,
    escapeHtml,
    copyText,
    todayISODate,
    nowISOLocal,
    formatDateBR,
    formatTimeShort,
    formatDateTimeBR,
    hashString,
  };
})(window);
