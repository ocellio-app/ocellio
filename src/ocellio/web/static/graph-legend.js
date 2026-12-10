// ocellio — graph view, module 6/9: the filter overlay — meta block, context
// select, kind/relation filters, the collapse toggle — and applyFilters(),
// the one place that decides what is on screen: kind and relation filters,
// the layers "Quiet nodes" / "Project ↔ project" and the time-travel stage
// (G.stageTest, graph-time.js; in ego mode also the reach of the focus).
// Filters stay pure visibility toggles: zoom, layout and the selection
// survive them. Labels German (WP-4 F058, a47).
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;

  function updateMetaDisplay() {
    var metaEl = document.getElementById("graph-meta");
    if (!metaEl || !S.graphData || !S.graphData.meta) return;
    var m = S.graphData.meta;
    while (metaEl.firstChild) metaEl.removeChild(metaEl.firstChild);
    function row(label, value) {
      var r = document.createElement("div");
      r.className = "graph-meta-row";
      var l = document.createElement("span"); l.textContent = label;
      var v = document.createElement("span");
      v.textContent = String(value);
      v.className = "graph-meta-value";
      r.appendChild(l); r.appendChild(v);
      return r;
    }
    function back(text, onClick) {
      var a = document.createElement("a");
      a.textContent = text;
      a.className = "graph-meta-back";
      a.addEventListener("click", function (evt) { evt.preventDefault(); onClick(); });
      return a;
    }
    metaEl.appendChild(row(ocellio.t("Entities"), m.total_entities));
    metaEl.appendChild(row(ocellio.t("Edges"), m.total_edges));
    if (m.as_of) {
      var ao = row(ocellio.t("fixed date"), m.as_of_label || m.as_of.slice(0, 10));
      ao.classList.add("graph-meta-asof");
      metaEl.appendChild(ao);
      var now = back("← " + ocellio.t("back to now"), function () { G.leaveAsOf(G.NOW_STAGE); });
      now.href = S.focusId
        ? "/graph?focus=" + encodeURIComponent(S.focusId) + "&depth=" + S.egoDepth
        : "/graph";
      metaEl.appendChild(now);
    }
    if (m.focus) {
      var f = row(ocellio.t("Ego depth"), m.depth);
      f.classList.add("graph-meta-focus");
      metaEl.appendChild(f);
      var full = back("← " + ocellio.t("whole graph"), function () { G.refocusTo(""); });
      full.href = "/graph";
      metaEl.appendChild(full);
    }
    if (m.orphan_count > 0) {
      var r = row(ocellio.t("without edges"), m.orphan_count);
      r.classList.add("graph-meta-orphans");
      metaEl.appendChild(r);
    }
    if (m.dropped_edges > 0) {
      var d = row(ocellio.t("edges cut off"), m.dropped_edges);
      d.classList.add("graph-meta-cut");
      metaEl.appendChild(d);
    }
  }

  function populateContextFilter() {
    var select = document.getElementById("graph-context-filter");
    if (!select || !S.graphData || select.dataset.populated === "1") return;
    // Collect distinct contexts from the nodes of the initial (unfiltered)
    // load so the dropdown offers everything the user can see; never
    // re-populate, otherwise a filtered reload would remove options.
    var contexts = {};
    S.graphData.nodes.forEach(function (n) { if (n.context) contexts[n.context] = true; });
    Object.keys(contexts).sort().forEach(function (k) {
      var opt = document.createElement("option");
      opt.value = k;
      opt.textContent = k;
      select.appendChild(opt);
    });
    select.dataset.populated = "1";
    select.addEventListener("change", function () {
      S.currentContext = select.value;
      G.loadGraph();
    });
  }

  function populateRelationFilter() {
    var box = document.getElementById("graph-relation-filters");
    if (!box || !S.graphData) return;
    // Rebuilt on every load: the visible relation set changes with
    // context/ego filters. Checked state of still-present relations is kept.
    var prevUnchecked = {};
    box.querySelectorAll("[data-relation-filter]").forEach(function (cb) {
      if (!cb.checked) prevUnchecked[cb.getAttribute("data-relation-filter")] = true;
    });
    while (box.firstChild) box.removeChild(box.firstChild);
    var rels = {};
    S.graphData.edges.forEach(function (e) { rels[e.relation] = true; });
    Object.keys(rels).sort().forEach(function (rel) {
      var label = document.createElement("label");
      label.className = "graph-kind-row";
      var cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = !prevUnchecked[rel];
      cb.setAttribute("data-relation-filter", rel);
      cb.addEventListener("change", applyFilters);
      var span = document.createElement("span");
      span.textContent = rel;
      label.appendChild(cb); label.appendChild(span);
      box.appendChild(label);
    });
  }

  function setupFilters() {
    document.querySelectorAll("[data-kind-filter]").forEach(function (cb) {
      cb.addEventListener("change", applyFilters);
    });
  }

  function unchecked(attr) {
    var out = {};
    document.querySelectorAll("[" + attr + "]").forEach(function (cb) {
      if (!cb.checked) out[cb.getAttribute(attr)] = true;
    });
    return out;
  }

  function applyFilters() {
    var view = S.view;
    if (!view) { G.updateStand(); return; }
    var hiddenKinds = unchecked("data-kind-filter");
    var hiddenRels = unchecked("data-relation-filter");
    var shown = {};
    var reach = G.stageTest.reach(view);       // ego mode: reachable at this stage
    view.nodes.forEach(function (n, i) {
      var on = !hiddenKinds[n.kind] && (S.layers.quiet || n.quiet !== true || n.kind === "project")
        && G.stageTest.node(n) && (!reach || reach[n.id] === true);
      view.nodeOn[i] = on;
      shown[n.id] = on;
      view.nodeEls[i].style.display = on ? "" : "none";
    });
    view.links.forEach(function (e, i) {
      var ends = G.linkEnds(e);
      var on = shown[ends[0]] && shown[ends[1]] && !hiddenRels[e.relation]
        && (S.layers.cross || e.cross !== true) && G.stageTest.edge(e);
      view.linkOn[i] = on;
      view.lineEls[i].style.display = on ? "" : "none";
    });
    G.updateHulls();
    G.declutter();
    G.updateStand();
    if (S.selectedId) {
      var i = view.nodes.indexOf(G.nodeById(S.selectedId));
      if (i < 0 || !view.nodeOn[i]) G.closePanel();
      else G.openPanelRefresh();
    }
  }

  // Collapsed by default (Spec §5.6: the filters stay, folded away);
  // "expanded" in localStorage keeps them open.
  function setupLegend() {
    var legend = document.getElementById("graph-legend");
    var toggle = legend && legend.querySelector("[data-legend-toggle]");
    if (!toggle) return;
    var collapsed = true;
    try { collapsed = localStorage.getItem("ocellio-graph-legend") !== "expanded"; } catch (e) {
      console.warn("ocellio: localStorage not readable", e);
    }
    legend.classList.toggle("is-collapsed", collapsed);
    toggle.setAttribute("aria-expanded", String(!collapsed));
    toggle.addEventListener("click", function () {
      var now = legend.classList.toggle("is-collapsed");
      toggle.setAttribute("aria-expanded", String(!now));
      try { localStorage.setItem("ocellio-graph-legend", now ? "collapsed" : "expanded"); } catch (e) {
        console.warn("ocellio: localStorage not writable", e);
      }
    });
  }

  G.updateMetaDisplay = updateMetaDisplay;
  G.populateContextFilter = populateContextFilter;
  G.populateRelationFilter = populateRelationFilter;
  G.setupFilters = setupFilters;
  G.applyFilters = applyFilters;
  G.setupLegend = setupLegend;
})();
