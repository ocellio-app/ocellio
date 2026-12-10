// ocellio — Knowledge: "Recently viewed" (localStorage). Two roles, detected
// by itself from the DOM:
//  (1) On an entity page (body[data-entity-id]) the current entity is pushed
//      to the front of the list (dedupe by id, cap 8, newest first),
//      with the time of the visit as ts (ms since epoch, Puls v3 §7).
//  (2) On the Knowledge page (#wsn-seen-list) the list is rendered and the
//      section made visible.
// Progressive enhancement, CSP-clean: only textContent/createElement,
// never innerHTML — the stored title is user content and is never
// interpreted as HTML.
(function () {
  "use strict";
  var KEY = "ocellio.seen";
  var CAP = 8;

  function load() {
    try {
      var v = JSON.parse(localStorage.getItem(KEY) || "[]");
      return Array.isArray(v) ? v : [];
    } catch (e) { return []; }
  }
  function save(list) {
    try { localStorage.setItem(KEY, JSON.stringify(list)); } catch (e) { /* quota/off */ }
  }

  // (1) enqueue the current entity. The secret gate is SERVER-SIDE:
  //     entity_detail.html renders data-entity-* only `{% if not is_secret %}`.
  //     The client cannot check is_secret reliably (kind alone is not
  //     enough, is_secret_kind lives in the server scope) — if data-entity-id is missing,
  //     simply nothing lands in localStorage. No client gate needed.
  var b = document.body;
  var id = b && b.getAttribute("data-entity-id");
  if (id) {
    var entry = {
      id: id,
      title: b.getAttribute("data-entity-title") || id,
      kind: b.getAttribute("data-entity-kind") || "",
      ts: Date.now()
    };
    var list = load().filter(function (e) { return e && e.id && e.id !== id; });
    list.unshift(entry);
    save(list.slice(0, CAP));
  }

  // (2) render on the Knowledge page: at most five (spec §5.2), row like
  //     "Well connected" (a.wsn-hit.wx-mini, round kind badge), on the right the
  //     time like web/timefmt.fmt_ago — days according to Europe/Berlin.
  var SHOW = 5;
  var host = document.getElementById("wsn-seen-list");
  var sect = document.getElementById("wsn-seen");
  if (!host || !sect) return;
  var items = load().filter(function (e) { return e && e.id; }).slice(0, SHOW);
  if (!items.length) return;

  var initials = {};
  try { initials = JSON.parse(sect.getAttribute("data-initials") || "{}"); } catch (e) {
    console.warn("wissen: data-initials unreadable", e);
  }
  var DAY = new Intl.DateTimeFormat("de-DE", { timeZone: "Europe/Berlin",
    year: "numeric", month: "2-digit", day: "2-digit" });

  function berlinDay(ms) {
    var p = {};
    DAY.formatToParts(new Date(ms)).forEach(function (x) { p[x.type] = x.value; });
    return { y: +p.year, m: +p.month, d: +p.day, dd: p.day, mm: p.month,
             utc: Date.UTC(+p.year, +p.month - 1, +p.day) };
  }
  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  // Same labels as the server (timefmt.fmt_ago / fmt_day): 27.11. or 27 Nov.
  function ago(ts, now) {
    var secs = (now - ts) / 1000;
    if (secs < 90) return ocellio.t("just now");
    if (secs < 3600) return ocellio.t("%(n)s min ago", { n: Math.floor(secs / 60) });
    if (secs < 86400) return ocellio.t("%(n)s h ago", { n: Math.floor(secs / 3600) });
    var day = berlinDay(ts), today = berlinDay(now);
    if (today.utc - day.utc === 86400000) return ocellio.t("yesterday");
    var year = day.y === today.y ? "" : day.y;
    if (ocellio.lang === "de") return day.dd + "." + day.mm + "." + year;
    return day.d + " " + MONTHS[day.m - 1] + (year ? " " + year : "");
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  var now = Date.now();
  items.forEach(function (e) {
    var kind = e.kind || "";
    var slug = kind.toLowerCase().replace(/[^a-z_-]/g, "") || "concept";
    var a = el("a", "wsn-hit wx-mini");
    a.href = "/entities/" + encodeURIComponent(e.id);
    var badge = el("span", "kb wx-kb22 k-" + slug,
                   initials[kind] || (kind || "?").charAt(0).toUpperCase());
    badge.setAttribute("aria-hidden", "true");
    var title = el("span", "wx-mini-title", e.title || e.id);
    title.title = e.title || e.id;
    a.appendChild(badge);
    a.appendChild(title);
    a.appendChild(el("span", "wx-mini-right", typeof e.ts === "number" ? ago(e.ts, now) : ""));
    host.appendChild(a);
  });
  sect.hidden = false;
})();
