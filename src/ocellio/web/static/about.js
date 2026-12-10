// Settings → About (task 06b1aa53): "Copy diagnostics" fetches the admin JSON
// and puts it on the clipboard. CSP-clean external script (no inline JS);
// without the Clipboard API (no secure context) the JSON link next to it opens.
(function () {
  "use strict";
  var btn = document.querySelector("[data-copy-url]");
  if (!btn) return;
  var label = btn.textContent;
  btn.addEventListener("click", function () {
    var url = btn.getAttribute("data-copy-url");
    if (!(navigator.clipboard && navigator.clipboard.writeText)) {
      window.location.href = url;
      return;
    }
    fetch(url, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.text(); })
      .then(function (text) { return navigator.clipboard.writeText(text); })
      .then(function () {
        btn.textContent = btn.getAttribute("data-done");
        setTimeout(function () { btn.textContent = label; }, 1500);
      })
      .catch(function () { window.location.href = url; });
  });
})();
