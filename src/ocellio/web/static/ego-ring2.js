// ocellio — ego graph: ring 2 next to its neighbours (readability a43).
// Only with marks (project page, data-ego-marks): ego.js distributes ring 2
// evenly around the circle — a node in another project then often stood
// opposite its neighbour on ring 1, and its coloured edge ran across
// the middle. Here every ring-2 node sits above the middle of the smallest
// arc that covers its ring-1 neighbours: with one neighbour exactly above it,
// with two opposite ones perpendicular to them (not in line with either
// of them). Nodes that stand too close move apart evenly until the
// chord reaches SEP. Separate file because ego.js has a line budget
// (tests/web/test_ego.py); ego.js calls it after placeRing(shown2 …) via
// window.OcellioEgo.alignRing2, without it the even
// distribution stays. No DOM, no network — positions only.
(function () {
  "use strict";
  // Mindestabstand zweier Ring-2-Mitten (viewBox-Einheiten) = 2 × HIT aus
  // Minimum distance of two ring-2 centres (viewBox units) = 2 × HIT from
  // ego.js: the invisible tap circles (44 px) do not overlap. ego.js
  // passes 2 × its current tap radius — on phones it grows (hitRadius,
  // a44), otherwise the circles would overlap there again (review a44).
  var SEP = 44;
  var TAU = 2 * Math.PI;

  function norm(a) { return a - TAU * Math.floor((a + Math.PI) / TAU); }

  // Desired angle: opposite the middle of the largest gap between the
  // ring-1 neighbours. Every neighbour counts once — duplicate edges (two
  // relations, both directions) do not pull towards it. Equally large
  // gaps: the first by angle (deterministic). Without neighbours the
  // position from placeRing stays.
  function wish(m, on1, edges, pos, C) {
    var seen = {}, angs = [];
    edges.forEach(function (e) {
      var o = e.source === m.id ? e.target : e.target === m.id ? e.source : null;
      if (o && on1[o] && pos[o] && !seen[o]) {
        seen[o] = 1;
        angs.push(Math.atan2(pos[o].y - C, pos[o].x - C));
      }
    });
    if (!angs.length) { var p = pos[m.id]; return Math.atan2(p.y - C, p.x - C); }
    angs.sort(function (a, b) { return a - b; });
    var best = 0, gap = -1;
    for (var i = 0; i < angs.length; i++) {
      var d = (i + 1 < angs.length ? angs[i + 1] : angs[0] + TAU) - angs[i];
      if (d > gap + 1e-9) { gap = d; best = i; }
    }
    return norm(angs[best] + gap / 2 + Math.PI);
  }

  // Spreading on the circle: per pass sort by angle, move every too
  // close neighbouring pair (also across ±π, i.e. 9 o'clock) apart by half each.
  // Clustered inputs (up to 22 nodes on 1–3 neighbours) need
  // up to a few hundred passes; 200 left a remainder of up to 0.96 × target distance
  // in 13 % of the simulated cases, 1000 none.
  function spread(w, gap) {
    var n = w.length;
    for (var it = 0; it < 1000 && n > 1; it++) {
      w.forEach(function (p) { p.a = norm(p.a); });
      w.sort(function (p, q) { return p.a - q.a; });
      var moved = false;
      for (var i = 0; i < n; i++) {
        var j = (i + 1) % n, d = w[j].a - w[i].a + (j === 0 ? TAU : 0);
        if (d < gap - 1e-6) { w[i].a -= (gap - d) / 2; w[j].a += (gap - d) / 2; moved = true; }
      }
      if (!moved) return;
    }
  }

  function alignRing2(list, on1, edges, pos, C, R, sep) {
    if (!list.length) return;
    var w = list.map(function (m) { return { id: m.id, a: wish(m, on1, edges, pos, C) }; });
    var gap = 2 * Math.asin(Math.min(1, Math.max(sep || 0, SEP) / (2 * R)));
    spread(w, Math.min(gap, TAU / w.length));
    w.forEach(function (p) { pos[p.id] = { x: C + R * Math.cos(p.a), y: C + R * Math.sin(p.a) }; });
  }

  window.OcellioEgo = window.OcellioEgo || {};
  window.OcellioEgo.alignRing2 = alignRing2;
})();
