// ocellio S4 — ⌘K/Ctrl-K command palette over /api/search. CSP-clean, XSS-safe
// (results built with createElement/textContent, never innerHTML for data).
// UX wave A: on an entity page the empty palette lists the entity's neighbors
// first (read from the connection-row data attributes — zero extra requests);
// typing filters them, then falls back to global search.
// S5-C Task 4: a global search response that has more hits than the palette
// shows (total > 8) gets one extra row appended — "Alle {total} Treffer
// anzeigen →" (or "200+" when the search hit the server-side fuse cap) —
// linking to /entities?q=<urlencoded>. It is pushed into the same `items`
// array as the regular rows, so arrow-key nav and the existing Enter handler
// pick it up with no new keyboard-handling code. Neighbor mode (empty input,
// no fetch) never sees this row — the footer is only ever appended from the
// /api/search response handler below.
(function () {
  "use strict";
  var box = document.getElementById("cmdk");
  if (!box) return;
  var input = document.getElementById("cmdk-input");
  var list = document.getElementById("cmdk-results");
  var items = [], active = -1, reqId = 0, timer = null, neighbors = null;

  // Structural relations outrank reverse references; unknown labels sit in
  // the middle so emergent relations still surface above mentions noise.
  var RANK = ["supersedes", "part_of", "contains", "depends_on", "blocks",
              "derived_from", "triggered_by", "implements", "documents",
              "produces", "consumes"];
  function neighborRank(rel) {
    if (rel === "mentions") return 98;
    var i = RANK.indexOf(rel);
    return i === -1 ? 50 : i;
  }
  function collectNeighbors() {
    if (!document.body.dataset.entityId) return [];
    var seen = {}, out = [];
    document.querySelectorAll(".connection-row[data-peer-id], .trail-row[data-peer-id]").forEach(function (el) {
      var d = el.dataset;
      if (seen[d.peerId]) return;
      seen[d.peerId] = true;
      out.push({ id: d.peerId, title: d.peerTitle || "(untitled)",
                 meta: (d.phrase || d.relation || "") + " · " + (d.peerKind || "node"),
                 rank: neighborRank(d.relation) });
    });
    out.sort(function (a, b) { return a.rank - b.rank || a.title.localeCompare(b.title); });
    return out;
  }

  function isOpen() { return !box.hidden; }
  function open() {
    box.hidden = false; input.value = "";
    reqId++;  // a response still in flight must not overwrite the fresh list
    neighbors = collectNeighbors();
    renderRows(neighbors);
    input.focus();
  }
  function close() {
    box.hidden = true;
    if (timer) clearTimeout(timer);  // no fetch against a hidden palette
  }
  function move(d) {
    if (!items.length) return;
    active = (active + d + items.length) % items.length;
    // classList.toggle (not a className overwrite) so the view-all row keeps
    // its "cmdk-viewall" class once it becomes/leaves the active row.
    items.forEach(function (it, i) { it.el.classList.toggle("active", i === active); });
  }

  function renderRows(rows) {
    list.textContent = ""; items = []; active = -1;
    rows.forEach(function (res) {
      var a = document.createElement("a");
      a.href = "/entities/" + res.id; a.className = "cmdk-row";
      var t = document.createElement("span"); t.className = "cmdk-title";
      t.textContent = res.title || "(untitled)";
      var m = document.createElement("span"); m.className = "cmdk-meta";
      m.textContent = res.meta;
      a.appendChild(t); a.appendChild(m);
      if (res.snippet) {
        var s = document.createElement("span"); s.className = "cmdk-snip";
        s.textContent = res.snippet; a.appendChild(s);
      }
      var li = document.createElement("li"); li.appendChild(a); list.appendChild(li);
      items.push({ href: a.href, el: a });
    });
    if (items.length) move(1);  // highlight first
  }

  // Appended after the (max 8) result rows when the full search found more
  // than the palette shows. `total` is the exact fused-hit count unless
  // `capped` is set (server-side fuse window exhausted at 200), in which
  // case the label reads "200+" instead of a precise number.
  function appendViewAllRow(q, total, capped) {
    var a = document.createElement("a");
    a.href = "/entities?q=" + encodeURIComponent(q);
    a.className = "cmdk-row cmdk-viewall";
    var t = document.createElement("span"); t.className = "cmdk-title";
    t.textContent = ocellio.t("Show all %(n)s results", { n: capped ? "200+" : total }) + " →";
    a.appendChild(t);
    var li = document.createElement("li"); li.appendChild(a); list.appendChild(li);
    items.push({ href: a.href, el: a });
  }

  document.addEventListener("keydown", function (e) {
    if ((e.metaKey || e.ctrlKey) && (e.key === "k" || e.key === "K")) {
      e.preventDefault(); isOpen() ? close() : open(); return;
    }
    if (!isOpen()) return;
    if (e.key === "Escape") close();
    else if (e.key === "ArrowDown") { e.preventDefault(); move(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); move(-1); }
    else if (e.key === "Enter") { e.preventDefault(); if (items[active]) window.location.assign(items[active].href); }
  });
  box.addEventListener("click", function (e) { if (e.target === box) close(); });
  // The header search pill opens the same palette (no duplicate search UI).
  var trigger = document.getElementById("cmdk-trigger");
  if (trigger) trigger.addEventListener("click", function () { open(); });

  input.addEventListener("input", function () {
    var q = input.value.trim();
    if (timer) clearTimeout(timer);
    reqId++;  // invalidate any in-flight /api/search response
    if (!q) { renderRows(neighbors || []); return; }
    var hasNeighbors = neighbors && neighbors.length;
    var ql = q.toLowerCase();
    var pinned = hasNeighbors ? neighbors.filter(function (n) {
      return n.title.toLowerCase().indexOf(ql) !== -1;
    }) : [];
    // immediate feedback from the DOM; the debounced global search below
    // merges in everything else, so neighbor hits never shadow the graph
    renderRows(pinned);
    if (!hasNeighbors || q.length >= 2) {
      timer = setTimeout(function () { run(q, pinned); }, 150);
    }
  });

  function run(q, pinned) {
    pinned = pinned || [];
    var my = ++reqId;
    fetch("/api/search?q=" + encodeURIComponent(q) + "&limit=8", { credentials: "same-origin" })
      .then(function (r) {
        // Task 06aca2a7: a 429 used to read as "no results".
        if (r.status === 429) throw new Error("rate_limited");
        return r.json();
      })
      .then(function (d) {
        if (my !== reqId) return;
        var seen = {};
        pinned.forEach(function (p) { seen[p.id] = true; });
        renderRows(pinned.concat((d.results || []).filter(function (res) {
          return !seen[res.id];
        }).map(function (res) {
          return { id: res.id, title: res.title,
                   meta: (res.kind || "node") + " · " + (res.context || ""),
                   snippet: res.snippet };
        })));
        if (d.total > 8) appendViewAllRow(q, d.total, d.total_capped);
      })
      .catch(function (err) {
        if (my !== reqId) return;
        list.textContent = ""; items = []; active = -1;
        var li = document.createElement("li"); li.className = "cmdk-row";
        li.textContent = err && err.message === "rate_limited"
          ? ocellio.t("Too many searches. Wait a moment and type again.")
          : ocellio.t("Search failed.");
        list.appendChild(li);
      });
  }
})();
