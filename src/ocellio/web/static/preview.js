// ocellio UX wave D — hover preview cards on entity links (plexus ADR
// vq4g5mb5qxsgu4gxgo0x). Delegated listener, 300 ms hover intent, request
// generation guard, one reused popover, per-page cache. CSP-clean and
// XSS-safe: content built with createElement/textContent only.
(function () {
  "use strict";
  if (!window.matchMedia || !window.matchMedia("(hover: hover)").matches) return;
  var pop = null, timer = null, reqId = 0, cache = {};

  function ensurePop() {
    if (pop) return pop;
    pop = document.createElement("div");
    pop.id = "preview-pop";
    pop.className = "preview-pop";
    pop.hidden = true;
    document.body.appendChild(pop);
    return pop;
  }
  function entityIdFrom(a) {
    var href = a.getAttribute("href") || "";
    var m = href.match(/^\/entities\/([0-9a-f-]{36})(?:[?#]|$)/);
    return m ? m[1] : null;
  }
  function hide() {
    if (timer) { clearTimeout(timer); timer = null; }
    reqId++;
    if (pop) pop.hidden = true;
  }
  function fill(d) {
    var p = ensurePop();
    p.textContent = "";
    var t = document.createElement("div");
    t.className = "preview-title"; t.textContent = d.title;
    var m = document.createElement("div");
    m.className = "preview-meta";
    m.textContent = (d.kind || "node") + " · " + d.context + " · " + d.status
      + " · v" + d.version + " · " + d.edge_count
      + (d.edge_count === 1 ? " edge" : " edges");
    p.appendChild(t); p.appendChild(m);
    if (d.excerpt) {
      var e = document.createElement("div");
      e.className = "preview-excerpt"; e.textContent = d.excerpt;
      p.appendChild(e);
    }
  }
  function position(a) {
    var r = a.getBoundingClientRect();
    var p = ensurePop();
    p.hidden = false;
    var x = Math.max(8, Math.min(r.left, window.innerWidth - 340));
    var y = r.bottom + 8;
    if (y + p.offsetHeight > window.innerHeight - 8) y = Math.max(8, r.top - p.offsetHeight - 8);
    p.style.left = x + "px";
    p.style.top = y + "px";
  }
  function show(a, id) {
    var my = ++reqId;
    var go = function (d) { if (my !== reqId) return; fill(d); position(a); };
    if (cache[id]) { go(cache[id]); return; }
    fetch("/api/entities/" + id + "/preview", { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("nf"); return r.json(); })
      .then(function (d) { cache[id] = d; go(d); })
      .catch(function () { /* secrets/missing: no card */ });
  }

  document.addEventListener("mouseover", function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href^="/entities/"]') : null;
    if (!a) return;
    // moving between child elements of the same link is not a new hover
    if (e.relatedTarget && a.contains(e.relatedTarget)) return;
    var id = entityIdFrom(a);
    if (!id) return;
    if (timer) clearTimeout(timer);
    timer = setTimeout(function () { show(a, id); }, 300);
  });
  document.addEventListener("mouseout", function (e) {
    var a = e.target && e.target.closest ? e.target.closest('a[href^="/entities/"]') : null;
    // hide only when the pointer actually leaves the anchor (relatedTarget
    // null = left the window → hide too)
    if (a && !(e.relatedTarget && a.contains(e.relatedTarget))) hide();
  });
  // any click changes context (peek navigation, panel buttons, link follows)
  // — cancel the pending intent and the visible card
  document.addEventListener("click", hide, true);
  document.addEventListener("scroll", hide, true);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") hide(); });
})();
