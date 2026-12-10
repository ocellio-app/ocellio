// ocellio S4 — copy buttons on rendered code blocks. CSP-clean external script
// (no inline JS). Mirrors the share.js copy idiom: Clipboard API with a text-
// selection fallback (Clipboard needs a secure context) + a "Kopiert" flash.
// Labels German since Puls v3 a44 (WP-4 F009, entity page).
(function () {
  "use strict";

  function copyText(text, btn) {
    var original = ocellio.t("Copy");
    function flash() {
      btn.textContent = ocellio.t("Copied");
      btn.classList.add("copied");
      setTimeout(function () {
        btn.textContent = original;
        btn.classList.remove("copied");
      }, 1500);
    }
    function selectFallback() {
      try {
        var code = btn.parentElement.querySelector("code") || btn.parentElement;
        var range = document.createRange();
        range.selectNodeContents(code);
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      } catch (e) { /* ignore — best effort */ }
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(flash).catch(selectFallback);
    } else {
      selectFallback();
    }
  }

  function wire() {
    var blocks = document.querySelectorAll(".markdown-body pre");
    for (var i = 0; i < blocks.length; i++) {
      var pre = blocks[i];
      if (pre.querySelector(".copy-btn")) continue;   // idempotent
      var code = pre.querySelector("code");
      var text = code ? code.innerText : pre.innerText;
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-btn";
      btn.textContent = ocellio.t("Copy");
      btn.setAttribute("aria-label", ocellio.t("Copy code to the clipboard"));
      (function (t, b) {
        b.addEventListener("click", function () { copyText(t, b); });
      })(text, btn);
      pre.appendChild(btn);
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", wire);
  } else {
    wire();
  }
})();
