// ocellio S5-C Task 5 — connection bottom-sheet. A single reusable
// <dialog class="sheet"> is filled from /api/entities/<id>/preview when a row's
// ⓘ (.sheet-trigger) button is pressed: works on mobile (docked bottom sheet via
// CSS) and as a Desktop click-fallback beside the hover-preview/peek extras.
// CSP-clean and XSS-safe: every node built with createElement/textContent — no
// innerHTML anywhere, the preview excerpt is set as textContent only.
(function () {
  "use strict";
  var dialog = document.querySelector("dialog.sheet");
  if (!dialog || typeof dialog.showModal !== "function") return;
  var bodyEl = dialog.querySelector(".sheet-body");
  var reqId = 0;

  function message(cls, text) {
    bodyEl.textContent = "";
    var p = document.createElement("p");
    p.className = cls;
    p.textContent = text;
    bodyEl.appendChild(p);
  }

  function render(d) {
    bodyEl.textContent = "";
    var title = document.createElement("h2");
    title.className = "sheet-title";
    title.textContent = d.title;
    var meta = document.createElement("div");
    meta.className = "sheet-meta";
    meta.textContent = (d.kind || "node") + " · " + d.context + " · " + d.status
      + " · v" + d.version + " · " + d.edge_count
      + (d.edge_count === 1 ? " Verbindung" : " Verbindungen");
    bodyEl.appendChild(title);
    bodyEl.appendChild(meta);
    if (d.excerpt) {
      var ex = document.createElement("p");
      ex.className = "sheet-excerpt";
      ex.textContent = d.excerpt;  // textContent only — never innerHTML
      bodyEl.appendChild(ex);
    }
    var open = document.createElement("a");
    open.className = "sheet-open";
    open.href = "/entities/" + encodeURIComponent(d.id);
    open.textContent = ocellio.t("Open") + " →";
    bodyEl.appendChild(open);
  }

  function openFor(id) {
    var my = ++reqId;
    message("sheet-loading", ocellio.t("Loading…"));
    if (!dialog.open) dialog.showModal();
    fetch("/api/entities/" + encodeURIComponent(id) + "/preview",
          { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("nf"); return r.json(); })
      .then(function (d) { if (my === reqId) render(d); })
      .catch(function () {
        if (my === reqId) message("sheet-error", ocellio.t("Preview not available."));
      });
  }

  document.addEventListener("click", function (e) {
    var t = e.target;
    if (!t || !t.closest) return;
    var trigger = t.closest(".sheet-trigger");
    if (trigger) {
      e.preventDefault();
      var id = trigger.getAttribute("data-peer-id");
      if (id) openFor(id);
      return;
    }
    if (t.closest(".sheet-close")) { dialog.close(); return; }
    // A click whose target is the dialog itself lands on the ::backdrop
    // (the .sheet-panel captures its own clicks) → dismiss.
    if (t === dialog) dialog.close();
  });
})();
