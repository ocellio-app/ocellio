// ocellio — graph view, module 2/9: project hulls (Graph v3, Spec §5.6, a47).
// Every project with nodes in the payload gets a centre (packed circles
// sized by node count); a cluster force pulls its members there.
// The hull is a circle around the centroid of the members shown right now
// (r = max distance + 24), dashed while the project has nothing new. Hulls
// stay flat — a sub-project node draws its own hull (ADR cross definition).
// A hull is an SVG link to the project page; project colours come from
// pjb-N → --pj-cur. Review a47: the title and "{n} nodes" sit in their own
// layer above the nodes (a second link, hidden from the tab order) and
// graph-labels.js places them next to their hull where no other hull is;
// the packing keeps a band free for them. The nodes without a project get a
// caption "Ohne Projekt" (no hull, like the pulse tile).
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;
  var PAD = 24;

  function el(tag, cls) {
    var e = document.createElementNS(G.SVG_NS, tag);
    if (cls) e.setAttribute("class", cls);
    return e;
  }

  // Cluster id → {x, y}: one circle per project (and one for the nodes
  // without a project, drawn without hull), sized by its node count and
  // packed without overlap (d3.packSiblings) around the canvas centre;
  // fitView() zooms the result into the canvas.
  function clusterOf(n) { return n.project_id || "__none"; }

  // BAND: room around every packed circle for the caption of its neighbour
  // (layout units; the caption keeps its screen size, see graph-labels.js).
  var BAND = 34;

  function hullCenters(nodes, W, H) {
    var counts = {};
    nodes.forEach(function (n) { var c = clusterOf(n); counts[c] = (counts[c] || 0) + 1; });
    var circles = Object.keys(counts).map(function (id) {
      return { id: id, r: 42 * Math.sqrt(counts[id]) + 20 + BAND };
    });
    circles.sort(function (a, b) { return b.r - a.r || (a.id < b.id ? -1 : 1); });
    d3.packSiblings(circles);
    var out = {};
    circles.forEach(function (c) { out[c.id] = { x: W / 2 + c.x, y: H / 2 + c.y }; });
    return out;
  }

  function clusterForces(sim, centers) {
    function c(d) { return centers[clusterOf(d)]; }
    sim.force("x", d3.forceX(function (d) { return c(d).x; }).strength(0.18));
    sim.force("y", d3.forceY(function (d) { return c(d).y; }).strength(0.18));
  }

  function caption(cls, href, title) {
    var a = el(href ? "a" : "g", cls);
    if (href) {
      a.setAttribute("href", href);
      a.setAttribute("tabindex", "-1");      // the hull link carries focus and name
    }
    a.setAttribute("aria-hidden", "true");
    var t = el("text", "g-hull-t");
    t.setAttribute("text-anchor", "middle");
    t.textContent = title;
    var n = el("text", "g-hull-n");
    n.setAttribute("text-anchor", "middle");
    a.appendChild(t); a.appendChild(n);
    return { el: a, title: t, count: n };
  }

  // Hull circles go into rootG now (under edges and nodes); the captions go
  // into the returned group, which renderGraph appends above the nodes.
  function buildHulls(rootG, nodes) {
    var group = el("g", "g-hulls");
    rootG.appendChild(group);
    var labels = el("g", "g-hull-labels");
    var projects = (S.graphData.meta && S.graphData.meta.projects) || [];
    var hulls = [];
    projects.forEach(function (p) {
      var members = [];
      nodes.forEach(function (n, i) { if (n.project_id === p.id) members.push(i); });
      if (!members.length) return;
      var state = " pjb-" + p.pj_idx + (p.has_new ? "" : " is-calm");
      var href = "/projects/" + encodeURIComponent(p.id);
      var a = el("a", "g-hull" + state);
      a.setAttribute("href", href);
      a.setAttribute("aria-label", ocellio.t("Open project %(title)s", { title: p.title }));
      a.setAttribute("data-project", p.id);
      var circle = el("circle", "g-hull-c");
      a.appendChild(circle);
      group.appendChild(a);
      var cap = caption("g-hull-label" + state, href, p.title);
      cap.el.setAttribute("data-project", p.id);
      labels.appendChild(cap.el);
      hulls.push({ id: p.id, title: p.title, el: a, circle: circle, cap: cap.el,
                   label: cap.title, count: cap.count, members: members });
    });
    var loose = [];
    nodes.forEach(function (n, i) { if (!n.project_id) loose.push(i); });
    if (loose.length) {
      var none = ocellio.t("No project");
      var cap = caption("g-hull-label is-none", null, none);
      labels.appendChild(cap.el);
      hulls.push({ id: null, title: none, el: null, circle: null, cap: cap.el,
                   label: cap.title, count: cap.count, members: loose });
    }
    G.measureTitles(hulls);
    return { hulls: hulls, labels: labels };
  }

  function show(h, on) {
    if (h.el) h.el.style.display = on ? "" : "none";
    h.cap.style.display = on ? "" : "none";
  }

  function dimHull(h, on) {
    if (h.el) h.el.classList.toggle("is-dim", on);
    h.cap.classList.toggle("is-dim", on);
  }

  // Geometry of the members shown right now (stage, filters, layers), then
  // the captions (graph-labels.js).
  function updateHulls() {
    var view = S.view;
    if (!view || !view.hulls) return;
    view.hulls.forEach(function (h) {
      var shown = h.members.filter(function (i) { return view.nodeOn[i]; });
      h.shown = shown.length;
      h.geo = null;
      if (!shown.length) { show(h, false); return; }
      show(h, true);
      var cx = 0, cy = 0;
      shown.forEach(function (i) { cx += view.nodes[i].x; cy += view.nodes[i].y; });
      cx /= shown.length; cy /= shown.length;
      var r = 0;
      shown.forEach(function (i) {
        var n = view.nodes[i];
        r = Math.max(r, Math.hypot(n.x - cx, n.y - cy) + view.radius[i]);
      });
      r += PAD;
      h.geo = { x: cx, y: cy, r: r };
      if (h.circle) {
        h.circle.setAttribute("cx", cx.toFixed(1));
        h.circle.setAttribute("cy", cy.toFixed(1));
        h.circle.setAttribute("r", r.toFixed(1));
      }
      h.count.textContent = ocellio.tn("%(num)s node", "%(num)s nodes", shown.length);
    });
    G.placeTitles(view.hulls);
  }

  function projectTitle(pid) {
    var projects = (S.graphData && S.graphData.meta && S.graphData.meta.projects) || [];
    for (var i = 0; i < projects.length; i++) if (projects[i].id === pid) return projects[i].title;
    return "";
  }

  G.clusterOf = clusterOf;
  G.hullCenters = hullCenters;
  G.clusterForces = clusterForces;
  G.buildHulls = buildHulls;
  G.updateHulls = updateHulls;
  G.dimHull = dimHull;
  G.projectTitle = projectTitle;
})();
