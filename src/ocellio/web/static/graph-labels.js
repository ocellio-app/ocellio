// ocellio — graph view, module 3/9: where text goes (Graph v3, review a47).
// Two passes over boxes in layout units (the space of #graph-root); text
// keeps its screen size when zoomed out, so every box scales with S.gzi.
//  - placeTitles: each hull caption (title + "{n} nodes") goes above its
//    hull, else below, else inside the top rim, centred or shifted by half
//    its width — the first place that touches no other hull and no caption
//    placed before (bigger hulls first); if none is free, the one with the
//    fewest conflicts.
//  - declutter: node labels and relation pills, greedy by priority —
//    selection, then the pills of the selection (review RC: placed last
//    they found no room, 8 of 8 hid), then its neighbours > new nodes >
//    the rest (by degree). A label goes below its node, else above, right
//    or left of it; a pill in the middle of its edge or nearer an end,
//    else beside the middle, else past the neighbour's end — the first
//    spot that overlaps no label, pill or caption shown before and no node
//    circle in the way (+2 px): the key nodes (the selection and its
//    neighbours, else the new nodes), every project node, and without a
//    selection, once initials are legible (zoom ≥ NODE_READ), every
//    visible node (review RC: labels sat on foreign nodes in the focus and
//    time views). Without a free spot it steps back (lbl-off / is-hidden).
//    Which labels want to show: with a selection only it and its
//    neighbours (dimmed nodes never); without one from zoom 0.85 all,
//    below only the new nodes — far out (zoom < 0.5) at most NEW_CAP of
//    them. Hovering a node shows its hidden label (is-hover, graph-render.js).
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;
  var NEW_CAP = 16;
  var NODE_READ = 0.5;       // from this zoom every visible node keeps its text free
  var LABEL_CHAR = 5.9;      // Hanken 500 10.5px, px per char — fallback only
  var TITLE_CHAR = 8.2;      // Sora 700 13px

  function hits(a, b) {
    return a.x0 < b.x1 && b.x0 < a.x1 && a.y0 < b.y1 && b.y0 < a.y1;
  }

  function hitsCircle(b, c) {
    var dx = Math.max(b.x0 - c.x, 0, c.x - b.x1);
    var dy = Math.max(b.y0 - c.y, 0, c.y - b.y1);
    return dx * dx + dy * dy < c.r * c.r;
  }

  function hitsAny(box, boxes) {
    for (var i = 0; i < boxes.length; i++) if (hits(box, boxes[i])) return true;
    return false;
  }

  // Node circles in the way, except the ones in skip (own node, own edge).
  function hitsNode(box, nodes, skip) {
    for (var i = 0; i < nodes.length; i++) {
      if (skip && skip.indexOf(nodes[i].i) >= 0) continue;
      if (hitsCircle(box, nodes[i])) return true;
    }
    return false;
  }

  // Width at --gzi 1: measured while drawn, else estimated (hidden layer).
  function width1(textEl, perChar) {
    var len = textEl.getComputedTextLength ? textEl.getComputedTextLength() : 0;
    return len > 0 ? len / S.gzi : textEl.textContent.length * perChar;
  }

  function measureTitles(hulls) {
    hulls.forEach(function (h) {
      h.w1 = Math.max(width1(h.label, TITLE_CHAR), width1(h.count, TITLE_CHAR * 0.75));
    });
  }

  function measureLabels(view) {
    view.labelW = view.labelEls.map(function (label) {
      return label ? width1(label, LABEL_CHAR) : 0;
    });
  }

  // Caption candidates: title baseline, count baseline, box top and bottom,
  // all relative to the hull (offsets × gzi).
  var SPOTS = [
    { side: -1, title: -20, count: -6, top: -35, bottom: -1 },   // above the rim
    { side: 1, title: 15, count: 29, top: 0, bottom: 33 },       // below the rim
    { side: -1, title: 22, count: 36, top: 7, bottom: 40 }       // inside, at the top
  ];
  // centred on the hull, else shifted by half the caption width (small cost)
  var SHIFTS = [0, -1, 1];

  function spotBox(h, spot, shift, g) {
    var edge = h.geo.y + spot.side * h.geo.r, w = h.w1 * g / 2 + 3 * g;
    var x = h.geo.x + shift * w;
    return { x: x, x0: x - w, x1: x + w, y0: edge + spot.top * g, y1: edge + spot.bottom * g };
  }

  function placeTitles(hulls) {
    var g = S.gzi;
    var live = hulls.filter(function (h) { return h.geo; });
    live.sort(function (a, b) { return b.geo.r - a.geo.r || (a.title < b.title ? -1 : 1); });
    var placed = [];
    live.forEach(function (h) {
      var best = null;
      SPOTS.forEach(function (spot, k) {
        SHIFTS.forEach(function (shift) {
          if (best && best.score === 0) return;
          var box = spotBox(h, spot, shift, g), score = shift ? 0.5 : 0;
          // two captions on each other are unreadable, a caption on a foreign
          // hull only ambiguous; inside a small hull it covers the members
          live.forEach(function (o) { if (o !== h && hitsCircle(box, o.geo)) score += 4; });
          placed.forEach(function (b) { if (hits(box, b)) score += 6; });
          if (k === 2 && h.geo.r < 36 * g) score += 3;
          if (!best || score < best.score) best = { spot: spot, box: box, score: score };
        });
      });
      var edge = h.geo.y + best.spot.side * h.geo.r;
      h.label.setAttribute("x", best.box.x.toFixed(1));
      h.label.setAttribute("y", (edge + best.spot.title * g).toFixed(1));
      h.count.setAttribute("x", best.box.x.toFixed(1));
      h.count.setAttribute("y", (edge + best.spot.count * g).toFixed(1));
      h.box = best.box;
      placed.push(best.box);
    });
    hulls.forEach(function (h) { if (!h.geo) h.box = null; });
  }

  // A label goes below its node (Spec §5.6), else above, right or left of
  // it. Boxes with a little air: the glyph box of 10.5px text runs ~10px
  // above the baseline and ~3px below it.
  var LABEL_SPOTS = ["below", "above", "right", "left"];

  function labelBox(view, i, spot, g) {
    var n = view.nodes[i], r = view.radius[i], w = view.labelW[i] * g + 4 * g;
    var b = { spot: spot, x: n.x, anchor: "middle" };
    if (spot === "below" || spot === "above") {
      b.base = spot === "below" ? n.y + r + 12 * g : n.y - r - 5 * g;
      b.x0 = n.x - w / 2; b.x1 = n.x + w / 2;
    } else {
      b.base = n.y + 3.5 * g;
      b.anchor = spot === "right" ? "start" : "end";
      b.x = spot === "right" ? n.x + r + 4 * g : n.x - r - 4 * g;
      b.x0 = spot === "right" ? b.x - 2 * g : b.x - w + 2 * g;
      b.x1 = b.x0 + w;
    }
    b.y0 = b.base - 11 * g; b.y1 = b.base + 3.5 * g;
    return b;
  }

  function placeLabel(view, i, boxes, nodes, g, force) {
    for (var k = 0; k < LABEL_SPOTS.length; k++) {
      var box = labelBox(view, i, LABEL_SPOTS[k], g);
      if (!hitsAny(box, boxes) && !hitsNode(box, nodes, [i])) return box;
    }
    return force ? labelBox(view, i, "below", g) : null;
  }

  // A pill sits on its edge: in the middle, else nearer one of the ends;
  // short edges inside a cluster leave no room there, so then beside those
  // spots (across the line), then just past the neighbour's end.
  var PILL_AT = [0.5, 0.38, 0.62, 0.28, 0.72];

  function pillBox(p, x, y, g) {
    var w = p.w * g / 2 + g, h = 8 * g;
    return { x: x, y: y, x0: x - w, x1: x + w, y0: y - h, y1: y + h };
  }

  function pillSpots(p, g) {
    var s = p.link.source, t = p.link.target;
    var far = s.id === S.selectedId ? t : s, near = far === s ? t : s;
    var dx = far.x - near.x, dy = far.y - near.y, len = Math.hypot(dx, dy) || 1;
    var ux = dx / len, uy = dy / len;
    var spots = PILL_AT.map(function (at) {
      return [s.x + (t.x - s.x) * at, s.y + (t.y - s.y) * at];
    });
    var side = 10 * g + Math.abs(ux) * 8 * g;               // clear of the line
    PILL_AT.forEach(function (at) {
      var x = s.x + (t.x - s.x) * at, y = s.y + (t.y - s.y) * at;
      spots.push([x - uy * side, y + ux * side], [x + uy * side, y - ux * side]);
    });
    var past = (far._r || 9) + 3 * g + Math.abs(ux) * (p.w * g / 2 + g) + Math.abs(uy) * 8 * g;
    [0, 18, 36].forEach(function (more) {
      more *= g;
      spots.push([far.x + ux * (past + more), far.y + uy * (past + more)]);
    });
    return spots;
  }

  // The first spot that covers no label, pill, caption or key node; else
  // no pill (the panel lists every relation).
  function placePill(p, boxes, nodes, g) {
    var spots = pillSpots(p, g);
    for (var k = 0; k < spots.length; k++) {
      var box = pillBox(p, spots[k][0], spots[k][1], g);
      if (!hitsAny(box, boxes) && !hitsNode(box, nodes)) return box;
    }
    return null;
  }

  // Circles the text keeps off (layout units, +2 px air): the key nodes
  // (the selection with its neighbours, or else the new nodes), every
  // project node, and without a selection from NODE_READ on every visible
  // node. Dimmed nodes of a selection may be covered.
  function obstacles(view, near, k, g) {
    var sel = S.selectedId, out = [];
    view.nodes.forEach(function (n, i) {
      if (!view.nodeOn[i]) return;
      var key = sel ? (n.id === sel || near[n.id]) : n.is_new === true;
      if (key || n.kind === "project" || (!sel && k >= NODE_READ)) {
        out.push({ i: i, x: n.x, y: n.y, r: view.radius[i] + 2 * g });
      }
    });
    return out;
  }

  function nearOf() {
    var near = {};
    if (S.selectedId) G.neighborsOf(S.selectedId).forEach(function (r) { near[r.peer] = true; });
    return near;
  }

  function wanted(view, k, near) {
    var sel = S.selectedId;
    var out = [];
    view.nodes.forEach(function (n, i) {
      if (!view.labelW[i] || !view.nodeOn[i] || !S.layers.labels) return;
      var prio = -1;
      if (sel) prio = n.id === sel ? 0 : (near[n.id] ? 1 : -1);
      else if (n.is_new === true) prio = 2;
      else if (k >= 0.85) prio = 3;
      if (prio >= 0) out.push({ i: i, prio: prio, deg: n.edge_count || 0 });
    });
    out.sort(function (a, b) { return a.prio - b.prio || b.deg - a.deg || a.i - b.i; });
    return out;
  }

  // Short edges first: they have the fewest free spots.
  function edgeLen(p) {
    return Math.hypot(p.link.target.x - p.link.source.x, p.link.target.y - p.link.source.y);
  }

  function placePills(view, boxes, nodes, g) {
    view.pills.slice().sort(function (a, b) { return edgeLen(a) - edgeLen(b); }).forEach(function (p) {
      var box = placePill(p, boxes, nodes, g);
      p.g.classList.toggle("is-hidden", !box);
      if (!box) return;
      boxes.push(box);
      p.g.setAttribute("transform", "translate(" + box.x.toFixed(1) + "," + box.y.toFixed(1)
        + ") scale(" + g.toFixed(3) + ")");
    });
  }

  function declutter() {
    var view = S.view;
    if (!view || !view.labelW) return;
    var g = S.gzi, k = S.zoomK || 1, near = nearOf();
    var nodes = obstacles(view, near, k, g), boxes = [];
    if (S.layers.hulls) view.hulls.forEach(function (h) { if (h.box) boxes.push(h.box); });
    var on = {}, newShown = 0, pillsDone = false;
    wanted(view, k, near).forEach(function (w) {
      if (!pillsDone && w.prio > 0) { placePills(view, boxes, nodes, g); pillsDone = true; }
      if (w.prio === 2 && k < 0.5 && newShown >= NEW_CAP) return;
      var box = placeLabel(view, w.i, boxes, nodes, g, w.prio === 0);
      if (!box) return;
      on[w.i] = box;
      boxes.push(box);
      if (w.prio === 2) newShown++;
    });
    if (!pillsDone) placePills(view, boxes, nodes, g);
    view.labelEls.forEach(function (label, i) {
      if (!label) return;
      var box = on[i];
      label.classList.toggle("lbl-off", !box);
      if (!box || box.spot === "below") {
        label.setAttribute("text-anchor", "middle");
        return;                       // drawPositions put it below its node
      }
      label.setAttribute("x", box.x.toFixed(1));
      label.setAttribute("y", box.base.toFixed(1));
      label.setAttribute("text-anchor", box.anchor);
    });
  }

  G.measureTitles = measureTitles;
  G.measureLabels = measureLabels;
  G.placeTitles = placeTitles;
  G.declutter = declutter;
})();
