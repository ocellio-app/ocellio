// ocellio S4 — theme toggle (light/dark), localStorage-persisted. CSP-clean.
(function () {
  "use strict";
  var KEY = "ocellio-theme";
  function apply(t) {
    document.documentElement.setAttribute("data-theme", t === "light" ? "light" : "dark");
  }
  // Apply early (script is in <head>) to minimise flash; light is the default
  // (matches the brand wordmark: navy on light).
  try { apply(localStorage.getItem(KEY) || "light"); } catch (e) { apply("light"); }

  function wire() {
    var btn = document.getElementById("theme-toggle");
    if (!btn) return;
    btn.addEventListener("click", function () {
      var cur = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
      var next = cur === "light" ? "dark" : "light";
      apply(next);
      try { localStorage.setItem(KEY, next); } catch (e) { /* ignore */ }
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire);
  else wire();
})();
