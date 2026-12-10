// ocellio — graph view, module 4/9: D3 force layout, nodes, edges, tooltips.
// renderGraph() rebuilds the SVG from G.state.graphData and publishes the
// drawn elements as G.state.view; everything else only restyles them via
// classes (graph.css) or toggles their display.
// Graph v3 (Spec §5.6, a47): layers hulls → edges → nodes → node labels →
// hull captions → relation pills (review a47: text above the nodes, placed
// by graph-labels.js).
// Node radius: project 17 · normal 9 + min(degree, 6) · 1.2 · quiet 5.
// Normal nodes are white with the kind colour as stroke and initial, project
// nodes filled in their project colour, nodes new since the visit marker in
// --accent with a glow and a pulsing ring (none under reduced motion).
// Edges: normal, new (--accent) or cross (dashed, colour of the TARGET
// project, animated). Colours of state live in graph.css, never inline.
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;

  function el(tag, cls) {
    var e = document.createElementNS(G.SVG_NS, tag);
    if (cls) e.setAttribute("class", cls);
    return e;
  }

  function setTooltip(tip, parts) {
    while (tip.firstChild) tip.removeChild(tip.firstChild);
    parts.forEach(function (p) {
      var d = document.createElement("div");
      if (p.cls) d.className = p.cls;
      d.textContent = p.text;
      tip.appendChild(d);
    });
  }

  function positionTooltip(evt, tip, container) {
    var rect = container.getBoundingClientRect();
    var x = evt.clientX - rect.left + 14;
    var y = evt.clientY - rect.top + 14;
    var tipW = tip.offsetWidth, tipH = tip.offsetHeight;
    if (x + tipW > rect.width) x = evt.clientX - rect.left - tipW - 14;
    if (y + tipH > rect.height) y = evt.clientY - rect.top - tipH - 14;
    tip.style.left = x + "px";
    tip.style.top = y + "px";
  }

  function nodeRadius(n) {
    if (n.kind === "project") return 17;
    if (n.quiet === true) return 5;
    return 9 + Math.min(n.edge_count || 0, 6) * 1.2;
  }

  function kanten(k) { return ocellio.tn("%(num)s edge", "%(num)s edges", k); }

  function shortTitle(t) {
    t = t || "";
    return ocellio.clip(t, 28);
  }

  function glowDefs(svgEl) {
    var defs = el("defs");
    var grad = el("radialGradient");
    grad.setAttribute("id", "g-glow");
    var s0 = el("stop", "g-glow-0"); s0.setAttribute("offset", "0");
    var s1 = el("stop", "g-glow-1"); s1.setAttribute("offset", "1");
    grad.appendChild(s0); grad.appendChild(s1);
    defs.appendChild(grad);
    svgEl.appendChild(defs);
  }

  function edgeClass(e, byId) {
    if (e.cross === true) {
      var tgt = byId[e.target.id || e.target];
      var idx = tgt && tgt.pj_idx !== null && tgt.pj_idx !== undefined ? tgt.pj_idx : 0;
      return "g-edge is-cross pjb-" + idx;
    }
    return "g-edge" + (e.is_new === true ? " is-new" : "");
  }

  function edgeTip(e, byId) {
    var parts = [{ text: e.relation, cls: "graph-tip-strong graph-tip-rel" }];
    var sub = [];
    if (e.cross === true) {
      var tgt = byId[e.target.id || e.target];
      sub.push("⇄ " + (G.projectTitle(tgt && tgt.project_id) || ocellio.t("another project")));
    }
    if (e.is_new === true) sub.push(ocellio.t("new since you"));
    if (e.valid_to) sub.push(ocellio.t("ended"));
    if (sub.length) parts.push({ text: sub.join(" · "), cls: "graph-tip-sub" });
    return parts;
  }

  function buildNode(n, r, isFocus) {
    var cls = "gn";
    if (n.kind === "project") cls += " is-project pjb-" + (n.pj_idx === null || n.pj_idx === undefined ? 0 : n.pj_idx);
    if (n.is_new === true) cls += " is-new";
    if (n.quiet === true && n.kind !== "project") cls += " is-quiet";
    if (isFocus) cls += " is-focus";
    var g = el("g", cls);
    g.setAttribute("data-id", n.id);
    var color = G.TYPE_COLORS[n.kind] || G.FALLBACK_COLOR;
    if (n.is_new === true) {
      var glow = el("circle", "gn-glow");
      glow.setAttribute("r", String(r + 16));
      glow.setAttribute("fill", "url(#g-glow)");
      glow.setAttribute("pointer-events", "none");
      g.appendChild(glow);
      var ring = el("circle", "gn-ring");
      ring.setAttribute("r", String(r));
      ring.setAttribute("pointer-events", "none");
      g.appendChild(ring);
    }
    if (isFocus) {
      var halo = el("circle", "gn-halo");
      halo.setAttribute("r", String(r + 6));
      halo.setAttribute("stroke", color);
      halo.setAttribute("pointer-events", "none");
      g.appendChild(halo);
    }
    var circle = el("circle", "gn-c");
    circle.setAttribute("r", String(r));
    circle.setAttribute("stroke", color);
    g.appendChild(circle);
    if (n.quiet !== true || n.kind === "project") {
      var initial = el("text", "gn-i");
      initial.setAttribute("text-anchor", "middle");
      initial.setAttribute("dominant-baseline", "central");
      initial.setAttribute("color", color);      // graph.css darkens it (contrast)
      initial.setAttribute("pointer-events", "none");
      initial.textContent = G.TYPE_INITIALS[n.kind] || "?";
      g.appendChild(initial);
    }
    return g;
  }

  // Labels: not for project nodes (their hull carries the title) and not
  // for quiet nodes (Spec §5.6). They live in their own layer above the
  // nodes (review a47: inside the node group every later node painted over
  // them); drawPositions places them under their node.
  function buildLabel(n) {
    if (n.kind === "project" || n.quiet === true) return null;
    var label = el("text", "graph-node-label gn-l");
    label.setAttribute("text-anchor", "middle");
    label.setAttribute("pointer-events", "none");
    label.setAttribute("data-for", n.id);
    label.textContent = shortTitle(n.title);
    return label;
  }

  // Nothing to draw: name the active view filters and offer the way back to
  // the whole graph (review a47 — a re-root on a node that is gone left an
  // empty canvas whose only way back sat in the folded filter).
  function emptyState(container) {
    var why = [];
    if (S.focusId) why.push(ocellio.t("neighborhood of a node"));
    if (S.currentContext) why.push(ocellio.t("context “%(name)s”", { name: S.currentContext }));
    if (S.asOf) why.push(ocellio.t("fixed date"));
    var box = document.createElement("div");
    box.className = "graph-msg graph-msg-center" + (why.length ? " graph-empty" : "");
    var p = document.createElement("p");
    p.textContent = why.length
      ? ocellio.t("No entities in this view (%(why)s).", { why: why.join(" · ") })
      : ocellio.t("No entities in the graph.");
    box.appendChild(p);
    if (why.length) {
      var reset = document.createElement("button");
      reset.type = "button";
      reset.className = "graph-empty-reset";
      reset.textContent = "← " + ocellio.t("whole graph");
      reset.addEventListener("click", function () {
        S.currentContext = "";
        var csel = document.getElementById("graph-context-filter");
        if (csel) csel.value = "";
        S.asOf = "";
        var input = document.querySelector('.asof-form input[name="as_of"]');
        if (input) input.value = "";
        S.pendingSelectId = null;
        G.refocusTo("");
      });
      box.appendChild(reset);
    }
    container.appendChild(box);
  }

  function renderGraph(container, svgEl, tooltip) {
    if (S.sim) { S.sim.stop(); S.sim = null; }
    G.clearGraphMsgs(container);  // stale overlays would block pointer events
    while (svgEl.firstChild) svgEl.removeChild(svgEl.firstChild);

    var W = container.clientWidth || 800;
    var H = container.clientHeight || 600;
    svgEl.setAttribute("viewBox", "0 0 " + W + " " + H);

    var nodes = S.graphData.nodes.map(function (n) { return Object.assign({}, n); });
    var links = S.graphData.edges.map(function (e) { return Object.assign({}, e); });

    if (nodes.length === 0) {
      emptyState(container);
      S.view = null;
      G.updateStand();
      return;
    }

    glowDefs(svgEl);
    var rootG = el("g");
    rootG.setAttribute("id", "graph-root");
    svgEl.appendChild(rootG);

    var byId = {};
    nodes.forEach(function (n) { byId[n.id] = n; });
    var radius = nodes.map(nodeRadius);
    nodes.forEach(function (n, i) { n._r = radius[i]; });


    // Ego mode: pin the focus node to the centre for the settle phase so the
    // neighbourhood organises around it, then release it for dragging.
    var focusNode = null;
    if (S.focusId) {
      nodes.forEach(function (n) {
        if (n.id === S.focusId) { focusNode = n; n.fx = W / 2; n.fy = H / 2; }
      });
    }

    var centers = G.hullCenters(nodes, W, H);
    // Only the edges of "now" pull: ended edges (time travel) would drag
    // nodes towards connections that no longer exist. Cross edges barely
    // pull, so the project clusters stay apart.
    var pull = links.filter(function (e) { return !e.valid_to || S.asOf; });
    S.sim = d3.forceSimulation(nodes)
      .force("link", d3.forceLink(pull).id(function (d) { return d.id; })
        .distance(36).strength(function (e) {
          return G.clusterOf(e.source) === G.clusterOf(e.target) ? 0.3 : 0.01;
        }))
      .force("charge", d3.forceManyBody().strength(-80).distanceMax(180))
      .force("collide", d3.forceCollide().radius(function (d, i) { return radius[i] + 12; }));
    G.clusterForces(S.sim, centers);
    // ended edges still need node objects as ends for drawing
    links.forEach(function (e) {
      if (typeof e.source !== "object") e.source = byId[e.source];
      if (typeof e.target !== "object") e.target = byId[e.target];
    });

    var built = G.buildHulls(rootG, nodes);
    var hulls = built.hulls;

    var edgeGroup = el("g", "g-edges");
    var lineEls = links.map(function (e) {
      var line = el("line", edgeClass(e, byId));
      line.addEventListener("mouseenter", function (evt) {
        setTooltip(tooltip, edgeTip(e, byId));
        tooltip.style.display = "block";
        positionTooltip(evt, tooltip, container);
      });
      line.addEventListener("mousemove", function (evt) { positionTooltip(evt, tooltip, container); });
      line.addEventListener("mouseleave", function () { tooltip.style.display = "none"; });
      edgeGroup.appendChild(line);
      return line;
    });
    rootG.appendChild(edgeGroup);

    var pillGroup = el("g", "g-pills");
    var labelGroup = el("g", "g-labels");

    var nodeGroup = el("g", "g-nodes");
    var drag = d3.drag()
      .on("start", function (event, d) { if (!event.active) S.sim.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
      .on("drag", function (event, d) { d.fx = event.x; d.fy = event.y; })
      .on("end", function (event, d) { if (!event.active) S.sim.alphaTarget(0); d.fx = null; d.fy = null; });

    var labelEls = nodes.map(function (n) {
      var label = buildLabel(n);
      if (label) labelGroup.appendChild(label);
      return label;
    });
    var nodeEls = nodes.map(function (n, i) {
      var isFocus = !!S.focusId && n.id === S.focusId;
      var g = buildNode(n, radius[i], isFocus);
      // Immediate click: select (panel + dimming). Shift-click: re-centre the
      // ego graph here. Double-click: open detail.
      g.addEventListener("click", function (evt) {
        evt.stopPropagation();
        if (evt.shiftKey) { G.refocusTo(n.id); return; }
        if (S.selectedId === n.id) { G.closePanel(); return; }
        G.openPanel(n);
      });
      g.addEventListener("dblclick", function () {
        window.location.href = G.entityHref(n);
      });
      g.addEventListener("mouseenter", function (evt) {
        var parts = [
          { text: n.title, cls: "graph-tip-strong" },
          { text: (n.kind || "node") + " · " + n.context, cls: "graph-tip-sub" },
        ];
        var line = typeof n.edge_count === "number" ? kanten(n.edge_count) : "";
        if (n.is_new === true) line += (line ? " · " : "") + ocellio.t("new since you");
        if (line) parts.push({ text: line, cls: "graph-tip-sub-mt" });
        setTooltip(tooltip, parts);
        tooltip.style.display = "block";
        positionTooltip(evt, tooltip, container);
        if (labelEls[i]) labelEls[i].classList.add("is-hover");   // shows a decluttered label
      });
      g.addEventListener("mousemove", function (evt) { positionTooltip(evt, tooltip, container); });
      g.addEventListener("mouseleave", function () {
        tooltip.style.display = "none";
        if (labelEls[i]) labelEls[i].classList.remove("is-hover");
      });
      // the node itself is the drag subject (a47: before, d3.drag dragged a
      // throw-away {x, y} and the node never followed the pointer)
      d3.select(g).datum(n).call(drag);
      nodeGroup.appendChild(g);
      return g;
    });
    rootG.appendChild(nodeGroup);
    rootG.appendChild(labelGroup);
    rootG.appendChild(built.labels);
    rootG.appendChild(pillGroup);

    // Zoom & pan. Reset the zoom state explicitly: svgEl.__zoom survives a
    // re-render, so the first gesture after a refocus would otherwise snap
    // to the previous pan/zoom.
    var zoom = d3.zoom().scaleExtent([0.2, 3]).on("zoom", function (event) {
      rootG.setAttribute("transform", event.transform.toString());
      zoomLabels(event.transform.k);
    });
    d3.select(svgEl).call(zoom).call(zoom.transform, d3.zoomIdentity);

    S.view = { nodes: nodes, links: links, nodeEls: nodeEls, lineEls: lineEls,
               labelEls: labelEls, radius: radius, hulls: hulls, pills: [], pillGroup: pillGroup,
               byId: byId, zoom: zoom, svgEl: svgEl, W: W, H: H,
               nodeOn: nodes.map(function () { return true; }),
               linkOn: links.map(function () { return true; }) };
    G.measureLabels(S.view);

    // Settle before the first paint (deterministic, no flying start), then
    // fit the drawing into the canvas. The simulation stays stopped until a
    // drag heats it up again; the ego focus is pinned only while settling.
    S.sim.stop();
    var ticks = settleTicks(nodes.length);
    S.sim.alphaDecay(1 - Math.pow(S.sim.alphaMin(), 1 / ticks));
    for (var t = 0; t < ticks; t++) S.sim.tick();
    if (focusNode) { focusNode.fx = null; focusNode.fy = null; }
    S.sim.on("tick", function () { drawPositions(); });
    drawPositions();
    fitView();
  }

  // Settling blocks the main thread before the first paint, and a tick costs
  // O(n log n): d3's default 300 ticks took 0.3 s at 350 nodes, 1.1 s at
  // 1000 and 2.5 s at 2000 (the /api/graph default limit; review a47). Up to
  // 350 nodes (the demo seed) the default stays; above, the budget shrinks
  // with n (down to 60 ticks) and alphaDecay follows, so the layout still
  // cools down completely — coarser steps, not a half-settled graph.
  function settleTicks(n) {
    if (n <= 350) return 300;
    return Math.max(60, Math.round(300 * 350 / n));
  }

  // Extent of the drawing: nodes, hull circles and — for a zoom k — the hull
  // captions at the text size of that zoom (they keep their screen size).
  function bounds(view, k) {
    var b = { x0: Infinity, y0: Infinity, x1: -Infinity, y1: -Infinity };
    function grow(x0, y0, x1, y1) {
      b.x0 = Math.min(b.x0, x0); b.y0 = Math.min(b.y0, y0);
      b.x1 = Math.max(b.x1, x1); b.y1 = Math.max(b.y1, y1);
    }
    view.nodes.forEach(function (n, i) {
      if (!view.nodeOn[i]) return;
      var r = n._r + 14;
      grow(n.x - r, n.y - r, n.x + r, n.y + r);
    });
    view.hulls.forEach(function (h) {
      if (h.geo && h.circle) grow(h.geo.x - h.geo.r, h.geo.y - h.geo.r, h.geo.x + h.geo.r, h.geo.y + h.geo.r);
    });
    if (k !== null && S.layers.hulls) {
      var keep = S.gzi;
      S.gzi = 1 / Math.max(0.3, Math.min(k, 1));
      G.placeTitles(view.hulls);
      view.hulls.forEach(function (h) { if (h.box) grow(h.box.x0, h.box.y0, h.box.x1, h.box.y1); });
      S.gzi = keep;
    }
    return b;
  }

  // Zoom so every node, hull and caption fits the canvas (never above
  // 1.2×). The captions grow in layout units as the zoom shrinks, so the
  // fit runs three times.
  function fitView() {
    var view = S.view;
    if (!view || !view.nodes.length) return;
    var pad = 24, k = null, b;
    for (var pass = 0; pass < 3; pass++) {
      b = bounds(view, k);
      if (!isFinite(b.x0)) return;
      k = Math.min(1.2, (view.W - 2 * pad) / (b.x1 - b.x0), (view.H - 2 * pad) / (b.y1 - b.y0));
    }
    var tx = view.W / 2 - k * (b.x0 + b.x1) / 2, ty = view.H / 2 - k * (b.y0 + b.y1) / 2;
    view.fit = d3.zoomIdentity.translate(tx, ty).scale(k);
    d3.select(view.svgEl).call(view.zoom.transform, view.fit);
  }

  // Zoomed out, text keeps its screen size (Spec sizes: labels 10.5px, hull
  // titles 13px, pills 8.5px) via --gzi = 1 / zoom, down to zoom 0.3; below
  // it shrinks with the graph. Zoomed in, text grows with the graph. Which
  // labels show is graph-labels.js's call (declutter, from drawPositions).
  function zoomLabels(k) {
    var view = S.view;
    S.zoomK = k;
    S.gzi = 1 / Math.max(0.3, Math.min(k, 1));
    var svgEl = document.getElementById("graph-svg");
    if (svgEl) svgEl.style.setProperty("--gzi", S.gzi.toFixed(3));
    if (!view) return;
    drawPositions();
  }

  // Lines run from rim to rim; pills sit on the middle of their edge.
  function drawPositions() {
    var view = S.view;
    if (!view) return;
    view.lineEls.forEach(function (line, i) {
      var d = view.links[i];
      var s = d.source, t = d.target;
      var dx = t.x - s.x, dy = t.y - s.y;
      var dist = Math.sqrt(dx * dx + dy * dy) || 1;
      var rs = s._r || 9, rt = t._r || 9;
      if (dist < rs + rt + 2) {
        line.setAttribute("x1", s.x); line.setAttribute("y1", s.y);
        line.setAttribute("x2", s.x); line.setAttribute("y2", s.y);
        return;
      }
      var ux = dx / dist, uy = dy / dist;
      line.setAttribute("x1", s.x + ux * rs);
      line.setAttribute("y1", s.y + uy * rs);
      line.setAttribute("x2", t.x - ux * rt);
      line.setAttribute("y2", t.y - uy * rt);
    });
    view.pills.forEach(function (p) {
      var s = p.link.source, t = p.link.target;
      p.g.setAttribute("transform", "translate(" + ((s.x + t.x) / 2).toFixed(1) + ","
        + ((s.y + t.y) / 2).toFixed(1) + ") scale(" + S.gzi.toFixed(3) + ")");
    });
    view.nodeEls.forEach(function (g, i) {
      var n = view.nodes[i], label = view.labelEls[i];
      g.setAttribute("transform", "translate(" + n.x + "," + n.y + ")");
      if (label) {
        label.setAttribute("x", n.x.toFixed(1));
        label.setAttribute("y", (n.y + view.radius[i] + 12 * S.gzi).toFixed(1));
      }
    });
    G.updateHulls();
    G.declutter();
  }

  G.nodeRadius = nodeRadius;
  G.renderGraph = renderGraph;
  G.drawPositions = drawPositions;
  G.fitView = fitView;
})();
