// ocellio — header dropdown menus (Manage, Account). CSP-clean, no inline JS.
// Each menu is a [data-menu] wrapper holding a [data-menu-btn] toggle and a
// [data-menu-panel] (hidden by default). Click toggles; outside-click and Esc
// close; opening one closes the others. Progressive enhancement: with JS off
// the panels stay reachable via the [hidden] removal fallback below disabled —
// links inside remain crawlable and the buttons are real <a>/<form> actions.
(function () {
  "use strict";
  var menus = [].slice.call(document.querySelectorAll("[data-menu]"));
  if (!menus.length) return;

  function panelOf(m) { return m.querySelector("[data-menu-panel]"); }
  function btnOf(m) { return m.querySelector("[data-menu-btn]"); }

  function closeAll(except) {
    menus.forEach(function (m) {
      if (m === except) return;
      var p = panelOf(m), b = btnOf(m);
      if (p) p.hidden = true;
      if (b) b.setAttribute("aria-expanded", "false");
      m.classList.remove("is-open");
    });
  }

  menus.forEach(function (m) {
    var btn = btnOf(m), panel = panelOf(m);
    if (!btn || !panel) return;
    btn.addEventListener("click", function (e) {
      e.stopPropagation();
      var willOpen = panel.hidden;
      closeAll(m);
      panel.hidden = !willOpen;
      btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
      m.classList.toggle("is-open", willOpen);
    });
    // Clicks inside the panel (links/forms) should not bubble to the document
    // close handler before the navigation/submit fires.
    panel.addEventListener("click", function (e) { e.stopPropagation(); });
  });

  // External toggles: a [data-menu-btn-for="<name>"] button living OUTSIDE the
  // menu wrapper (e.g. the mobile bottom-nav "Konto" button) toggles the panel
  // of [data-menu="<name>"] — same open/close logic as an in-wrapper btn.
  [].slice.call(document.querySelectorAll("[data-menu-btn-for]"))
    .forEach(function (ext) {
      ext.addEventListener("click", function (e) {
        e.stopPropagation();
        var m = document.querySelector(
          '[data-menu="' + ext.getAttribute("data-menu-btn-for") + '"]');
        if (!m) return;
        var panel = panelOf(m), btn = btnOf(m);
        if (!panel) return;
        var willOpen = panel.hidden;
        closeAll(m);
        panel.hidden = !willOpen;
        if (btn) btn.setAttribute("aria-expanded", willOpen ? "true" : "false");
        m.classList.toggle("is-open", willOpen);
      });
    });

  // Settings sidebar on narrow screens is one scrollable row (decision
  // 06b17bf7): bring the current page's entry into view, it may sit off-screen.
  var cur = document.querySelector(".set-nav [aria-current]");
  if (cur && cur.parentNode.parentNode.scrollWidth > cur.parentNode.parentNode.clientWidth) {
    cur.scrollIntoView({ block: "nearest", inline: "center" });
  }

  // Tables that scroll sideways (narrow screens) must be reachable by keyboard
  // (axe scrollable-region-focusable): focusable region named after the
  // section heading, only where the table really overflows.
  [].slice.call(document.querySelectorAll(".set-tbl, .tbl-scroll")).forEach(function (box) {
    if (box.scrollWidth <= box.clientWidth) return;
    var sec = box.closest("section, details");
    var h = sec && sec.querySelector("h2, h3");
    box.setAttribute("tabindex", "0");
    box.setAttribute("role", "region");
    box.setAttribute("aria-label", h ? h.textContent.trim() : document.title);
  });

  document.addEventListener("click", function () { closeAll(null); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeAll(null);
  });
})();
