// ocellio — Puls v3 feed expanders (a41, plan B10). The rows are
// <details class="feed-x"> and work without JS (entries without neighbours).
// This script enriches them: on first expansion it loads, per entry, the
// neighbours from ego mode (/api/graph?focus=<id>&depth=1&limit=12) and
// shows at most four as chips — cross neighbours with „⇄ Projekt". Cross per
// ADR N5 (project sets disjoint) is decided by the server: ego mode sets
// cross_to_focus per node. A neighbour's display project is not suitable for this
// — a neighbour in several projects shows only one of them.
// „Peek ▸" opens the existing peek panel (peek.js reacts to shift-click).
// Knowledge v3 (a45) uses the same neighbours in the hit expanders
// (<details class="wx-hit"> in #wx-hits).
// Strict CSP: createElement + textContent, no HTML string, no inline style.
// pulse.js remains the triage's proposal undo and has nothing to do with the Puls.
(function () {
  "use strict";
  // Filter dropdowns of the header row (<details class="pv-dd">): at most one
  // open; a click elsewhere or Escape closes. Without JS they remain simple
  // expanders with links.
  function closeDropdowns(except) {
    document.querySelectorAll(".pv-dd[open]").forEach(function (d) {
      if (d !== except) d.open = false;
    });
  }
  document.addEventListener("toggle", function (e) {
    var d = e.target;
    if (d.open && d.classList && d.classList.contains("pv-dd")) closeDropdowns(d);
  }, true);
  document.addEventListener("click", function (e) {
    var inside = e.target.closest ? e.target.closest(".pv-dd") : null;
    closeDropdowns(inside);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") closeDropdowns(null);
  });

  var roots = ["verlauf", "wx-hits"].map(function (rid) {
    return document.getElementById(rid);
  }).filter(Boolean);
  if (!roots.length) return;
  var MAX_CHIPS = 4;
  var SKELETONS = 3;

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  function chip(edge, peer, cross, projectTitle) {
    var c = el("span", "nb-chip");
    c.appendChild(el("span", "rel-label", edge.relation));
    var a = el("a", null, peer.title);
    a.href = "/entities/" + peer.id;
    a.title = peer.title;   // the chip truncates long titles (ellipsis)
    c.appendChild(a);
    if (cross) {
      c.appendChild(el("span", "xbadge pjb-" + peer.pj_idx, "⇄ " + projectTitle));
    }
    return c;
  }

  function neighbours(id, data) {
    var nodes = {};
    (data.nodes || []).forEach(function (n) { nodes[n.id] = n; });
    var titles = {};
    ((data.meta && data.meta.projects) || []).forEach(function (p) { titles[p.id] = p.title; });
    var out = [];
    (data.edges || []).forEach(function (e) {
      var other = e.source === id ? e.target : (e.target === id ? e.source : null);
      var peer = other && nodes[other];
      if (!peer) return;
      // The part_of edge to the own project is structure, not neighbourhood.
      if (e.relation === "part_of" && peer.kind === "project") return;
      var cross = peer.cross_to_focus === true;
      out.push({ edge: e, peer: peer, cross: cross, project: titles[peer.project_id] || "" });
    });
    // Cross neighbours first: they are the „important" connections (spec §1).
    out.sort(function (a, b) { return (b.cross ? 1 : 0) - (a.cross ? 1 : 0); });
    return out.slice(0, MAX_CHIPS);
  }

  function load(box) {
    box.setAttribute("data-nb-state", "loading");
    var id = box.getAttribute("data-nb-for");
    for (var i = 0; i < SKELETONS; i++) box.appendChild(el("span", "nb-skel"));
    fetch("/api/graph?focus=" + encodeURIComponent(id) + "&depth=1&limit=12",
          { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) {
        clear(box);
        neighbours(id, data).forEach(function (n) {
          box.appendChild(chip(n.edge, n.peer, n.cross, n.project));
        });
        box.setAttribute("data-nb-state", "done");
      })
      .catch(function (err) {
        // No error text in the UI (spec §6), but do not swallow it silently either.
        clear(box);
        box.setAttribute("data-nb-state", "error");
        console.warn("feedx: neighbors of " + id + " not loaded:", err);
      });
  }

  roots.forEach(function (root) {
    // toggle does not bubble — hence listen on the list in the capture phase.
    root.addEventListener("toggle", function (e) {
      var d = e.target;
      if (!d.open || !d.classList) return;
      if (!d.classList.contains("feed-x") && !d.classList.contains("wx-hit")) return;
      d.querySelectorAll("[data-nb-for]:not([data-nb-state])").forEach(load);
    }, true);

    root.addEventListener("click", function (e) {
      var a = e.target.closest ? e.target.closest("a.fx-peek") : null;
      if (!a || e.shiftKey || e.metaKey || e.ctrlKey || e.altKey) return;
      e.preventDefault();
      a.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, shiftKey: true }));
    });
  });
})();
