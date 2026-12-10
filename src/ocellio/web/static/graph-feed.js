// ocellio — graph view, module 8/9: the sidebar "Was sich bewegt hat"
// (Graph v3, Spec §5.6, a47). /api/graph/moved delivers the pulse feed
// groups since the visit marker; a row shows the event icon, the title,
// "{actor} {verb} · ● {project}" and the time. A click selects the node on
// "now" — or, when it is not in this view, re-roots the ego graph on it.
// A row without node_id (its node is archived, review a47) has no click
// target and renders as plain text.
// The search field above filters the rows; empty states name the reason
// and offer the way back.
(function () {
  "use strict";
  var G = window.ocellioGraph;
  var S = G.state;
  var ICON = { created: "＋", updated: "～", linked: "⊕", merged: "⇥",
               reverted: "↶", archived: "▣", pushed: "⇡" };

  function text(tag, cls, value) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (value !== undefined) e.textContent = value;
    return e;
  }

  function select(g) {
    G.stopPlay();
    var id = g.node_id;
    if (!id) return;
    var n = G.nodeById(id);
    var i = n ? S.view.nodes.indexOf(n) : -1;
    if (S.asOf || !n) {
      // leave a fixed point in time / a view without the node: reload
      // around it on "now", the panel opens once it is drawn
      S.asOf = "";
      S.stage = G.NOW_STAGE;
      S.pendingSelectId = id;
      if (!n) { S.currentContext = ""; resetContextSelect(); }
      G.refocusTo(n ? S.focusId : id);
      return;
    }
    G.setStage(G.NOW_STAGE);
    if (!S.view.nodeOn[i]) {
      // hidden by a filter or layer: show the full picture again — the
      // layer "Quiet nodes" too (review a47: the panel opened for a node
      // that stayed invisible)
      resetFilters();
      if (n.quiet === true) G.setLayer("quiet", true);
      G.applyFilters();
    }
    if (!S.view.nodeOn[i]) { S.pendingSelectId = id; G.refocusTo(id); return; }
    G.openPanel(n);
  }

  function resetContextSelect() {
    var sel = document.getElementById("graph-context-filter");
    if (sel) sel.value = "";
  }

  function resetFilters() {
    document.querySelectorAll("[data-kind-filter], [data-relation-filter]").forEach(function (cb) {
      cb.checked = true;
    });
  }

  function row(g) {
    var b = text(g.node_id ? "button" : "div",
                 "gm-row" + (g.pj_idx !== null && g.pj_idx !== undefined ? " pjb-" + g.pj_idx : "")
                 + (g.node_id ? "" : " is-static"));
    if (g.node_id) b.type = "button";
    b.appendChild(text("span", "ev-ico gm-ico ev-" + g.type_group, ICON[g.type_group] || "•"))
      .setAttribute("aria-hidden", "true");
    var body = text("span", "gm-body");
    var title = text("span", "gm-row-title", g.title || "(ohne Titel)");
    title.title = g.title || "";
    body.appendChild(title);
    var line = text("span", "gm-row-meta");
    line.appendChild(text("b", "", g.actor_label));
    line.appendChild(document.createTextNode(" " + g.verb));
    if (g.project_title) {
      line.appendChild(document.createTextNode(" · "));
      var pj = line.appendChild(text("span", "gm-pj"));
      pj.appendChild(text("span", "gm-pj-dot", "●")).setAttribute("aria-hidden", "true");
      pj.appendChild(document.createTextNode(" " + g.project_title));
    }
    body.appendChild(line);
    b.appendChild(body);
    b.appendChild(text("span", "gm-rel", g.rel));
    if (g.node_id) b.addEventListener("click", function () { select(g); });
    return b;
  }

  function emptyState(list, message, action, onAction) {
    var box = text("div", "gm-empty");
    box.appendChild(text("p", "", message));
    if (action) {
      var btn = text("button", "gm-reset", action);
      btn.type = "button";
      btn.addEventListener("click", onAction);
      box.appendChild(btn);
    }
    list.appendChild(box);
  }

  function renderFeed(filter) {
    var list = document.getElementById("graph-feed-list");
    if (!list) return;
    while (list.firstChild) list.removeChild(list.firstChild);
    var data = S.moved;
    if (!data) return;
    var fl = (filter || "").trim().toLowerCase();
    var shown = 0;
    data.groups.forEach(function (g) {
      var hay = [g.title, g.actor_label, g.verb, g.project_title || ""].join(" ").toLowerCase();
      if (fl && hay.indexOf(fl) === -1) return;
      shown++;
      list.appendChild(row(g));
    });
    if (!data.groups.length) {
      emptyState(list, data.since ? ocellio.t("Nothing has moved since your last visit.")
                                  : ocellio.t("Nothing has moved in the last 14 days."));
    } else if (!shown) {
      emptyState(list, ocellio.t("No events for “%(q)s”.", { q: filter.trim() }),
                 ocellio.t("Clear search"), function () {
        var search = document.getElementById("graph-feed-search");
        if (search) { search.value = ""; search.focus(); }
        renderFeed("");
      });
    } else if (data.hidden_n && !fl) {
      var more = text("a", "gm-more", "+" + ocellio.tn("%(num)s older group in Pulse",
                                                       "%(num)s older groups in Pulse",
                                                       data.hidden_n));
      more.href = "/pulse";
      list.appendChild(more);
    }
  }

  function loadMoved() {
    fetch("/api/graph/moved", { credentials: "same-origin" })
      .then(function (r) {
        if (!r.ok) throw new Error("HTTP " + r.status);
        return r.json();
      })
      .then(function (d) {
        S.moved = d;
        var since = document.getElementById("graph-feed-since");
        if (since) since.textContent = d.label || "";
        var search = document.getElementById("graph-feed-search");
        renderFeed(search ? search.value : "");
      })
      .catch(function (e) {
        // no error text in the UI (Spec §6): the list just stays empty
        console.warn("ocellio: /api/graph/moved not loaded", e);
      });
  }

  function setupFeed() {
    var search = document.getElementById("graph-feed-search");
    if (search) search.addEventListener("input", function () { renderFeed(search.value); });
    loadMoved();
  }

  G.renderFeed = renderFeed;
  G.setupFeed = setupFeed;
})();
