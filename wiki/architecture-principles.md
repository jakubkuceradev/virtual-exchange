---
type: Decision
title: Public Module Boundaries
---

# Public module boundaries

The agreed scaffold separates exchange/ from website/backend/ and
website/frontend/. It outlines public interfaces and leaves implementation
modules undefined. See [public interfaces](/public-interfaces.md) for contracts
and [development setup](/development.md) for source locations.

## Deep exchange boundary

Callers request complete order operations. The exchange will own validation,
command ordering, matching, reservations, settlement, durable acceptance, and
retry behavior behind that boundary. HTTP handlers must not coordinate private
reserve/match/settle/save steps. Public placeholders describe these expectations;
they implement none of this trading behavior yet.

Order state, balances, and executions must eventually be committed consistently
before success. Merely sharing a process does not establish atomicity. Storage,
recovery, and event delivery require a later behavioral design.

For the [first development milestone](/development-priorities.md), in-memory
state that resets on restart is explicitly acceptable. Success in that milestone
does not promise crash durability. Order operations must still leave orders,
balances, and executions consistent during the running process.

## Matching and accounts

The matching core can be developed independently of accounts. It accepts orders
whose funding has already been validated and reserved by its eventual caller;
matching does not inspect balances. Matching outcomes supply the information
account logic needs for settlement and reservation releases. These are separate
responsibilities connected by a narrow contract, not independent financial
operations. The complete trading operation must coordinate their effects.

The first milestone tests matching with supplied orders and no account system;
account integration follows in stacked PRs. This is an internal component
boundary, not a new participant-facing API for bypassing funding checks.

## Independent changes

- Credential changes belong to exchange authentication and its HTTP adapter.
- Matching and storage choices stay behind the public trading interface.
- Starting allocations and unlimited bot money are exchange funding policy.
- Valuation, scoring, and period rules belong to the website backend.
- Public market observation/delivery behavior belongs to the market-data interface.
- Website presentation changes belong to the frontend.

The website consumes published exchange data rather than importing exchange
internals or reading its database. The exchange never imports the website.
There is no shared ORM/domain library or service framework in this scaffold.

## Inter-service communication

Decided 2026-11-27: the exchange is an isolated service reachable only through
its public network API (REST commands and queries, WebSocket observations). It
connects to no message broker or shared infrastructure, and every client —
browsers, the website backend, bot engines — uses that same API, so
authentication, limits and validation have one owner and bots gain no private
path. The backend and engines hold narrow credentials for
[bot session grants](/authentication.md) rather than participant tokens. Services other than the exchange (website backend, bot
engines) communicate with each other through Redis; see
[bot runner](/bot-runner.md) for the backend-to-engine commands.

Redis is reached over TCP on an internal Docker network that has no published
ports and that the exchange does not join (decided 2026-11-28; chosen over a
shared Unix socket as easier to start and maintain on one host). Authority
comes from Redis ACL users, not the network: the backend may only write
command streams and read the status stream, an engine may only read its own
command stream and write status, and the default user is disabled, because
writing a command stream amounts to running code. Passwords reach services as
files, and Redis keeps an append-only file, since engines rebuild their state
from the command streams. Moving engines to another host would need TLS.

## Reversibility and information hiding

Each application owns its eventual dependencies, tests, and build configuration.
Exchange and website backend have independent runnable health scaffolds today;
frontend has no selected stack. Keep backend behavior minimal and defer frontend stack and domain schemas
until callers need them. Public interfaces can grow into deep modules without prescribing internal
classes, folders, or separate deployments.

Each policy needs one authoritative owner. Reconsider a split if implementation
requires duplicated rules or repeated caller coordination. Keep unavailable
observations explicit rather than inventing successful zero values or fake data.

## References

- [Ousterhout's software-design extract](https://web.stanford.edu/~ouster/cgi-bin/aposd2ndEdExtract.pdf)
- [The Pragmatic Programmer tips](https://pragprog.com/tips/)
