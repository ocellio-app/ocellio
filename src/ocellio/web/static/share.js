// ocellio S4 — inline entity share creation (step-up passkey) + three format
// variants. CSP-clean (external file, no inline JS; DOM built via createElement/
// textContent so no value is ever assigned through innerHTML). Ported 1:1 from
// plexus v1 (src/ui/pages/entity.ts share flow), rebranded. The only behavioural
// difference vs v1: ocellio's /shares/step-up/begin returns the WebAuthn options
// at the top level (not wrapped in {options}).
(function () {
  "use strict";

  function b64urlToBuf(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    const pad = s.length % 4 ? "=".repeat(4 - (s.length % 4)) : "";
    const bin = atob(s + pad);
    const buf = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    return buf.buffer;
  }
  function bufToB64url(buf) {
    const bytes = new Uint8Array(buf);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function getCookie(name) {
    const m = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
    return m ? decodeURIComponent(m[1]) : "";
  }
  async function postJSON(url, body) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": getCookie("ocellio_csrf") },
      body: JSON.stringify(body),
    });
  }
  function prepGetOptions(o) {
    o.challenge = b64urlToBuf(o.challenge);
    if (Array.isArray(o.allowCredentials)) {
      o.allowCredentials = o.allowCredentials.map(function (c) {
        return Object.assign({}, c, { id: b64urlToBuf(c.id) });
      });
    }
    return o;
  }
  function serializeAssertion(cred) {
    return {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64url(cred.response.clientDataJSON),
        authenticatorData: bufToB64url(cred.response.authenticatorData),
        signature: bufToB64url(cred.response.signature),
        userHandle: cred.response.userHandle ? bufToB64url(cred.response.userHandle) : null,
      },
      clientExtensionResults: cred.getClientExtensionResults(),
    };
  }

  const statusEl = function () { return document.getElementById("share-status"); };
  const resultEl = function () { return document.getElementById("share-result"); };
  const errorEl = function () { return document.getElementById("share-error"); };

  function showStatus(msg) {
    const s = statusEl(); if (s) { s.hidden = false; s.textContent = msg; }
    const r = resultEl(); if (r) r.hidden = true;
    const e = errorEl(); if (e) { e.hidden = true; e.textContent = ""; }
  }
  function showError(msg) {
    const s = statusEl(); if (s) s.hidden = true;
    const r = resultEl(); if (r) r.hidden = true;
    const e = errorEl(); if (e) { e.hidden = false; e.textContent = "Error: " + msg; }
  }

  // Copy helper with visual "Copied" feedback. Clipboard API needs a secure
  // context (HTTPS in prod); falls back to text selection so Cmd/Ctrl+C still works.
  function copyToClipboard(text, btn) {
    function flash() {
      const original = btn.getAttribute("data-label") || btn.textContent;
      btn.setAttribute("data-label", original);
      btn.textContent = ocellio.t("Copied");
      btn.classList.add("copied");
      setTimeout(function () { btn.textContent = original; btn.classList.remove("copied"); }, 1500);
    }
    function selectFallback() {
      const urlEl = btn.parentNode.querySelector(".share-link-url");
      if (urlEl) {
        const range = document.createRange();
        range.selectNodeContents(urlEl);
        const sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
      }
      btn.textContent = "Selected — Cmd+C";
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(flash).catch(selectFallback);
    } else {
      selectFallback();
    }
  }

  // One share-link row: label + sublabel + boxed URL + copy button.
  function buildLinkRow(labelText, sublabelText, url) {
    const row = document.createElement("div");
    row.className = "share-link-row";

    const labelWrap = document.createElement("div");
    labelWrap.className = "share-link-row-label";
    const strong = document.createElement("strong");
    strong.textContent = labelText;
    labelWrap.appendChild(strong);
    const sub = document.createElement("span");
    sub.textContent = sublabelText;
    labelWrap.appendChild(sub);
    row.appendChild(labelWrap);

    const box = document.createElement("div");
    box.className = "share-link-box";
    const urlEl = document.createElement("code");
    urlEl.className = "share-link-url";
    urlEl.textContent = url;
    box.appendChild(urlEl);
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "share-copy-btn";
    copy.textContent = ocellio.t("Copy");
    copy.addEventListener("click", function () { copyToClipboard(url, copy); });
    box.appendChild(copy);
    row.appendChild(box);
    return row;
  }

  function showSuccess(url, expiresAt) {
    const s = statusEl(); if (s) s.hidden = true;
    const e = errorEl(); if (e) { e.hidden = true; e.textContent = ""; }
    const r = resultEl();
    if (!r) return;
    r.hidden = false;
    while (r.firstChild) r.removeChild(r.firstChild);

    const strong = document.createElement("strong");
    strong.textContent = ocellio.t("Share link created");
    r.appendChild(strong);

    const note = document.createElement("p");
    note.className = "muted share-note";
    note.textContent = ocellio.t("One-time use. Three variants for humans, LLMs and the command line — all share the same token, only the format differs.");
    r.appendChild(note);

    // The three variant URLs append the query params parsed in share_formats.py.
    const sep = url.indexOf("?") === -1 ? "?" : "&";
    r.appendChild(buildLinkRow("HTML", ocellio.t("Browser, page layout"), url));
    r.appendChild(buildLinkRow("Markdown", "LLM / terminal (glow)", url + sep + "raw"));
    r.appendChild(buildLinkRow("JSON", "CLI / jq / pipes", url + sep + "raw=json"));

    if (expiresAt) {
      const meta = document.createElement("p");
      meta.className = "muted share-expiry";
      meta.textContent = ocellio.t("Expires: %(when)s", { when: expiresAt });
      r.appendChild(meta);
    }
  }

  async function createInlineShare(btn) {
    const entityId = btn.getAttribute("data-entity-id");
    btn.disabled = true;
    try {
      showStatus(ocellio.t("Loading the passkey challenge…"));
      const beginResp = await postJSON("/shares/step-up/begin", { entity_id: entityId });
      if (!beginResp.ok) {
        const e = await beginResp.json().catch(function () { return {}; });
        showError(e.message || e.error || ocellio.t("The passkey confirmation could not start."));
        return;
      }
      const options = prepGetOptions(await beginResp.json());
      showStatus(ocellio.t("Confirm with your passkey…"));
      const cred = await navigator.credentials.get({ publicKey: options });
      const finishResp = await postJSON("/shares/step-up/finish", {
        entity_id: entityId,
        response: serializeAssertion(cred),
      });
      if (!finishResp.ok) {
        const e = await finishResp.json().catch(function () { return {}; });
        showError(e.message || e.error || ocellio.t("Creating the share link failed."));
        return;
      }
      const data = await finishResp.json();
      showSuccess(data.share.url, data.share.expires_at);
    } catch (e) {
      showError(e && e.message ? e.message : String(e));
    } finally {
      btn.disabled = false;
    }
  }

  function wire() {
    const btn = document.getElementById("share-entity-btn");
    if (btn) btn.addEventListener("click", function () { createInlineShare(btn); });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", wire);
  } else {
    wire();
  }
})();
