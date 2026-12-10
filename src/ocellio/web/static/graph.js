// ocellio — graph view, module 9/9: init. Loads last (graph.html); the other
// graph-*.js modules have registered themselves on window.ocellioGraph by then
// (overview in graph-core.js). Nothing here starts the time travel: Play runs
// by click only (ADR G1).
(function () {
  "use strict";
  var G = window.ocellioGraph;

  function init() {
    G.setupTime();
    G.loadGraph();
    G.setupFilters();
    G.setupPanel();
    G.setupFeed();
    G.setupLegend();
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
