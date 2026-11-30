---
okf_version: "0.1"
---

# Virtual Exchange Wiki

Project scope, development priorities, and requirements maintained here; the README provides a short introduction.

## Project knowledge

- [Funded trading](/trading-slice.md) — Funded REST trading, account observations, live observations, recovery, and restart rules.
- [Persistence](/persistence.md) — Durable SQLite commits, crash recovery, configuration-versus-store rules, and store lifecycle.
- [Market news](/market-news.md) — Published news items, publish_news grant, list and channel recovery, website News view.
- [Authentication](/authentication.md) — Configured bearer tokens, identity endpoint, grants, bot session grants, restart lifecycle, and possible later email delivery.
- [Public interfaces](public-interfaces.md) — Experimental contracts, public types, current status, live/mock frontend modes, exchange proxy routing, and frontend stack.
- [Development setup](development.md) — Exchange/backend startup, live/mock frontend, cross-machine LAN use, checks, and containers.
- [Deployment images](/deployment.md) — Runtime contract of the five images, `/exchange` forwarding, Redis for bots, and GHCR publishing.
- [Visual overview](overview.html) — Dark visual document with module interactions and the first vertical slice.
- [Development dependencies](dependencies.html) — Proposed parallel work areas, dependency strengths, and contract gates.
- [Project scope](project-scope.md) — Purpose, public/private boundaries, conceptual responsibilities, and current status.
- [Matching core](/matching-core.md) — Live limit book, decrement-and-cancel, identities, and verification.
- [Development priorities](development-priorities.md) — Vertical slices, the first trading flow, and deferred milestones.
- [Exchange and bots](exchange-and-bots.md) — Coinbase technical reference, fictional assets, API expectations, and bot rules.
- [Exchange tradeoffs](exchange-tradeoffs.md) — Original realism/complexity recommendations; accepted rules live in the matching, trading, and persistence pages.
- [Bot runner](bot-runner.md) — Strategy/transport/host/session/engine layers, strategy contract, session resync and retry-safe orders, engine run by Redis commands, operator engines following an external market.
- [Coinbase reference comparison](coinbase-reference.md) — Adopted behavioral alignment, authentication exception, and evidence limits.
- [Architecture principles](architecture-principles.md) — Agreed public boundaries and principles for independent change.
- [Competition](competition.md) — Return metric, time-weighted mark, Prague calendar periods, baselines, eligibility and frozen standings.
- [Participant website](website.md) — Dashboard/trading requirements, HTML designs, and implementation status.
- [Hyperliquid market data](hyperliquid-market-data.md) — Observed `l2`/`l2Book` channel facts, the checked diff-based order book stream, and the data service that feeds operator bots.
- [Live website integration](website-exchange-integration.md) — Browser authentication, live trading scope, recovery, and acceptance.

## System

- [Authoring conventions](conventions.md) — How agents read, capture, and maintain project knowledge.

## History

- [Update log](log.md) — Newest-first history of material wiki changes.
