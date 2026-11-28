---
type: Requirements
title: Exchange Authentication
---

# Exchange authentication

Authentication resolves a credential to a trusted internal account identity and
permissions. It does not own funding, balances, or matching. Authentication is
explicitly exempt from Coinbase alignment.

## First milestone

- Exchange API authentication only; website login and registration come later.
  Demonstrate authenticated identity through a small HTTP endpoint without
  implementing trading or exposing unfunded matching to participants.
- Use random opaque tokens in `Authorization: Bearer <token>` headers.
- An operator provisions credentials for predefined internal account IDs through
  private configuration. Real tokens must not be committed.
- Unchanged configured credentials survive restarts, independently of trading
  state resets. Configuration replacement/removal takes effect on restart;
  live key management is deferred.
- Tokens have no automatic expiry in v1. Allow multiple tokens per account,
  each with its own read/trade grants. Removing or replacing one token does not
  invalidate other configured tokens for the same account.
- Support read and trade grants, including read-only credentials. Operations
  enforce permissions and ownership using authenticated identity, not an account
  ID asserted by the caller.
- Bots use the same authentication mechanism. Bot identity/status is assigned by
  the server; it does not itself grant unlimited funding or matching priority.

Credential validation must not reveal token values in identity results, errors,
or logs. See [bearer token usage](https://www.rfc-editor.org/rfc/rfc6750) for the
HTTP convention; adopting it does not require an OAuth login system.

## Bot session grants

Decided 2026-11-27: bots run by the platform never use their owner's token, and
no usable secret passes through Redis. Not implemented; requires the live key
management v1 defers.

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

## Implementation status

Authentication v1 is implemented on `feat/exchange-authentication` (inspected head `4925e41`),
stacked above the matching branch in [PR #5](https://github.com/jakubkuceradev/virtual-exchange/pull/5).
The implementation provides an instance-owned authenticator, hashed private
credential configuration, permission checks, and `GET /identity`; `/health`
remains public. This implementation is in the dedicated worktree, not the
currently inspected main checkout's authentication stub. Funding, reservations,
settlement, and authenticated trading/query endpoints are not implemented by
this PR and require further behavioral specification. See
[public interfaces](/public-interfaces.md) and
[development priorities](/development-priorities.md).
