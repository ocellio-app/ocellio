// ocellio — graph view, module 7/9: time travel and layers (Graph v3, Spec
// §5.6, a47). The slider has 14 day stages from meta.timeline (0 = 13 days
// ago … 13 = now, each the end of its Berlin day); a stage is a visibility
// filter over created_at / valid_from / valid_to — the layout stays put.
// "Now" shows only edges without valid_to. ADR G1: Play runs by click only,
// never on load — from 0 (or where it was paused), +1 every 650 ms, stop at
// 13; dragging the slider stops it; with prefers-reduced-motion Play jumps
// to "now". ◀ ▶ step the slider, ↵ opens the selection. A fixed point in
// time (?as_of=) is a server payload: moving the slider leaves it.
// Layers (hulls, cross, quiet, labels) persist in localStorage
// "ocellio-graph-layers".
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;
  var STEP_MS = 650;
  var LAYER_KEY = "ocellio-graph-layers";
  var playAfterLoad = false;

  function meta() { return (S.graphData && S.graphData.meta) || {}; }
  function stages() { return meta().timeline ? meta().timeline.stages : null; }

  function stageAt() {
    var st = stages();
    if (S.asOf || !st || S.stage >= G.NOW_STAGE) return null;
    return G.ms(st[S.stage].at);
  }

  G.stageTest = {
    // nodes created after the stand disappear (they stay "heutig" otherwise)
    node: function (n) {
      var cut = S.asOf ? G.ms(meta().as_of) : stageAt();
      return cut === null || !n.created_at || G.ms(n.created_at) <= cut - (S.asOf ? 0 : 1);
    },
    edge: function (e) {
      if (S.asOf) return true;               // the payload already is that moment
      var at = stageAt();
      if (at === null) return !e.valid_to;   // "now": valid_to IS NULL
      return G.ms(e.valid_from) < at && (!e.valid_to || G.ms(e.valid_to) >= at);
    },
    // Ego mode (review a47): with ?timeline=1 the payload holds the
    // neighbourhood over every edge of the 14 days; a stage shows what is
    // reachable from the focus within the depth over ITS edges — what as_of
    // at that moment shows (a former neighbour too). id → true, or null
    // outside the ego time travel.
    reach: function (view) {
      if (S.asOf || !S.focusId || !meta().focus || !meta().timeline) return null;
      var born = {};
      view.nodes.forEach(function (n) { if (G.stageTest.node(n)) born[n.id] = true; });
      var live = view.links.filter(function (e) {
        var ends = G.linkEnds(e);
        return born[ends[0]] && born[ends[1]] && G.stageTest.edge(e);
      });
      var reach = {}, frontier = {};
      reach[S.focusId] = frontier[S.focusId] = true;
      for (var hop = 0; hop < (meta().depth || S.egoDepth); hop++) {
        var next = {};
        live.forEach(function (e) {
          var ends = G.linkEnds(e);
          if (frontier[ends[0]] && !reach[ends[1]]) next[ends[1]] = true;
          if (frontier[ends[1]] && !reach[ends[0]]) next[ends[0]] = true;
        });
        Object.keys(next).forEach(function (id) { reach[id] = true; });
        frontier = next;
      }
      return reach;
    }
  };

  function label() {
    if (S.asOf) return meta().as_of_label || S.asOf.slice(0, 10);
    var st = stages();
    if (!st || S.stage >= G.NOW_STAGE) return ocellio.t("now");
    return st[S.stage].label;
  }

  function updateStand() {
    var past = !!S.asOf || S.stage < G.NOW_STAGE;
    var value = label();
    var v = document.getElementById("graph-stand-value");
    if (v) v.textContent = value;
    var st = document.getElementById("graph-stand");
    if (st) st.classList.toggle("is-past", past);
    var count = document.getElementById("graph-stand-count");
    var view = S.view;
    if (count) {
      var n = view ? view.nodeOn.filter(Boolean).length : 0;
      var m = view ? view.linkOn.filter(Boolean).length : 0;
      count.textContent = ocellio.tn("%(num)s node", "%(num)s nodes", n) + " · "
        + ocellio.tn("%(num)s edge", "%(num)s edges", m);
    }
    var hint = document.getElementById("graph-stand-hint");
    if (hint) {
      hint.textContent = !past ? ocellio.t("As of: now")
        : (S.asOf ? ocellio.t("As of: %(when)s (fixed date)", { when: value })
                  : ocellio.t("As of: %(when)s", { when: value }))
          + " — " + ocellio.t("edges as they were, nodes as they are today");
    }
    var slider = document.getElementById("graph-slider");
    if (slider) {
      slider.value = String(S.stage);
      slider.setAttribute("aria-valuetext", value);
    }
  }

  function renderStage() {
    G.applyFilters();       // → updateStand
  }

  function leaveAsOf(stage) {
    S.asOf = "";
    S.pendingStage = stage;
    var input = document.querySelector('.asof-form input[name="as_of"]');
    if (input) input.value = "";
    history.pushState({}, "", G.pageUrl());
    G.loadGraph();
  }

  function setStage(k) {
    k = Math.max(0, Math.min(G.NOW_STAGE, k));
    if (S.asOf) { leaveAsOf(k); return; }
    S.stage = k;
    renderStage();
  }

  // After every load: labels, marker, and which stage the payload stands on.
  function syncTimeline() {
    var t = meta().timeline;
    var first = document.getElementById("graph-slider-first");
    var marker = document.getElementById("graph-marker");
    if (first) first.textContent = t ? t.first_label : "";
    if (marker) {
      marker.className = "gc-marker";
      marker.hidden = !(t && t.marker_stage !== null && t.marker_stage !== undefined);
      if (!marker.hidden) marker.classList.add("pos-" + t.marker_pos);
    }
    if (S.asOf && t) {
      var at = G.ms(meta().as_of), k = 0;
      while (k < G.NOW_STAGE && G.ms(t.stages[k].at) <= at) k++;
      S.stage = k;
    } else if (S.pendingStage !== null) {
      S.stage = S.pendingStage;
      S.pendingStage = null;
    }
    renderStage();
    if (playAfterLoad) { playAfterLoad = false; runPlay(); }
  }

  function playButton(on) {
    var b = document.getElementById("graph-play");
    if (!b) return;
    b.textContent = on ? "❚❚" : "▶";
    b.setAttribute("aria-pressed", String(on));
    b.setAttribute("aria-label", on ? ocellio.t("Pause time travel") : ocellio.t("Play time travel"));
  }

  function stopPlay() {
    if (S.playTimer) { clearInterval(S.playTimer); S.playTimer = null; }
    playButton(false);
  }

  function runPlay() {
    if (S.stage >= G.NOW_STAGE) setStage(0);
    playButton(true);
    S.playTimer = setInterval(function () {
      if (S.stage >= G.NOW_STAGE - 1) { setStage(G.NOW_STAGE); stopPlay(); return; }
      setStage(S.stage + 1);
    }, STEP_MS);
  }

  function togglePlay() {
    if (S.playTimer) { stopPlay(); return; }
    if (G.REDUCED) { setStage(G.NOW_STAGE); return; }      // no animation: straight to now
    if (S.asOf) { playAfterLoad = true; leaveAsOf(0); playButton(true); return; }
    runPlay();
  }

  function readLayers() {
    try {
      var raw = JSON.parse(localStorage.getItem(LAYER_KEY) || "{}");
      Object.keys(S.layers).forEach(function (k) {
        if (typeof raw[k] === "boolean") S.layers[k] = raw[k];
      });
    } catch (e) {
      console.warn("ocellio: layers not readable from localStorage", e);
    }
  }

  function applyLayers() {
    var host = document.getElementById("graph-container");
    if (host) {
      host.classList.toggle("no-hulls", !S.layers.hulls);
      host.classList.toggle("no-labels", !S.layers.labels);
    }
    document.querySelectorAll(".layer-pill[data-layer]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(S.layers[b.getAttribute("data-layer")]));
    });
  }

  // Switch a layer, keep it in localStorage and restyle; the caller runs
  // applyFilters (the one place that decides what is on screen).
  function setLayer(k, on) {
    S.layers[k] = on;
    try { localStorage.setItem(LAYER_KEY, JSON.stringify(S.layers)); } catch (e) {
      console.warn("ocellio: layers not storable", e);
    }
    applyLayers();
  }

  function setupLayers() {
    readLayers();
    applyLayers();
    document.querySelectorAll(".layer-pill[data-layer]").forEach(function (b) {
      b.addEventListener("click", function () {
        var k = b.getAttribute("data-layer");
        setLayer(k, !S.layers[k]);
        G.applyFilters();
      });
    });
  }

  function setupTime() {
    var slider = document.getElementById("graph-slider");
    if (slider) slider.addEventListener("input", function () {
      stopPlay();
      setStage(parseInt(slider.value, 10));
    });
    var play = document.getElementById("graph-play");
    if (play) play.addEventListener("click", togglePlay);
    document.addEventListener("keydown", function (e) {
      var tag = (e.target && e.target.tagName) || "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      var cmdk = document.getElementById("cmdk");
      var peekEl = document.getElementById("peek");
      if ((cmdk && !cmdk.hidden) || (peekEl && !peekEl.hidden)) return;
      if (e.key === "ArrowRight" || e.key === "ArrowLeft") {
        e.preventDefault();
        stopPlay();
        setStage(S.stage + (e.key === "ArrowRight" ? 1 : -1));
      } else if (e.key === "Enter" && S.selectedId
                 && !(e.target && e.target.closest && e.target.closest("a, button"))) {
        // a focused link or button (an SVG hull link too: its tagName is
        // lower case) keeps its own Enter
        var n = G.nodeById(S.selectedId);
        if (n) { e.preventDefault(); window.location.assign(G.entityHref(n)); }
      }
    });
    setupLayers();
    updateStand();
  }

  G.updateStand = updateStand;
  G.syncTimeline = syncTimeline;
  G.setStage = setStage;
  G.leaveAsOf = leaveAsOf;
  G.stopPlay = stopPlay;
  G.setLayer = setLayer;
  G.setupTime = setupTime;
})();
