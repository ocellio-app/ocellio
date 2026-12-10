// ocellio — /webhooks: CSP-clean [data-copy] buttons for the whk_ token
// shown once. Mirrors the clipboard idiom from codecopy.js/share.js.
// The former github/generic field switch was dropped with the GitHub App.
(function () {
  "use strict";
  function flash(btn) {
    var orig = btn.textContent;
    btn.textContent = ocellio.t("Copied"); btn.classList.add("copied");
    setTimeout(function () { btn.textContent = orig; btn.classList.remove("copied"); }, 1500);
  }
  function wireCopy() {
    var btns = document.querySelectorAll("[data-copy]");
    for (var i = 0; i < btns.length; i++) {
      (function (btn) {
        if (btn.dataset.wired) return; btn.dataset.wired = "1";
        btn.addEventListener("click", function () {
          var text = btn.getAttribute("data-copy") || "";
          function selectFallback() {
            // Without clipboard API (or on error): select the value next to the button
            // so that Cmd/Ctrl-C works — never fail silently
            // on the page that carries the token shown once.
            try {
              var code = btn.previousElementSibling;
              if (!code || !/CODE/.test(code.tagName)) return;
              var range = document.createRange();
              range.selectNodeContents(code);
              var sel = window.getSelection();
              sel.removeAllRanges();
              sel.addRange(range);
            } catch (e) { /* best effort */ }
          }
          if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(function () { flash(btn); }).catch(selectFallback);
          } else {
            selectFallback();
          }
        });
      })(btns[i]);
    }
  }
  function init() { wireCopy(); }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else { init(); }
})();
