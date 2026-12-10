// ocellio S4 — passkey login + first-passkey bootstrap + onboarding enrollment.
// CSP-clean (no inline JS).
(function () {
  "use strict";

  const script = document.currentScript;
  const MODE = (script && script.dataset.mode) || "login";
  const NEXT = (script && script.dataset.next) || "/";

  // ---- base64url <-> ArrayBuffer ----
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
  function showError(msg) {
    const el = document.getElementById("login-error");
    if (el) el.textContent = msg;
  }

  async function postJSON(url, body, headers) {
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: Object.assign({ "Content-Type": "application/json" }, headers || {}),
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    return resp;
  }

  // Decode request (login) options for navigator.credentials.get
  function prepGetOptions(o) {
    o.challenge = b64urlToBuf(o.challenge);
    if (Array.isArray(o.allowCredentials)) {
      o.allowCredentials = o.allowCredentials.map(function (c) {
        return Object.assign({}, c, { id: b64urlToBuf(c.id) });
      });
    }
    return o;
  }
  // Decode creation (register) options for navigator.credentials.create
  function prepCreateOptions(o) {
    o.challenge = b64urlToBuf(o.challenge);
    if (o.user && o.user.id) o.user.id = b64urlToBuf(o.user.id);
    if (Array.isArray(o.excludeCredentials)) {
      o.excludeCredentials = o.excludeCredentials.map(function (c) {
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

  function serializeAttestation(cred) {
    const r = cred.response;
    const out = {
      id: cred.id,
      rawId: bufToB64url(cred.rawId),
      type: cred.type,
      response: {
        clientDataJSON: bufToB64url(r.clientDataJSON),
        attestationObject: bufToB64url(r.attestationObject),
      },
      clientExtensionResults: cred.getClientExtensionResults(),
    };
    if (typeof r.getTransports === "function") {
      out.response.transports = r.getTransports();
    }
    return out;
  }

  async function doLogin() {
    // Usernameless: no email/body. The authenticator presents discoverable
    // credentials; the user is resolved server-side from the chosen credential.
    const beginResp = await postJSON("/auth/passkey/login/begin", undefined);
    if (!beginResp.ok) throw new Error(ocellio.t("Could not start sign-in."));
    const options = prepGetOptions(await beginResp.json());
    const cred = await navigator.credentials.get({ publicKey: options });
    const finishResp = await postJSON("/auth/passkey/login/finish", serializeAssertion(cred));
    if (!finishResp.ok) throw new Error(ocellio.t("Sign-in failed."));
    window.location.assign(NEXT && NEXT.startsWith("/") ? NEXT : "/dashboard");
  }

  function bootstrapStatus(msg) {
    const el = document.getElementById("bootstrap-status");
    if (el) { el.hidden = !msg; el.textContent = msg || ""; }
  }

  async function doBootstrap(adminToken) {
    // Step 1: verify the admin token + mint the setup session.
    bootstrapStatus(ocellio.t("Step 1/3 — verifying the code…"));
    const sessResp = await postJSON("/bootstrap/session", undefined, {
      Authorization: "Bearer " + adminToken,
    });
    if (sessResp.status === 403) {
      throw new Error(
        ocellio.t("Setup is already complete. Sign in at /login with your passkey.")
      );
    }
    if (!sessResp.ok) {
      throw new Error(
        ocellio.t("The code was not accepted. Use the setup code from the server log (docker compose logs app) or the admin token whose hash is configured as OCELLIO_ADMIN_TOKEN_HASH.")
      );
    }
    // Step 2: register the first passkey (browser prompt).
    bootstrapStatus(ocellio.t("Step 2/3 — token accepted. Your browser now asks for a passkey (Touch ID / Face ID / security key)…"));
    const beginResp = await postJSON("/auth/passkey/register/begin", undefined);
    if (!beginResp.ok) throw new Error(ocellio.t("Could not start passkey registration — reload and try again."));
    const options = prepCreateOptions(await beginResp.json());
    const cred = await navigator.credentials.create({ publicKey: options });
    bootstrapStatus(ocellio.t("Step 3/3 — saving the passkey…"));
    const finishResp = await postJSON(
      "/auth/passkey/register/finish",
      serializeAttestation(cred),
      { "X-CSRF-Token": getCookie("ocellio_csrf") }
    );
    if (!finishResp.ok) throw new Error(ocellio.t("Saving the passkey failed — reload and try again."));
    // Setup session is live — straight to the dashboard. (Future sign-ins:
    // same pt_ admin token at /login, then one passkey tap.)
    bootstrapStatus(ocellio.t("Done — opening ocellio…"));
    window.location.assign("/dashboard");
  }

  async function doEnroll() {
    // Onboarding (v1 parity): pending-auth cookie gates begin/finish. On
    // success the invitation token is rotated and the new one shown ONCE.
    const beginResp = await postJSON("/auth/passkey/enroll/begin", undefined);
    if (!beginResp.ok) throw new Error(ocellio.t("Could not start passkey registration."));
    const options = prepCreateOptions(await beginResp.json());
    const cred = await navigator.credentials.create({ publicKey: options });
    const finishResp = await postJSON(
      "/auth/passkey/enroll/finish",
      serializeAttestation(cred),
      { "X-CSRF-Token": getCookie("ocellio_csrf") }
    );
    if (!finishResp.ok) throw new Error(ocellio.t("Passkey registration failed."));
    const data = await finishResp.json();
    if (data.newToken) {
      const section = document.getElementById("enroll-section");
      const reveal = document.getElementById("token-reveal");
      const code = document.getElementById("new-token");
      if (code) code.textContent = data.newToken;
      if (section) section.hidden = true;
      if (reveal) reveal.hidden = false;
    } else {
      window.location.assign(data.redirect || "/login");
    }
  }

  function wire() {
    if (MODE === "enroll") {
      const btn = document.getElementById("enroll-btn");
      if (btn) {
        btn.addEventListener("click", async function () {
          showError("");
          btn.disabled = true;
          try {
            await doEnroll();
          } catch (e) {
            showError(e.message || String(e));
            btn.disabled = false;
          }
        });
      }
      const cont = document.getElementById("enroll-continue");
      if (cont) {
        cont.addEventListener("click", function () {
          window.location.assign("/login");
        });
      }
    } else if (MODE === "register") {
      const btn = document.getElementById("bootstrap-btn");
      const form = document.getElementById("bootstrap-form");
      const handler = async function (ev) {
        ev.preventDefault();
        showError("");
        const token = (document.getElementById("admin-token") || {}).value || "";
        try {
          await doBootstrap(token.trim());
        } catch (e) {
          bootstrapStatus("");
          showError(e.message || String(e));
        }
      };
      if (form) form.addEventListener("submit", handler);
      if (btn) btn.addEventListener("click", handler);
    } else if (MODE === "passkey") {
      // v1 'passkey' confirm mode: auto-trigger after 300ms, button as retry.
      const btn = document.getElementById("passkey-auth");
      if (btn) {
        const tryAuth = async function () {
          showError("");
          btn.disabled = true;
          btn.textContent = ocellio.t("Waiting for the passkey…");
          try {
            await doLogin();
          } catch (e) {
            showError(e.message || String(e));
            btn.disabled = false;
            btn.textContent = ocellio.t("Try again");
          }
        };
        btn.addEventListener("click", tryAuth);
        setTimeout(tryAuth, 300);
      }
    } else {
      // 'initial' mode: the passkey button (#login-btn, usernameless — task
      // 06ad32b8-f988) above the token form, which needs no JS.
      const btn = document.getElementById("login-btn");
      if (btn) {
        btn.addEventListener("click", async function () {
          showError("");
          btn.disabled = true;
          try {
            await doLogin();
          } catch (e) {
            showError(e.message || String(e));
            btn.disabled = false;
          }
        });
      }
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", wire);
  } else {
    wire();
  }
})();
