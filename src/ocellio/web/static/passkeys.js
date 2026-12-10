// ocellio S4 — register an additional passkey from /passkeys, + confirm-guard
// for delete forms (CSP-clean: no inline handlers). Reuses the register flow.
(function () {
  "use strict";

  function b64urlToBuf(s) {
    s = s.replace(/-/g, "+").replace(/_/g, "/");
    var pad = s.length % 4 ? "=".repeat(4 - (s.length % 4)) : "";
    var bin = atob(s + pad), buf = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) buf[i] = bin.charCodeAt(i);
    return buf.buffer;
  }
  function bufToB64url(buf) {
    var b = new Uint8Array(buf), s = "";
    for (var i = 0; i < b.length; i++) s += String.fromCharCode(b[i]);
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  function getCookie(n) {
    var m = document.cookie.match(new RegExp("(?:^|; )" + n + "=([^;]*)"));
    return m ? decodeURIComponent(m[1]) : "";
  }
  async function postJSON(url, body, headers) {
    return fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: Object.assign({ "Content-Type": "application/json" }, headers || {}),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  }
  function prepCreate(o) {
    o.challenge = b64urlToBuf(o.challenge);
    if (o.user && o.user.id) o.user.id = b64urlToBuf(o.user.id);
    if (Array.isArray(o.excludeCredentials)) {
      o.excludeCredentials = o.excludeCredentials.map(function (c) {
        return Object.assign({}, c, { id: b64urlToBuf(c.id) });
      });
    }
    return o;
  }
  function serializeAttestation(cred) {
    var r = cred.response;
    var out = {
      id: cred.id, rawId: bufToB64url(cred.rawId), type: cred.type,
      response: { clientDataJSON: bufToB64url(r.clientDataJSON),
                  attestationObject: bufToB64url(r.attestationObject) },
      clientExtensionResults: cred.getClientExtensionResults(),
    };
    if (typeof r.getTransports === "function") out.response.transports = r.getTransports();
    return out;
  }
  function err(msg) { var e = document.getElementById("passkey-error"); if (e) e.textContent = msg; }

  async function addPasskey() {
    err("");
    var begin = await postJSON("/auth/passkey/register/begin", undefined);
    if (!begin.ok) {
      var b = await begin.json().catch(function () { return {}; });
      throw new Error(b.detail === "max_passkeys" ? ocellio.t("Maximum of 3 passkeys reached.")
                                                 : ocellio.t("Could not start the registration."));
    }
    var options = prepCreate(await begin.json());
    var cred = await navigator.credentials.create({ publicKey: options });
    var fin = await postJSON("/auth/passkey/register/finish", serializeAttestation(cred),
                             { "X-CSRF-Token": getCookie("ocellio_csrf") });
    if (!fin.ok) throw new Error(ocellio.t("Registration failed."));
    window.location.reload();
  }

  function wire() {
    var btn = document.getElementById("passkey-add-btn");
    if (btn) btn.addEventListener("click", async function () {
      btn.disabled = true;
      try { await addPasskey(); } catch (e) { err(e.message || String(e)); btn.disabled = false; }
    });
    // CSP-clean confirm guard for delete forms.
    document.querySelectorAll("form.confirm-form").forEach(function (f) {
      f.addEventListener("submit", function (ev) {
        if (!window.confirm(f.getAttribute("data-confirm") || ocellio.t("Are you sure?"))) ev.preventDefault();
      });
    });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire);
  else wire();
})();
