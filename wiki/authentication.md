---
type: Reference
title: Exchange Authentication
---

# Exchange authentication

The exchange resolves operator-provisioned opaque bearer tokens to trusted account
IDs and independent `read`, `trade`, `publish_news` ([market news](/market-news.md)) and
`observe_accounts` ([account observations](/trading-slice.md#account-observations)) grants. Authentication owns no balances, bot
funding, or matching policy. Authentication is explicitly exempt from Coinbase
alignment. Registration, browser sessions, email delivery (below), automatic
expiry, and live credential management are deferred.

## HTTP and callable contract

`GET /identity` accepts `Authorization: Bearer <token>` and returns only
`account_id` and a sorted `permissions` list, with `Cache-Control: no-store`.
Any configured credential can inspect its identity, including trade-only and
zero-grant tokens. Request account IDs cannot override authenticated identity.

Private requests without a header receive 401,
`{"error": "authentication_required"}` and `WWW-Authenticate: Bearer realm="exchange"`.
Malformed, duplicate-header, unknown, or removed credentials receive 401 and the
same generic `{"error": "invalid_token"}` body, with `error="invalid_token"` in
the challenge. Query/form credentials are unsupported.
Scheme matching is case-insensitive; token matching is exact and case-sensitive.
A valid identity missing an operation's grant receives 403,
`{"error": "insufficient_scope"}` and a bearer challenge naming the required scope. This project selects
401 for malformed credentials; it does not implement a 400 invalid_request path.
See [RFC 6750](https://www.rfc-editor.org/rfc/rfc6750#section-3.1).

`GET /health` ignores optional credentials, including invalid ones. Funded trading and public observations use the configured Exchange; see
[funded trading](/trading-slice.md). Permission dependencies are tested
with a test-only protected operation, not a production trading endpoint.

`virtual_exchange.auth.Authenticator.authenticate(token=...)` returns the frozen
`AuthenticatedIdentity` or raises generic `AuthenticationFailed`.
`require_permission(identity=..., permission=Permission.TRADE)` enforces exactly
that grant or raises `PermissionDenied`. Trade does not imply read, and grants
from different tokens for one account are never combined. Future operations
must enforce ownership using the trusted account ID, not a request account ID.
`http_auth.identity_dependency` and `permission_dependency` adapt these checks
for FastAPI. `create_app(authenticator=...)` supports explicit instance injection.

## Private configuration and lifecycle

Set `EXCHANGE_AUTH_CONFIG` to a private UTF-8 JSON file before starting the app:

```json
{"version": 1, "credentials": [
  {"token_sha256": "<64 lowercase hexadecimal characters>",
   "account_id": "alice", "permissions": ["read", "trade"]}
]}
```

This is a placeholder, not valid provisioned credentials. Operators generate
random tokens offline with `secrets.token_urlsafe(32)` and hash their exact ASCII
bytes with `hashlib.sha256(token.encode("ascii")).hexdigest()`. Give the raw token
to the client through a private channel; store only its hash in configuration.
Use generated random tokens, not human passwords. Multiple distinct hashes may
map to the same predefined account with different grants; no automatic expiry
is applied. Bot credentials work identically and confer no funding exception.

`Authenticator.from_config(path=...)` validates the complete file before making
an immutable snapshot. Invalid schema, unknown grants, duplicate keys/hashes,
unreadable files, and malformed contents fail startup with sanitized diagnostics.
An unset path or an explicitly empty credentials list starts an empty registry:
health works, all private authentication fails, and no default token is created.

The app loads once at construction. File changes/removal leave an existing app
unchanged; new instances load the new configuration. Removing one token leaves
other tokens for that account independent. Unchanged config survives restart,
as does trading state, which persists separately. Keep files outside checkouts with
restricted operator access; never commit them, put raw tokens in URLs, log
Authorization headers, or bake credentials into images. Use HTTPS for deployment;
loopback HTTP is suitable for local development. Configure reverse-proxy and
application logging to omit credentials; TLS/proxy behavior is not proven by
local TestClient tests.

## Container configuration

The default Compose stack needs no credentials and denies private access. To
configure auth, place an override file outside the checkout, replacing the host
path with a private file readable by container UID 10001:

```yaml
services:
  api:
    environment:
      EXCHANGE_AUTH_CONFIG: /run/exchange/auth.json
    volumes:
      - type: bind
        source: /absolute/private/path/auth.json
        target: /run/exchange/auth.json
        read_only: true
        bind:
          create_host_path: false
```

Run `docker compose -f compose.yaml -f /absolute/private/path/auth-override.yaml up --build --wait`.
Recreate the API container after credential changes; merely editing the file does
not reload a running app. Do not broaden host file permissions to solve container
access; arrange access for the runtime UID or an appropriate private mount.

## Bot session grants

Decided 2026-11-27: bots run by the platform never use their owner's token, and
no usable secret passes through Redis. Not implemented; it requires issuing and
revoking tokens at runtime, whereas tokens today come only from the
configuration loaded at startup.

1. When a user starts a bot, the website backend asks the exchange for a bot
   grant: a signed, self-contained statement of account, bot run ID, grants
   (read and trade), the engine allowed to redeem it, and expiry.
2. The backend passes the grant to the engine in the Redis start command.
3. The engine presents the grant with its own credential; the exchange checks
   the signature, expiry, presenter and revocation, then issues a session token
   bound to that account and bot run. The token stays in the engine.
4. Stopping a bot revokes its run at the exchange, which kills the session
   token and refuses the grant; the backend also sends a Redis stop command.

| Credential | Held by | Allows |
| --- | --- | --- |
| User token | the participant | their own trading |
| Backend credential | website backend | issuing and revoking bot grants |
| Engine credential | bot engine | redeeming grants addressed to it, nothing else |
| Bot grant | Redis, engine | nothing without the engine credential |
| Session token | engine | trading one account as one bot run |

The exchange signs and verifies grants with a symmetric key held only in its
private configuration, using a standard format (JWT HS256 or PASETO v4.local),
not custom cryptography. Session tokens are in memory and vanish on exchange
restart; a valid grant can be redeemed again, so recovery needs no backend.

### Open questions

- **Revocation across exchange restarts.** An in-memory revocation list would
  make revoked grants valid again after a restart. Either grants are
  short-lived and renewed while the bot runs, or revocations persist like
  configured tokens.
- **Grant lifetime and signing-key rotation.** How long a grant lives, who
  renews it, and how the key rotates; rotation voids every outstanding grant.
- **Orders tagged with their bot run.** The exchange records which bot run
  placed each order, so a bot sees and cancels only its own orders, not its
  owner's manual orders on the same account. Until then the engine's
  `CancelAll` and cancel-on-exit act on every open order of the account.
- Whether the bot marker affects anything beyond attribution (it grants no
  funding or matching priority).

## Possible second version

Email delivery of an authentication token is a candidate next step before a full
user-account experience. An emailed token could be retained and presented for
later authentication. This is a future direction, not part of v1, and does not
yet choose a single-use magic link, token expiry, reissuance/revocation, delivery
limits, or email-provider integration.

Even before full profiles or registration, tokens must map to stable internal
identities so trading ownership remains consistent. How an email maps to that
identity, including repeat requests, remains to be specified for v2.

## Verification

`uv run --project exchange --locked pytest exchange/tests/test_auth.py` exercises
the real app, loader, authenticator, and permission dependencies using synthetic
credentials. It covers identity/grants, HTTP challenges, attempted account
spoofing, absence of token echo, public health, independent token replacement,
restart snapshots, no expiry, invalid configuration, and sanitized failures.
