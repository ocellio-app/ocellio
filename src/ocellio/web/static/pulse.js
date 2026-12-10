// ocellio S5-A — proposal decision (/proposals, since pulse v3 without inbox on
// /pulse): 5s undo (progressive enhancement).
// Without JS: the ✓/✗ button POSTs immediately (PRG, server redirect back).
// With JS: the first submit is intercepted, an "Undo" chip appears,
// after 5 s without a click the form really submits (form.dataset.armed
// marks the second pass so the listener does not block itself).
//
// Row guard: per inbox row only ONE action may be armed. As soon as a
// decision is armed, the row is locked via row.dataset.pending and
// both buttons are disabled — prevents (a) a change of mind (approve+reject
// at once, wrong action wins) and (b) the double-click second timer, which
// would survive a single undo. The undo chip releases the lock again.
(function () {
  "use strict";
  document.querySelectorAll("[data-undo-row] form").forEach(function (form) {
    form.addEventListener("submit", function (ev) {
      if (form.dataset.armed === "1") return; // second pass: really send
      var row = form.closest("[data-undo-row]");
      if (row.dataset.pending) { ev.preventDefault(); return; } // row already armed
      ev.preventDefault();
      var buttons = row.querySelectorAll("button[type=submit]");
      row.dataset.pending = "1";
      buttons.forEach(function (b) { b.disabled = true; });
      var timer = setTimeout(function () {
        form.dataset.armed = "1";
        form.submit();
      }, 5000);
      var undo = document.createElement("button");
      undo.type = "button";
      undo.className = "chip";
      undo.textContent = ocellio.t("Undo (%(n)s s)", { n: 5 });
      undo.addEventListener("click", function () {
        clearTimeout(timer);
        undo.remove();
        delete row.dataset.pending;
        buttons.forEach(function (b) { b.disabled = false; });
        row.style.opacity = "";
      });
      row.style.opacity = "0.45";
      // Append to the actions cell, not the row: the triage-group head is a
      // two-column grid (1fr | auto), so appending to the row would drop the
      // chip onto a third grid line. Inside .tri-bulk (proposals.html bulk
      // buttons) it sits next to the buttons instead of the header text.
      // Fallback: the row.
      (row.querySelector(".tri-bulk") || row).appendChild(undo);
    });
  });
})();
