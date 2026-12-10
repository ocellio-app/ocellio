// ocellio — graph view, module 5/9: selection mode and the sidebar panel.
// Graph v3 (Spec §5.6, a47): a click selects a node — its stroke turns
// --fg 3.5px, neighbours stay at 100 %, the rest steps back (nodes 18 %,
// edges 12 %, hulls without a member in the selection 25 %), the node's
// edges turn --fg 2.5px with their relation as a pill in the middle. The
// sidebar swaps "Was sich bewegt hat" for the node panel. A second click on
// the node, × or Esc lift the selection. Only what is on screen counts
// (stage, filters, layers — G.neighborsOf).
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;

  function el(tag, cls) {
    var e = document.createElementNS(G.SVG_NS, tag);
    if (cls) e.setAttribute("class", cls);
    return e;
  }

  function clearPills() {
    var view = S.view;
    if (!view) return;
    view.pills.forEach(function (p) { p.g.remove(); });
    view.pills = [];
  }

  function clearHighlight() {
    var view = S.view;
    if (!view) return;
    view.nodeEls.forEach(function (g) { g.classList.remove("is-dim", "is-sel"); });
    view.labelEls.forEach(function (l) { if (l) l.classList.remove("is-sel"); });
    view.lineEls.forEach(function (l) { l.classList.remove("is-dim", "is-hot"); });
    view.hulls.forEach(function (h) { G.dimHull(h, false); });
    clearPills();
    view.svgEl.classList.remove("has-selection");
  }

  function addPill(link) {
    var view = S.view;
    var g = el("g", "g-pill");
    g.setAttribute("pointer-events", "none");
    var rect = el("rect", "g-pill-r");
    var text = el("text", "g-pill-t");
    text.setAttribute("text-anchor", "middle");
    text.setAttribute("dominant-baseline", "central");
    text.textContent = link.relation;
    g.appendChild(rect); g.appendChild(text);
    view.pillGroup.appendChild(g);
    var w = (text.getComputedTextLength ? text.getComputedTextLength() : link.relation.length * 5) + 10;
    rect.setAttribute("x", (-w / 2).toFixed(1));
    rect.setAttribute("y", "-7");
    rect.setAttribute("width", w.toFixed(1));
    rect.setAttribute("height", "14");
    rect.setAttribute("rx", "4");
    view.pills.push({ link: link, g: g, w: w });
  }

  function highlightNeighbors(id) {
    var view = S.view;
    if (!view) return;
    clearPills();
    var keep = {}; keep[id] = true;
    G.neighborsOf(id).forEach(function (r) { keep[r.peer] = true; });
    view.svgEl.classList.add("has-selection");
    view.nodeEls.forEach(function (g, i) {
      g.classList.toggle("is-dim", !keep[view.nodes[i].id]);
      g.classList.toggle("is-sel", view.nodes[i].id === id);
      if (view.labelEls[i]) view.labelEls[i].classList.toggle("is-sel", view.nodes[i].id === id);
    });
    view.lineEls.forEach(function (line, i) {
      var ends = G.linkEnds(view.links[i]);
      var hot = view.linkOn[i] && (ends[0] === id || ends[1] === id);
      line.classList.toggle("is-hot", hot);
      line.classList.toggle("is-dim", !hot);
      if (hot) addPill(view.links[i]);
    });
    view.hulls.forEach(function (h) {
      G.dimHull(h, !h.members.some(function (i) { return keep[view.nodes[i].id]; }));
    });
    G.drawPositions();
  }

  function pushTrail(n) {
    var idx = -1;
    for (var i = 0; i < S.trail.length; i++) { if (S.trail[i].id === n.id) { idx = i; break; } }
    if (idx >= 0) S.trail = S.trail.slice(0, idx);   // jumping back truncates forward history
    S.trail.push({ id: n.id, title: n.title });
    if (S.trail.length > 8) S.trail = S.trail.slice(S.trail.length - 8);
  }

  function selectPeer(id) {
    var pn = G.nodeById(id);
    var i = pn ? S.view.nodes.indexOf(pn) : -1;
    if (pn && S.view.nodeOn[i]) openPanel(pn);   // on screen: select + camera follows
    else G.refocusTo(id);                        // elsewhere: load its ego graph
  }

  function renderTrail() {
    var box = document.getElementById("graph-panel-trail");
    if (!box) return;
    while (box.firstChild) box.removeChild(box.firstChild);
    if (S.trail.length < 2) return;
    S.trail.forEach(function (t, i) {
      if (i > 0) {
        var sep = document.createElement("span");
        sep.className = "graph-trail-sep";
        sep.textContent = "›";
        box.appendChild(sep);
      }
      var chip = document.createElement("button");
      chip.type = "button";
      chip.className = "graph-trail-chip";
      chip.textContent = ocellio.clip(t.title, 19);
      chip.title = t.title;
      if (i === S.trail.length - 1) chip.setAttribute("aria-current", "true");
      (function (id) { chip.addEventListener("click", function () { selectPeer(id); }); })(t.id);
      box.appendChild(chip);
    });
  }

  // Review a47: the camera frames the selection with its near neighbours
  // (within NEAR layout units — a cross edge to a far project would shrink
  // the frame to nothing) at a zoom where labels and pills have room
  // (0.9 … 1.4); far neighbours are reached over the panel.
  var NEAR = 240;
  function centerOn(node) {
    var view = S.view;
    if (!view || !view.zoom || typeof node.x !== "number") return;
    var x0 = node.x, x1 = node.x, y0 = node.y, y1 = node.y;
    G.neighborsOf(node.id).forEach(function (r) {
      var p = G.nodeById(r.peer);
      if (!p || Math.hypot(p.x - node.x, p.y - node.y) > NEAR) return;
      x0 = Math.min(x0, p.x); x1 = Math.max(x1, p.x);
      y0 = Math.min(y0, p.y); y1 = Math.max(y1, p.y);
    });
    var pad = 90;          // room for the labels around the frame (screen px)
    var fit = Math.min((view.W - 2 * pad) / Math.max(x1 - x0, 1),
                       (view.H - 2 * pad) / Math.max(y1 - y0, 1));
    var k = Math.max(0.9, Math.min(1.4, fit));
    var cx = (x0 + x1) / 2, cy = (y0 + y1) / 2;
    var t = d3.zoomIdentity.translate(view.W / 2 - k * cx, view.H / 2 - k * cy).scale(k);
    d3.select(view.svgEl).transition().duration(G.REDUCED ? 0 : 400).call(view.zoom.transform, t);
  }

  function kindBadge(kind, cls) {
    var b = document.createElement("span");
    // kind colour via class k-{slug} → --kc (graph.css, Plan A1); kinds
    // outside the palette keep the grey fallback
    b.className = cls + (G.TYPE_COLORS[kind] ? " k-" + kind : "");
    b.setAttribute("aria-hidden", "true");
    b.textContent = G.TYPE_INITIALS[kind] || "?";
    return b;
  }

  function projectTag(pid, pjIdx) {
    var span = document.createElement("span");
    if (!pid) return span;
    span.className = "gp-pj pjb-" + (pjIdx === null || pjIdx === undefined ? 0 : pjIdx);
    var dot = document.createElement("span");
    dot.className = "gp-pj-dot";
    dot.setAttribute("aria-hidden", "true");
    var t = document.createElement("span");
    t.textContent = G.projectTitle(pid);
    t.title = t.textContent;
    span.appendChild(dot); span.appendChild(t);
    return span;
  }

  function setSideState(selected) {
    var feed = document.getElementById("graph-feed");
    var panel = document.getElementById("graph-panel");
    if (feed) feed.hidden = selected;
    if (panel) panel.hidden = !selected;
  }

  function closePanel() {
    setSideState(false);
    if (S.selectedId) { S.selectedId = null; clearHighlight(); }
  }

  function connRow(r) {
    var peer = G.nodeById(r.peer);
    var row = document.createElement("button");
    row.type = "button";
    row.className = "gp-row";
    row.appendChild(kindBadge(peer.kind, "g-kb g-kb-22"));
    var body = document.createElement("span");
    body.className = "gp-row-body";
    var t = document.createElement("span");
    t.className = "gp-row-title";
    t.textContent = peer.title || "(" + (peer.kind || "node") + ")";
    t.title = t.textContent;
    var rel = document.createElement("span");
    rel.className = "gp-row-rel";
    var relText = document.createElement("span");
    relText.className = "rel-label";
    relText.textContent = (r.dir === "out" ? "→ " : "← ") + r.relation;
    rel.appendChild(relText);
    if (r.link.cross === true) {
      var x = document.createElement("span");
      x.className = "gp-cross pjb-" + (peer.pj_idx === null || peer.pj_idx === undefined ? 0 : peer.pj_idx);
      x.textContent = "⇄ " + G.projectTitle(peer.project_id);
      rel.appendChild(document.createTextNode(" · "));
      rel.appendChild(x);
    }
    body.appendChild(t); body.appendChild(rel);
    row.appendChild(body);
    row.addEventListener("click", function () { selectPeer(peer.id); });
    return row;
  }

  function openPanel(n) {
    if (!document.getElementById("graph-panel")) return;
    S.selectedId = n.id;
    centerOn(n);
    pushTrail(n);
    renderTrail();
    renderPanel(n);
  }

  // Re-draw the selection for what is on screen now (stage/filter change).
  function openPanelRefresh() {
    var n = S.selectedId && G.nodeById(S.selectedId);
    if (n) renderPanel(n);
  }

  function renderPanel(n) {
    highlightNeighbors(n.id);
    var badge = document.getElementById("graph-panel-badge");
    var fresh = kindBadge(n.kind, "g-kb");
    fresh.id = "graph-panel-badge";
    badge.replaceWith(fresh);
    document.getElementById("graph-panel-kind").textContent = n.kind || "node";
    var pj = document.getElementById("graph-panel-project");
    var tag = projectTag(n.project_id, n.pj_idx);
    tag.id = "graph-panel-project";
    tag.classList.add("gp-project");
    pj.replaceWith(tag);
    document.getElementById("graph-panel-title").textContent = n.title;

    var rows = G.neighborsOf(n.id);
    var cross = rows.filter(function (r) { return r.link.cross === true; }).length;
    var when = n.is_new === true ? ocellio.t("new since you")
      : (n.created_label ? ocellio.t("created %(when)s", { when: n.created_label }) : "");
    var meta = ocellio.tn("%(num)s connection", "%(num)s connections", rows.length)
      + " · " + ocellio.t("%(n)s to other projects", { n: cross }) + (when ? " · " + when : "");
    document.getElementById("graph-panel-meta").textContent = meta;
    document.getElementById("graph-panel-open").href = G.entityHref(n);
    var focusBtn = document.getElementById("graph-panel-focus");
    var focused = S.focusId === n.id;
    focusBtn.setAttribute("aria-pressed", String(focused));
    focusBtn.textContent = ocellio.t("Neighborhood only") + (focused ? " ✓" : "");

    var list = document.getElementById("graph-panel-neighbors");
    while (list.firstChild) list.removeChild(list.firstChild);
    rows.sort(function (a, b) {
      return a.relation.localeCompare(b.relation) || a.dir.localeCompare(b.dir);
    });
    rows.forEach(function (r) { if (G.nodeById(r.peer)) list.appendChild(connRow(r)); });
    if (!rows.length) {
      var empty = document.createElement("p");
      empty.className = "gp-empty";
      empty.textContent = ocellio.t("No visible connections at this point in time.");
      list.appendChild(empty);
    }
    setSideState(true);
  }

  function setupPanel() {
    var closeBtn = document.getElementById("graph-panel-close");
    if (closeBtn) closeBtn.addEventListener("click", closePanel);
    var focusBtn = document.getElementById("graph-panel-focus");
    if (focusBtn) focusBtn.addEventListener("click", function () {
      if (!S.selectedId) return;
      var id = S.selectedId;
      S.pendingSelectId = id;                       // keep the panel after the reload
      G.refocusTo(S.focusId === id ? "" : id);      // toggle: neighbourhood ↔ full graph
    });
    // Capture phase: runs before cmdk.js/peek.js close their overlay on the
    // same Escape, so an open overlay shields the selection (a46 finding).
    document.addEventListener("keydown", function (e) {
      if (e.key !== "Escape") return;
      var cmdk = document.getElementById("cmdk");
      var peekEl = document.getElementById("peek");
      if ((cmdk && !cmdk.hidden) || (peekEl && !peekEl.hidden)) return;
      closePanel();
    }, true);
    // as_of form: intercept the GET submit so ego focus/depth and client
    // filter state survive a date pick; prefill from the URL param
    var asofForm = document.querySelector(".asof-form");
    var asofInput = asofForm && asofForm.querySelector('input[name="as_of"]');
    if (asofInput && S.asOf) asofInput.value = S.asOf.slice(0, 10);
    if (asofForm) asofForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      G.stopPlay();
      S.asOf = asofInput ? asofInput.value : "";
      G.refocusTo(S.focusId);
    });
  }

  G.highlightNeighbors = highlightNeighbors;
  G.clearHighlight = clearHighlight;
  G.closePanel = closePanel;
  G.openPanel = openPanel;
  G.openPanelRefresh = openPanelRefresh;
  G.selectPeer = selectPeer;
  G.setupPanel = setupPanel;
})();
