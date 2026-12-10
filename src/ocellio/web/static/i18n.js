// ocellio — UI text for the browser scripts (task 06b09311).
// The page loads the catalog of its language first: /i18n/<version>/<lang>.js
// sets window.ocellioI18n (web/i18n_js.py). English needs none, every message
// is its own English text. Mark text with ocellio.t("…") / ocellio.tn(…) so
// the extraction finds it; placeholders use the Python form %(name)s.
(function () {
  "use strict";
  var cat = window.ocellioI18n || {};
  var oc = window.ocellio = window.ocellio || {};

  function fill(s, vars) {
    if (!vars) return s;
    return s.replace(/%\((\w+)\)s/g, function (m, k) {
      return Object.prototype.hasOwnProperty.call(vars, k) ? String(vars[k]) : m;
    });
  }

  oc.lang = document.documentElement.getAttribute("lang") || "en";

  oc.t = function (msg, vars) {
    var s = cat[msg];
    return fill(typeof s === "string" && s ? s : msg, vars);
  };

  // German and English share the plural rule: one form for 1, one for the rest.
  oc.tn = function (singular, plural, n, vars) {
    var v = { num: n };
    if (vars) Object.keys(vars).forEach(function (k) { v[k] = vars[k]; });
    var forms = cat[singular];
    var s = Array.isArray(forms) ? forms[n === 1 ? 0 : 1] : (n === 1 ? singular : plural);
    return fill(s, v);
  };

  // Shorten content to n characters (code points, so no emoji or rare CJK
  // character is cut in half) and add "…" when it was longer.
  oc.clip = function (text, n) {
    var chars = Array.from(text || "");
    return chars.length > n ? chars.slice(0, n - 1).join("") + "…" : chars.join("");
  };

  // Numbers with the separator of the UI language ("1,038" / "1.038").
  oc.num = function (n) {
    return Number(n).toLocaleString(oc.lang === "de" ? "de-DE" : "en-US");
  };
})();
