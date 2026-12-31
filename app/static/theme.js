"use strict";
// Runs before the page is drawn, so it opens in the right colours: the choice made with the sun and moon button, or else
// the device's own setting. The dark colours are for screens only, so printing always uses the light ones.
(function () {
  const root = document.documentElement, system = matchMedia("(prefers-color-scheme: dark)");
  const saved = () => { try { return localStorage.getItem("theme"); } catch { return null; } };
  function apply() {
    const choice = saved(), theme = choice === "dark" || choice === "light" ? choice : system.matches ? "dark" : "light";
    root.dataset.theme = theme;
    const bar = document.querySelector('meta[name="theme-color"]');
    if (bar) bar.content = theme === "dark" ? "#090C10" : "#F3F5F9";
  }
  apply();
  system.addEventListener("change", apply);
  document.addEventListener("click", event => {
    if (!event.target.closest("[data-theme-toggle]")) return;
    try { localStorage.setItem("theme", root.dataset.theme === "dark" ? "light" : "dark"); apply(); }
    catch { root.dataset.theme = root.dataset.theme === "dark" ? "light" : "dark"; }
  });
})();
