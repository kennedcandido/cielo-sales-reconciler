(function () {
  "use strict";
  try {
    var saved = localStorage.getItem("cielo_frontdesk_theme_v1");
    var theme =
      saved === "dark" || saved === "light"
        ? saved
        : window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light";
    document.documentElement.setAttribute("data-theme", theme);
  } catch (_) {}
})();
