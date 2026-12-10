# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub: open the
repository's **Security** tab and choose **Report a vulnerability**. Do not
open a public issue for a security problem.

Include what you found, how to reproduce it, and the version (`/health`
shows `release`). You get an answer within a few days; once a fix is
released, the advisory is published with credit, unless you prefer not to
be named.

## Supported versions

ocellio is in beta. Only the latest release receives security fixes.

## Admin token

`OCELLIO_ADMIN_TOKEN_HASH` holds the SHA-256 of the operator's emergency key;
the token itself stays with the operator, for example in a password manager.

- It opens the first setup (`/bootstrap`, only until an admin has a passkey),
  the full export `/admin/backup` (including the bodies of secret entries and
  users' e-mail addresses) and, only while their flags are on,
  `/admin/auth-reset` and `/admin/db-reset`.
- It never opens `/mcp` or the API, and after the setup never a web session
  without a passkey.
- Keep `OCELLIO_ADMIN_AUTH_RESET_ENABLED` and `OCELLIO_ADMIN_DB_RESET_ENABLED`
  off. With the auth reset on, whoever holds the token can sign everyone out
  and set themselves up as admin. Turn a flag on only for a recovery and off
  again right after.
- Every `/admin/*` call lands in the auth log with endpoint, outcome and IP
  address; refusals are rate-limited.
- To rotate, set the hash of a new token and redeploy: the old token stops
  working at startup.

## Identity issuer

With `OCELLIO_IDENTITY_*` set, ocellio accepts agents created at an identity
issuer. Only bearer tokens with the issuer's prefix are sent there, and only to
an introspection endpoint on the issuer's own origin; ocellio's own tokens
never leave the instance. Such agents get the configured rights ceiling: at
most write, never admin, never a web session. The issuer's service key belongs
in the environment only.

## Scope notes

Self-hosted instances are run by their operators; reports about a specific
installation go to its operator.
