# Personal OAuth for AlienXFile MCP

AlienXFile uses a single-owner OAuth 2.1 authorization server so MCP clients can obtain scoped tokens without sharing a static API key. There is no public signup, email delivery, password reset, or multi-user account system.

## Components

| Component | Purpose |
| --- | --- |
| `oauth/constants.py` | Scope names and `OAUTH_SCHEMA` tables. |
| `oauth/security.py` | Argon2id owner passwords, token hashing, PKCE S256, CSRF, redirect/CIMD validation. |
| `oauth/store.py` | Clients, consents, sessions, authorization codes, access/refresh tokens, rotation, revocation. |
| `oauth/metadata.py` | Authorization-server and protected-resource metadata, `WWW-Authenticate` challenges. |
| `oauth/blueprint.py` | Discovery, registration, authorize, consent, token, revoke, login, account routes. |

OAuth tables are created by the existing `flask --app flask_app init-db` command and by SQLite's lazy schema setup. No extra migration command is required.

## Flow

1. A client reads `/.well-known/oauth-protected-resource` and is directed to `/.well-known/oauth-authorization-server`.
2. The client registers through `POST /oauth/register`, or uses an HTTPS client ID whose metadata document lists its redirect URIs.
3. `GET /oauth/authorize` validates `client_id`, an exactly registered `redirect_uri`, `response_type=code`, PKCE S256, scopes, and the requested `resource`.
4. If no owner session exists, the browser signs in at `/login` with CSRF protection and a per-IP/per-username rate limit.
5. The consent screen lists the exact client, redirect URI, and scopes. Approval is a CSRF-protected POST.
6. The authorization code is returned to the registered redirect URI with `state` and `iss`.
7. `POST /oauth/token` verifies the client, redirect URI, PKCE verifier, code lifetime, one-time use, consent, and resource audience before issuing opaque access/refresh tokens.
8. Refresh tokens rotate on every use. Replaying an old refresh token revokes the entire token family.
9. Owners can revoke a client from `/account`, which removes the consent and revokes its tokens.

## Security properties

- Access tokens, refresh tokens, authorization codes, client secrets, and owner sessions are stored only as SHA-256 hashes.
- Owner passwords are hashed with Argon2id (`time_cost=3`, 64 MiB memory). The CLI reads without echo.
- Access tokens are audience-bound to `OAUTH_AUDIENCE` (default `<issuer>/mcp`).
- Every OAuth request is rate limited per IP in a separate bucket. Login also has a per-username database bucket.
- OAuth responses and pages use `Cache-Control: no-store` and `X-Robots-Tag: noindex`.
- Owner session cookies are `HttpOnly`, `SameSite=Lax`, and `Secure` when `OAUTH_COOKIE_SECURE=1`.
- Authorization errors are redirected only after the redirect URI is confirmed to belong to the client.
- `next` redirects after login accept only local paths; absolute, protocol-relative, backslash, and control-character variants fall back to `/account`.
- Dynamic registration and CIMD requests are bounded and rate limited; CIMD URLs require HTTPS, a path, port 443, public DNS, no credentials/query/fragment, and a matching `client_id`.
- MCP tools enforce scopes independently: `alienxfile:write` for writes, `alienxfile:read` for reads, and `alienxfile:admin` as a superset.

## Scopes

| Scope | Use |
| --- | --- |
| `alienxfile:read` | Read shares and check share metadata. |
| `alienxfile:write` | Create text and file shares. |
| `alienxfile:delete` | Reserved for future deletion-capable tools; no MCP tool currently exposes deletion. |
| `alienxfile:admin` | Superset used for owner/admin clients and future account operations. |

The default grant is `alienxfile:read alienxfile:write`. A client registered with a narrower scope cannot request more during authorization or refresh.

## Compatibility notes

- OAuth access tokens are opaque, not JWTs. Clients must treat them as bearer strings and use the discovery/token endpoints.
- Some client guides recommend non-rotating refresh tokens. This server rotates and rejects reuse; if a client does not persist the new refresh token it must reauthorize.
- Client UI labels differ across ChatGPT, Claude, Gemini, and generic MCP clients. Use the discovery URLs and standard endpoints rather than hardcoding a vendor flow.
- The issuer must remain stable. Changing `OAUTH_ISSUER` or `OAUTH_AUDIENCE` invalidates existing tokens and discovery URLs.

## Configuration and defaults

OAuth ships **disabled**. Every route answers `404` until it is turned on, and `503` while the
owner account is unconfigured, so merging the feature changes nothing for an existing deployment.

| Variable | Default | Effect |
| --- | --- | --- |
| `ALIENX_OAUTH_ENABLED` | `0` (**off**) | Enables the authorization server. Every OAuth route is `404` while unset. |
| `OWNER_PASSWORD_HASH` | unset | Argon2 hash of the owner password. Routes answer `503` until set; a non-Argon2 value logs a warning and leaves the account disabled. |
| `SECRET_KEY` | random per process | Signs OAuth CSRF tokens and login cookies. **Required** when OAuth is enabled; startup fails with a clear error if missing. The random fallback differs per Gunicorn worker and resets on restart, so it is development-only. |
| `OWNER_USERNAME` | `owner` | Owner login name. |
| `OAUTH_ISSUER` | `ALIENX_PUBLIC_BASE_URL`, else the site URL | Must be an absolute origin, HTTPS outside localhost. Only validated when OAuth is enabled. |
| `OAUTH_AUDIENCE` | `<issuer>/mcp` | Resource identifier in tokens and metadata. |
| `MCP_OAUTH_ENABLED` | `1` | OAuth is MCP's primary credential once an owner account exists. |
| `MCP_API_KEY` | unset | Static admin fallback. Still fully supported. |
| `MCP_ALLOW_ANONYMOUS` | `0` (**off**) | Development only. Without it, and without `OWNER_PASSWORD_HASH` or `MCP_API_KEY`, `POST /mcp` answers `503` rather than serving anonymous traffic. |
| `OAUTH_ACCESS_TOKEN_TTL` | `900` | Access token lifetime (seconds). |
| `OAUTH_REFRESH_TOKEN_TTL` | `2592000` | Refresh token lifetime. |
| `OAUTH_CODE_TTL` | `300` | Authorization code lifetime. |
| `OAUTH_SESSION_TTL` | `43200` | Owner session lifetime. |
| `OAUTH_LOGIN_WINDOW` | `900` | Login rate-limit window. Included in the shared sweep cutoff so an unrelated request cannot clear login throttling early. |
| `LOGIN_RATE_LIMIT` | `20` | Failed sign-ins per address per window. Successful sign-ins do not consume budget. |
| `OAUTH_TOKEN_RATE_LIMIT` / `OAUTH_AUTHORIZE_RATE_LIMIT` / `OAUTH_REGISTER_RATE_LIMIT` / `OAUTH_REVOKE_RATE_LIMIT` | `60` / `60` / `10` / `30` | Per-address budgets, reserved atomically. |
| `OAUTH_DCR_ENABLED` | `1` | Dynamic client registration. |
| `OAUTH_COOKIE_SECURE` | `1` when the issuer is HTTPS | Secure flag on session cookies. |

### Enabling it

```bash
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export OWNER_PASSWORD_HASH="$(flask --app flask_app owner-password-hash)"
export OAUTH_ISSUER="https://your-host.example"
export ALIENX_OAUTH_ENABLED=1
```

## Migration

The OAuth tables are created by the same idempotent `SCHEMA` the application already applies, so
**no manual migration step is needed** — start the app once and `initialize_database()` adds them.

Details that matter for an existing deployment:

- **Existing databases are migrated.** The PostgreSQL readiness check includes `oauth_clients`, so
  a database created before OAuth existed is no longer treated as ready and the DDL runs. A
  database missing only the OAuth tables would otherwise have been skipped permanently.
- **The DDL is idempotent and non-destructive.** Every statement uses `IF NOT EXISTS`; re-applying
  it preserves existing rows. Verified on PostgreSQL 17 and SQLite.
- **Six tables are added:** `oauth_clients`, `oauth_authorization_codes`, `oauth_access_tokens`,
  `oauth_refresh_tokens`, `oauth_consents`, `oauth_sessions`.
- **Rollback** is to unset `ALIENX_OAUTH_ENABLED`. The tables can stay; they are inert while OAuth
  is off.

## Reverse proxy

`apply_proxy_trust()` installs `ProxyFix` **only** when `TRUST_RENDER_PROXY` or
`TRUST_PYTHONANYWHERE_PROXY` is set, and only for the scheme (`x_proto=1`). `X-Forwarded-For`,
`X-Forwarded-Host`, port and prefix are all `0`, so:

- a client-supplied `X-Forwarded-Proto` cannot mark a direct request as HTTPS;
- `X-Forwarded-Host` cannot rewrite the host, which would otherwise let a caller manipulate the
  issuer and redirect origins advertised in the OAuth metadata;
- the client address still comes from `client_address()` via `CF-Connecting-IP` / `X-Real-IP`, so
  rate limits cannot be evaded with a forged `X-Forwarded-For`.

HSTS is emitted only when `request.is_secure`, which is trustworthy for the same reason.

## Operational checks

```bash
flask --app flask_app init-db
flask --app flask_app owner-password-hash
python -m unittest test_oauth test_multiclient -v
```

Keep `OWNER_PASSWORD_HASH`, `SECRET_KEY`, and any `MCP_API_KEY` in secret storage. Never commit real values or production database URLs.
