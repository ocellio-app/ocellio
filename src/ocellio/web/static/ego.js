// ocellio — ego graph (touch-first, radial, NO d3, NO physics).
// Small standalone module; graph.js remains the desktop full graph. Renders
// the induced subgraph from /api/graph?focus=<id>&depth=2 radially: focus in
// the centre, depth-1 neighbours on an inner ring (even angles, sorted by
// kind), depth-2 on an outer ring — hidden above 24 nodes;
// „+N weitere" counts hidden direct neighbours. Touch: tap = select + info, second tap
// on the selection = navigate. Strict CSP: createElementNS + textContent +
// setAttribute, same-origin fetch, no HTML-string rendering, no inline style.
// Kind colours come from the kind_palette CSS classes (.k-<kind>), project nodes
// additionally with a --pj-N ring (pjb-N) from colour system v2.2. Which kinds get a
// class and their initials are supplied by the server from kind_palette.py
// (data-ego-kinds on the .ego element, a46/F064) — ego.js keeps no palette of its own.
// Puls v3 (spec §5.4, a43): with data-ego-marks="1" ego.js fills nodes created
// after the visit marker (is_new) in the accent colour and colours edges into
// another project (exactly one end cross_to_focus, ADR N5) in that project's colour
// (pj_idx). Around a project every member sits on ring 1; with marking
// ego.js shows at most RING1_MAX of them (new first, then with an edge into another
// project, then by degree) and fades edges between two ring-1 nodes.
(function () {
  "use strict";
  var NS = "http://www.w3.org/2000/svg";
  var C = 180;                  // centre (viewBox 0 0 360 360, see _ego.html)
  var R1 = 96, R2 = 150;        // radius of inner / outer ring
  var R1_ALONE = 140;           // inner ring without an outer one: use the space
  var HIT = 22;                 // 44px tap target (radius in px, see hitRadius)
  var R_FOCUS = 16, R_NODE = 11;
  var MAX_NODES = 24;           // hide depth-2 from this many nodes
  var CROSS_KEEP = 16;          // … except this many nodes in other projects
  var RING1_MAX = 16;           // marking: inner ring at most this many
  var INITIALS = {};            // kind → initial, from data-ego-kinds (init)

  var hitR = HIT;               // radius in viewBox units, set per render

  function el(tag) { return document.createElementNS(NS, tag); }

  // The SVG scales the viewBox (360) to the card width — about 290 px at
  // 390 px. So that the invisible tap target stays 44 px there, the
  // radius factors in the rendered width (at most 40 units, otherwise the rings
  // would cover each other).
  function hitRadius(svg) {
    var w = svg.getBoundingClientRect().width;
    return w > 0 ? Math.min(40, Math.max(HIT, HIT * 360 / w)) : HIT;
  }
  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
  function kindClass(kind) { return "k-" + (INITIALS[kind] ? kind : "none"); }
  function initial(kind) { return INITIALS[kind] || (kind || "?").charAt(0).toUpperCase(); }

  // Project colour wheel like pulse_data.project_color_idx: int(uuid) % 5. Since 16 ≡ 1
  // (mod 5), int(hex) % 5 == sum of the nibbles % 5 — computable without BigInt.
  function pjIndex(id) {
    var hex = String(id).replace(/[^0-9a-fA-F]/g, "");
    if (hex.length !== 32) return 0;
    var mod = 0;
    for (var i = 0; i < hex.length; i++) mod = (mod + parseInt(hex.charAt(i), 16)) % 5;
    return mod;
  }

  function byKindTitle(a, b) {
    return (a.kind || "").localeCompare(b.kind || "")
        || (a.title || "").localeCompare(b.title || "");
  }

  function placeRing(list, radius, pos) {
    var n = list.length;
    for (var i = 0; i < n; i++) {
      var ang = -Math.PI / 2 + 2 * Math.PI * i / n;   // start at the top (12 o'clock)
      pos[list[i].id] = { x: C + radius * Math.cos(ang), y: C + radius * Math.sin(ang) };
    }
  }

  function selectNode(svg, g, n, info) {
    // Second tap on the existing selection → navigation (project → redirect).
    if (g.getAttribute("data-selected") === "1") {
      window.location.href = "/entities/" + encodeURIComponent(n.id);
      return;
    }
    var prev = svg.querySelectorAll('.ego-node[data-selected="1"]');
    for (var i = 0; i < prev.length; i++) prev[i].removeAttribute("data-selected");
    g.setAttribute("data-selected", "1");
    if (!info) return;
    clear(info);
    var badge = document.createElement("span");      // round kind badge .kb, decoration
    badge.className = "kb " + kindClass(n.kind); badge.setAttribute("aria-hidden", "true");
    badge.textContent = initial(n.kind);
    var title = document.createElement("span");
    title.className = "ego-info-title";
    title.textContent = n.title || ocellio.t("(no title)");
    var kind = document.createElement("span");
    kind.className = "ego-info-kind";
    kind.textContent = n.kind || "node";
    var open = document.createElement("a");
    open.className = "ego-info-open";
    open.href = "/entities/" + encodeURIComponent(n.id);
    open.textContent = ocellio.t("Open") + " →";
    [badge, title, kind, open].forEach(function (x) { info.appendChild(x); });
  }

  function drawNode(svg, n, p, isFocus, info, marks) {
    var g = el("g");
    g.setAttribute("class", "ego-node " + kindClass(n.kind) + (isFocus ? " is-focus" : "")
      + (marks && n.is_new ? " is-new" : ""));
    g.setAttribute("transform", "translate(" + p.x + "," + p.y + ")");
    g.setAttribute("tabindex", "0");
    g.setAttribute("role", "button");
    g.setAttribute("aria-label", (n.title || "") + " — " + (n.kind || "node")
      + (marks && n.is_new ? " · " + ocellio.t("new since you") : ""));
    var r = isFocus ? R_FOCUS : R_NODE;

    var hit = el("circle");                 // invisible 44px tap target
    hit.setAttribute("r", String(hitR));
    hit.setAttribute("class", "ego-hit");
    g.appendChild(hit);

    if (n.kind === "project") {             // project ring from the colour wheel
      var pr = el("circle");
      pr.setAttribute("r", String(r + 4));
      pr.setAttribute("class", "ego-pj pjb-" + pjIndex(n.id));
      g.appendChild(pr);
    }

    var disc = el("circle");                // visible node (smaller than the hit area)
    disc.setAttribute("r", String(r));
    disc.setAttribute("class", "ego-disc");
    g.appendChild(disc);

    var t = el("text");
    t.setAttribute("class", "ego-initial");
    t.setAttribute("text-anchor", "middle");
    t.setAttribute("dominant-baseline", "central");
    t.textContent = initial(n.kind);
    g.appendChild(t);

    g.addEventListener("click", function () { selectNode(svg, g, n, info); });
    g.addEventListener("keydown", function (e) {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); selectNode(svg, g, n, info); }
    });
    svg.appendChild(g);
  }

  // Ring 1 with marking: at most RING1_MAX nodes without overlap —
  // new ones first, then those in another project or with an edge there,
  // then by degree; drawn again by kind and title.
  function pickRing1(ring1, ring2, edges) {
    if (ring1.length <= RING1_MAX) return ring1;
    var cross = {}, deg = {}, toCross = {};
    ring1.concat(ring2).forEach(function (n) { if (n.cross_to_focus) cross[n.id] = 1; });
    edges.forEach(function (e) {
      deg[e.source] = (deg[e.source] || 0) + 1; deg[e.target] = (deg[e.target] || 0) + 1;
      if (cross[e.target]) toCross[e.source] = 1;
      if (cross[e.source]) toCross[e.target] = 1;
    });
    function rank(n) {
      return [n.is_new ? 0 : 1, cross[n.id] || toCross[n.id] ? 0 : 1, -(deg[n.id] || 0)];
    }
    return ring1.slice().sort(function (a, b) {
      var ra = rank(a), rb = rank(b);
      return ra[0] - rb[0] || ra[1] - rb[1] || ra[2] - rb[2] || byKindTitle(a, b);
    }).slice(0, RING1_MAX).sort(byKindTitle);
  }

  // Project colour of an edge into the other project: exactly one end lies outside
  // the focus's projects (cross_to_focus); its pj_idx colours the edge.
  function crossIndex(e, byId) {
    var s = byId[e.source], t = byId[e.target];
    var sx = !!(s && s.cross_to_focus && s.pj_idx != null);
    var tx = !!(t && t.cross_to_focus && t.pj_idx != null);
    return sx === tx ? null : sx ? s.pj_idx : t.pj_idx;
  }

  function render(focus, data, svg, info, more, marks) {
    clear(svg);
    if (more) clear(more);
    hitR = hitRadius(svg);
    var nodes = data.nodes || [];
    var edges = data.edges || [];
    var byId = {};
    nodes.forEach(function (n) { byId[n.id] = n; });

    var neighbours = {};
    edges.forEach(function (e) {
      if (e.source === focus) neighbours[e.target] = 1;
      if (e.target === focus) neighbours[e.source] = 1;
    });
    delete neighbours[focus];

    var ring1 = nodes.filter(function (n) { return neighbours[n.id]; }).sort(byKindTitle);
    var ring2 = nodes.filter(function (n) { return n.id !== focus && !neighbours[n.id]; })
      .sort(byKindTitle);

    if (ring1.length === 0 && ring2.length === 0) {
      if (info) { clear(info); info.textContent = ocellio.t("No connections yet."); }
      return;
    }

    var shown1 = marks ? pickRing1(ring1, ring2, edges) : ring1;
    var on1 = {};
    shown1.forEach(function (n) { on1[n.id] = 1; });

    // Hide depth-2 from >24 nodes („+N" counts only ring 1, acceptance a44).
    // With marking the nodes in other projects stay (at most
    // CROSS_KEEP) — without them no edge into the other project — provided their
    // neighbour is on ring 1 (otherwise they would hang in the circle without an edge).
    var hideRing2 = ring2.length > 0 && (1 + shown1.length + ring2.length) > MAX_NODES;
    var shown2 = !hideRing2 ? ring2 : !marks ? [] : ring2.filter(function (n) {
      return n.cross_to_focus;
    });
    if (marks) {
      var linked = {};
      edges.forEach(function (e) {
        if (on1[e.source]) linked[e.target] = 1;
        if (on1[e.target]) linked[e.source] = 1;
      });
      shown2 = shown2.filter(function (n) { return linked[n.id]; });
      if (hideRing2) shown2 = shown2.slice(0, CROSS_KEEP);
    }

    var pos = {};
    pos[focus] = { x: C, y: C };
    placeRing(shown1, shown2.length ? R1 : R1_ALONE, pos);
    placeRing(shown2, R2, pos);
    // With marking, ring 2 next to the ring-1 neighbours (ego-ring2.js, a43).
    if (marks && window.OcellioEgo) window.OcellioEgo.alignRing2(shown2, on1, edges, pos, C, R2, 2 * hitR);

    var edgeG = el("g");
    svg.appendChild(edgeG);
    edges.forEach(function (e) {
      var s = pos[e.source], t = pos[e.target];
      if (!s || !t) return;                 // edge to a hidden node
      var line = el("line");
      var idx = marks ? crossIndex(e, byId) : null;
      var chord = marks && idx === null && on1[e.source] && on1[e.target];
      line.setAttribute("class", "ego-edge" + (idx !== null ? " is-cross pjb-" + idx : "")
        + (chord ? " is-chord" : ""));
      line.setAttribute("x1", String(s.x)); line.setAttribute("y1", String(s.y));
      line.setAttribute("x2", String(t.x)); line.setAttribute("y2", String(t.y));
      edgeG.appendChild(line);
    });

    if (byId[focus]) drawNode(svg, byId[focus], pos[focus], true, info, marks);
    shown1.forEach(function (n) { drawNode(svg, n, pos[n.id], false, info, marks); });
    shown2.forEach(function (n) { drawNode(svg, n, pos[n.id], false, info, marks); });

    if (info) {
      clear(info);
      // With a mouse „anklicken", on touch „Tippe" (review a43).
      var hover = window.matchMedia && window.matchMedia("(hover: hover)").matches;
      info.textContent = hover ? ocellio.t("Click a node for details.") : ocellio.t("Tap a node for details.");
    }
    var hidden = ring1.length - shown1.length;   // hidden neighbours of the focus
    if (more && hidden > 0) {
      var a = document.createElement("a");
      a.className = "ego-more-link";
      a.href = "/graph?focus=" + encodeURIComponent(focus) + "&depth=2";
      a.textContent = "+" + ocellio.tn("%(num)s more in the full graph", "%(num)s more in the full graph", hidden);
      more.appendChild(a);
    }
  }

  function loadEgo(root) {
    if (root.dataset.egoLoaded) return;
    root.dataset.egoLoaded = "1";
    var focus = root.getAttribute("data-ego-focus");
    var svg = root.querySelector(".ego-svg");
    var info = root.querySelector(".ego-info");
    var more = root.querySelector(".ego-more");
    var marks = root.getAttribute("data-ego-marks") === "1";
    if (!focus || !svg) return;
    fetch("/api/graph?focus=" + encodeURIComponent(focus) + "&depth=2",
          { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("ego: " + r.status); return r.json(); })
      .then(function (data) { render(focus, data, svg, info, more, marks); })
      .catch(function () {
        if (info) { clear(info); info.textContent = ocellio.t("The neighborhood could not be loaded."); }
      });
  }

  function init() {
    var roots = document.querySelectorAll(".ego[data-ego-focus]");
    if (roots.length) INITIALS = JSON.parse(roots[0].getAttribute("data-ego-kinds") || "{}");
    for (var i = 0; i < roots.length; i++) {
      (function (root) {
        // Lazy: closed <details> load only on opening; open ones (project
        // desktop) or non-details immediately.
        if (root.tagName === "DETAILS" && !root.open) {
          root.addEventListener("toggle", function () { if (root.open) loadEgo(root); });
        } else {
          loadEgo(root);
        }
      })(roots[i]);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
