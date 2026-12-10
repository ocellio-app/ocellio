// ocellio — graph view, module 1/9: namespace, shared state, data loading.
// The graph view is split into namespace modules on window.ocellioGraph (a46);
// graph.html loads them in this order:
//   graph-core.js    state, palette, URL params, loadGraph / refocusTo / popstate
//   graph-hulls.js   project hulls: cluster centres + force, hull geometry (a47)
//   graph-labels.js  caption placement and label/pill declutter (review a47)
//   graph-render.js  D3 force layout, nodes/edges, tooltips
//   graph-panel.js   selection mode (dimming, relation labels), sidebar panel, trail
//   graph-legend.js  meta block, context/kind/relation filters, visibility
//   graph-time.js    time travel (14 day stages, Play by click only), layers (a47)
//   graph-feed.js    sidebar "Was sich bewegt hat" (/api/graph/moved, a47)
//   graph.js         init
// Cross-module calls go through the namespace (G.fn()) and are resolved at
// call time, so only this file has to load first. Mutable state lives on
// G.state instead of closure variables. The force layout started as the port
// of plexus v1 GRAPH_SCRIPT (src/ui/pages/graph.ts): D3 over /api/graph,
// external files instead of an inline <script> (strict CSP), vendored d3,
// graph.css classes.
// Graph v3 (Spec §5.6, a47): /api/graph?timeline=1 carries the edges that
// ended in the last 14 days plus the 14 slider stages; the time travel is a
// client-side visibility filter over created_at/valid_from/valid_to, the
// force layout is never re-run for it. A fixed point in time (?as_of=) is
// still a server payload (entity history links, the date form).
(function () {
  "use strict";
  var G = window.ocellioGraph = {};

  // Kind palette from web/kind_palette.py, the one source for the legend and
  // the nodes (a46, audit F064): graph.html renders kind → [initial, hex] into
  // data-kind-palette (strict CSP, no inline script). Kinds outside it keep
  // the graph's own fallback (grey, "?") in graph-render.js.
  G.TYPE_COLORS = {};
  G.TYPE_INITIALS = {};
  var host = document.getElementById("graph-container");
  var palette = JSON.parse((host && host.getAttribute("data-kind-palette")) || "{}");
  Object.keys(palette).forEach(function (kind) {
    G.TYPE_INITIALS[kind] = palette[kind][0];
    G.TYPE_COLORS[kind] = palette[kind][1];
  });
  G.FALLBACK_COLOR = "#888";
  G.SVG_NS = "http://www.w3.org/2000/svg";
  G.NOW_STAGE = 13;                       // slider: 0 = 13 days ago … 13 = now
  G.REDUCED = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);

  var urlParams = new URLSearchParams(window.location.search);
  var S = G.state = {
    sim: null,
    graphData: null,
    currentContext: "",
    view: null,            // {nodes, links, nodeEls, lineEls, labelEls, hulls, zoom, svgEl, W, H}
    selectedId: null,      // panel/highlight target
    trail: [],             // in-memory breadcrumb of recently selected nodes (cap 8)
    focusId: urlParams.get("focus") || "",
    asOf: urlParams.get("as_of") || "",
    egoDepth: (function () {
      var d = parseInt(urlParams.get("depth") || "2", 10);
      return isNaN(d) ? 2 : Math.max(1, Math.min(d, 3));
    })(),
    gzi: 1,                // 1 / zoom (≥ 1): text keeps its screen size zoomed out
    zoomK: 1,              // current zoom (graph-labels.js: which labels want to show)
    stage: G.NOW_STAGE,    // time travel: current slider stage
    pendingStage: null,    // stage to apply after the next load (leaving a fixed as_of)
    playTimer: null,
    layers: { hulls: true, cross: true, quiet: true, labels: true },
    moved: null,           // /api/graph/moved payload (sidebar)
    pendingSelectId: null  // node id to select after the next loadGraph render
  };

  // ISO timestamps (microseconds, "+00:00") → ms; the fraction is cut to ms
  // first so every engine parses the same instant.
  function ms(iso) {
    if (!iso) return null;
    return Date.parse(String(iso).replace(/(\.\d{3})\d+/, "$1"));
  }

  function clearGraphMsgs(container) {
    container.querySelectorAll(".graph-msg").forEach(function (el) { el.remove(); });
  }

  function entityHref(n) {
    // project nodes open their project page; other links out of the graph
    // carry as_of (sticky time travel) — the moment the server resolved, so
    // a pure date stays the end of its Berlin day on the entity page too
    if (n.kind === "project") return "/projects/" + encodeURIComponent(n.id);
    var asOf = S.asOf && ((S.graphData && S.graphData.meta && S.graphData.meta.as_of) || S.asOf);
    return "/entities/" + encodeURIComponent(n.id)
      + (asOf ? "?as_of=" + encodeURIComponent(asOf) : "");
  }

  function linkEnds(e) {
    return [e.source.id || e.source, e.target.id || e.target];
  }

  // Neighbours over the links shown right now (stage, filters, layers): the
  // panel and the selection only talk about connections that are on screen.
  function neighborsOf(id) {
    var rows = [];
    if (!S.view) return rows;
    S.view.links.forEach(function (e, i) {
      if (!S.view.linkOn[i]) return;
      var ends = linkEnds(e);
      if (ends[0] === id) rows.push({ peer: ends[1], relation: e.relation, dir: "out", link: e });
      else if (ends[1] === id) rows.push({ peer: ends[0], relation: e.relation, dir: "in", link: e });
    });
    return rows;
  }

  function nodeById(id) {
    if (!S.view) return null;
    for (var i = 0; i < S.view.nodes.length; i++) {
      if (S.view.nodes[i].id === id) return S.view.nodes[i];
    }
    return null;
  }

  function graphUrl() {
    var qs = ["timeline=1"];
    if (S.currentContext) qs.push("context=" + encodeURIComponent(S.currentContext));
    if (S.focusId) qs.push("focus=" + encodeURIComponent(S.focusId) + "&depth=" + S.egoDepth);
    if (S.asOf) qs.push("as_of=" + encodeURIComponent(S.asOf));
    return "/api/graph?" + qs.join("&");
  }

  function pageUrl() {
    var parts = [];
    if (S.focusId) parts.push("focus=" + encodeURIComponent(S.focusId) + "&depth=" + S.egoDepth);
    if (S.asOf) parts.push("as_of=" + encodeURIComponent(S.asOf));
    return "/graph" + (parts.length ? "?" + parts.join("&") : "");
  }

  // graph-labels.js places text by its measured width: the faces of the
  // hull titles and node labels load before the first render (the same
  // measurement on every load; with a fallback font the layout would
  // depend on when the font arrived).
  var fontsReady = (document.fonts && document.fonts.load)
    ? Promise.all([document.fonts.load('700 13px "Sora"'),
                   document.fonts.load('500 10.5px "Hanken Grotesk"')])
      .catch(function (e) { console.warn("ocellio: graph fonts not loaded", e); })
    : Promise.resolve();

  function loadGraph() {
    var container = document.getElementById("graph-container");
    var svgEl = document.getElementById("graph-svg");
    var tooltip = document.getElementById("graph-tooltip");
    if (!container || !svgEl || !tooltip) return;

    fetch(graphUrl(), { credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (data) { return fontsReady.then(function () { return data; }); })
      .then(function (data) {
        S.graphData = data;
        G.updateMetaDisplay();
        G.populateContextFilter();
        G.populateRelationFilter();
        G.closePanel();
        G.renderGraph(container, svgEl, tooltip);
        G.syncTimeline();
        if (S.pendingSelectId) {
          var pid = S.pendingSelectId;
          var pn = nodeById(pid);
          if (pn) {
            S.pendingSelectId = null;
            G.openPanel(pn);               // ring + centerOn + panel + breadcrumb
          } else if (S.focusId !== pid) {
            // node not in this view → re-root the ego graph on it, keeping
            // pendingSelectId (the next render finds it as focus)
            S.focusId = pid;
            history.replaceState({}, "", pageUrl());
            loadGraph();                   // recurse once; guard below stops a loop
          } else {
            S.pendingSelectId = null;      // focused on pid but still absent → give up
          }
        }
      })
      .catch(function (e) {
        clearGraphMsgs(container);
        var msg = document.createElement("p");
        msg.className = "graph-msg";
        msg.textContent = ocellio.t("The graph could not be loaded: %(error)s",
                                    { error: e.message || e });
        container.appendChild(msg);
      });
  }

  function refocusTo(id) {
    S.focusId = id;
    history.pushState({}, "", pageUrl());
    loadGraph();
  }
  window.addEventListener("popstate", function () {
    var p = new URLSearchParams(window.location.search);
    S.focusId = p.get("focus") || "";
    S.asOf = p.get("as_of") || "";
    S.currentContext = p.get("context") || "";
    var csel = document.getElementById("graph-context-filter");
    if (csel) csel.value = S.currentContext;
    G.stopPlay();
    S.stage = G.NOW_STAGE;
    loadGraph();
  });

  G.ms = ms;
  G.clearGraphMsgs = clearGraphMsgs;
  G.entityHref = entityHref;
  G.linkEnds = linkEnds;
  G.neighborsOf = neighborsOf;
  G.nodeById = nodeById;
  G.pageUrl = pageUrl;
  G.loadGraph = loadGraph;
  G.refocusTo = refocusTo;
})();
