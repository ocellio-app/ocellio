// ocellio UX wave A — keyboard browsing (plexus ADR vq4g5mb5qxsgu4gxgo0x).
// j/k move real focus over Wissen hits / connection rows / provenance links
// (Enter then follows natively), Backspace goes back, Escape dismisses the
// cursor; [ / ] walk a supersedes chain on the entity page. CSP-clean external
// script; reads the neighborhood from data attributes. Puls v3 (a44, WP-1
// F018): the dead a.entity-card target is gone; entity rows are the full-row
// link a.conn-link, a direct child of .connection-row.
(function () {
  "use strict";
  var SELECTOR = "a.wsn-hit, .connection-row > a.conn-link, .trail-row > a";
  var idx = -1;

  function targets() {
    // skip links hidden inside collapsed groups/backlinks — they become
    // reachable as soon as the user expands the details element — and links
    // inside the peek overlay (the cursor stays on the underlying page)
    // Wissen v3 (a45): search hits are <details class="wx-hit">; their summary
    // row stays visible while closed, and Enter expands it.
    return Array.prototype.slice.call(
      document.querySelectorAll(SELECTOR + ", details.wx-hit > summary"))
      .filter(function (el) {
        var host = el.tagName === "SUMMARY" ? el.parentElement.parentElement : el;
        return !host.closest("details:not([open])") && !el.closest("#peek");
      });
  }
  function cmdkOpen() {
    var c = document.getElementById("cmdk");
    return c && !c.hidden;
  }
  function inField(el) {
    if (!el) return false;
    var tag = (el.tagName || "").toLowerCase();
    return tag === "input" || tag === "textarea" || tag === "select" || el.isContentEditable;
  }
  function clearCursor() {
    idx = -1;
    document.querySelectorAll(".kbd-focus").forEach(function (el) {
      el.classList.remove("kbd-focus");
    });
  }
  function focusAt(i) {
    var els = targets();
    if (!els.length) return;
    idx = ((i % els.length) + els.length) % els.length;
    els.forEach(function (el, n) { el.classList.toggle("kbd-focus", n === idx); });
    els[idx].focus({ preventScroll: true });  // real focus → native Enter follows
    els[idx].scrollIntoView({ block: "nearest" });
  }
  function walkSupersedes(step) {
    // The trail card marks the nearest chain neighbours: "prev" = the entity
    // this one supersedes, "next" = the entity that superseded this one.
    var row = document.querySelector('.trail-row[data-trail-step="' + step + '"]');
    if (row && row.dataset.peerId) window.location.assign("/entities/" + row.dataset.peerId);
  }

  document.addEventListener("keydown", function (e) {
    if (cmdkOpen() || inField(e.target) || e.metaKey || e.ctrlKey || e.altKey) return;
    if (e.key === "j") focusAt(idx + 1);
    else if (e.key === "k") focusAt(idx === -1 ? -1 : idx - 1);  // idle → last
    else if (e.key === "Escape") clearCursor();
    else if (e.key === "Backspace") {
      e.preventDefault();
      // with an open peek, Backspace pops the peek stack instead of the page
      var peekEl = document.getElementById("peek");
      if (peekEl && !peekEl.hidden) {
        var back = document.getElementById("peek-back");
        if (back && !back.hidden) back.click();
        else document.getElementById("peek-close").click();
        return;
      }
      history.back();
    }
    else if (e.key === "]") walkSupersedes("next");
    else if (e.key === "[") walkSupersedes("prev");
  });
})();
