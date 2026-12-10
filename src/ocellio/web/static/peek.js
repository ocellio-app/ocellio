// ocellio UX wave D — peek slide-over: shift-click an entity link to inspect
// it beside the current page; clicks inside the peek navigate within it
// (flat stack with a back arrow). Content is the server-rendered, escaped,
// script-free ?partial=1 fragment — safe for innerHTML under strict CSP.
// Hardened per review: strict /entities/<uuid> href guard (a markdown body
// can carry traversal links like /entities/../tokens), request generation
// guard against out-of-order loads, full-page refusal, cmdk layering.
(function () {
  "use strict";
  var peek = document.getElementById("peek");
  if (!peek) return;
  var body = document.getElementById("peek-body");
  var openLink = document.getElementById("peek-open");
  var backBtn = document.getElementById("peek-back");
  var stack = [];
  var seq = 0;  // request generation — stale responses must not touch state

  var HREF_RE = /^\/entities\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:[?#]|$)/;
  function entityHref(a) {
    var h = a.getAttribute("href") || "";
    return HREF_RE.test(h) ? h : null;
  }
  function cmdkOpen() {
    var c = document.getElementById("cmdk");
    return c && !c.hidden;
  }

  function close() {
    seq++;  // a load still in flight must not reopen the peek
    peek.hidden = true;
    stack = [];
    body.textContent = "";
  }
  function load(href, push) {
    var my = ++seq;
    var url = href.indexOf("?") === -1 ? href + "?partial=1" : href + "&partial=1";
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("nf"); return r.text(); })
      .then(function (html) {
        if (my !== seq) return;  // a newer load/close owns the peek
        // defense in depth: only ever inject the script-free partial, never
        // a full page that slipped through
        if (/<!doctype|<html|<script/i.test(html)) { window.location.assign(href); return; }
        if (push !== false) stack.push(href);
        body.innerHTML = html;  // own server-rendered + escaped fragment
        openLink.href = href;
        backBtn.hidden = stack.length < 2;
        peek.hidden = false;
        peek.scrollTop = 0;
      })
      .catch(function () { if (my === seq) window.location.assign(href); });
  }

  document.addEventListener("click", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    var a = e.target && e.target.closest ? e.target.closest("a[href^=\"/entities/\"]") : null;
    if (!a) {
      if (!peek.hidden && !peek.contains(e.target) && !cmdkOpen()) close();
      return;
    }
    if (a === openLink) { close(); return; }  // "Open as page" navigates
    var href = entityHref(a);
    if (!href) return;  // non-canonical href (e.g. traversal): browser default
    var inPeek = peek.contains(a);
    if (e.shiftKey || inPeek) {
      e.preventDefault();
      load(href);
    }
  });
  backBtn.addEventListener("click", function () {
    stack.pop();
    var prev = stack[stack.length - 1];
    if (prev) load(prev, false); else close();
  });
  document.getElementById("peek-close").addEventListener("click", close);
  document.addEventListener("keydown", function (e) {
    // layering: the cmd-k palette sits above the peek — Escape closes it first
    if (e.key === "Escape" && !peek.hidden && !cmdkOpen()) close();
  });
})();
