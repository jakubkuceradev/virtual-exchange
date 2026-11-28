---
okf_version: "0.1"
---

# Virtual Exchange Wiki

Project scope, development priorities, and requirements maintained here; the README provides a short introduction.

## Project knowledge

- [Public interfaces](public-interfaces.md) — Experimental exchange/website contracts, public types, and current status.
- [Authentication](authentication.md) — Implemented API-token branch, bot session grants, remaining trading integration, and possible later email delivery.
- [Funded trading slice](trading-slice.md) — Funding/reservation/settlement rules, REST operations, and live WebSocket scope.
- [Development setup](development.md) — Exchange/backend startup, current versions, checks, containers, and planned VM deployment.
- [Visual overview](overview.html) — Dark visual document with module interactions and the first vertical slice.
- [Development dependencies](dependencies.html) — Proposed parallel work areas, dependency strengths, and contract gates.
- [Project scope](project-scope.md) — Purpose, public/private boundaries, conceptual responsibilities, and current status.
- [Development priorities](development-priorities.md) — First in-memory trading slice, restart scope, and unresolved rules.
- [Exchange and bots](exchange-and-bots.md) — Coinbase technical reference, fictional assets, API expectations, and bot rules.
- [Bot runner](bot-runner.md) — Strategy/transport/host/session/engine layers, strategy contract, session resync and retry-safe orders, engine run by Redis commands, operator engines following an external market.
- [Exchange tradeoffs](exchange-tradeoffs.md) — Original realism/complexity recommendations; accepted rules live in development priorities.
- [Coinbase reference comparison](coinbase-reference.md) — Adopted behavioral alignment, authentication exception, and evidence limits.
- [Architecture principles](architecture-principles.md) — Agreed public boundaries and principles for independent change.
- [Competition](competition.md) — Continuous accounts, period rankings, and undecided scoring rules.
- [Participant website](website.md) — Dashboard/trading requirements, HTML designs, frontend foundation status, and live-integration gaps.
- [Hyperliquid market data](hyperliquid-market-data.md) — Observed `l2`/`l2Book` channel facts, the checked diff-based order book stream, and the data service that feeds operator bots.
- [Live website integration](website-exchange-integration.md) — Browser authentication, live trading scope, recovery, and delivery on a combined integration branch.

## System

- [Authoring conventions](conventions.md) — How agents read, capture, and maintain project knowledge.

## History

- [Update log](log.md) — Newest-first history of material wiki changes.
