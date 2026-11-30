---
okf_version: "0.1"
---

# Virtual Exchange Wiki

Project scope, development priorities, and requirements maintained here; the README provides a short introduction.

## Project knowledge

- [Funded trading](/trading-slice.md) — Funded REST trading, account observations, live observations, recovery, and restart rules.
- [Persistence](/persistence.md) — Durable SQLite commits, crash recovery, configuration-versus-store rules, and store lifecycle.
- [Market news](/market-news.md) — Published news items, publish_news grant, list and channel recovery, website News view.
- [Authentication](/authentication.md) — Configured bearer tokens, identity endpoint, grants, and restart lifecycle.
- [Public interfaces](public-interfaces.md) — Experimental contracts, public types, current status, live/mock frontend modes, exchange proxy routing, and frontend stack.
- [Development setup](development.md) — Exchange/backend startup, live/mock frontend, cross-machine LAN use, checks, and containers.
- [Deployment images](/deployment.md) — Runtime contract of the three images, `/exchange` forwarding, and GHCR publishing.
- [Executive summary](executive-summary.html) — High-level two-track vision (Offline Checker + Live Exchange leaderboards) and theoretical module boundaries.
- [Visual overview](overview.html) — Dark visual document with module interactions and the first vertical slice.
- [Development dependencies](dependencies.html) — Proposed parallel work areas, dependency strengths, and contract gates.
- [Project scope](project-scope.md) — Purpose, public/private boundaries, conceptual responsibilities, and current status.
- [Matching core](/matching-core.md) — Live limit book, decrement-and-cancel, identities, and verification.
- [Development priorities](development-priorities.md) — Vertical slices and the first working trading flow.
- [Exchange and bots](exchange-and-bots.md) — Fictional assets, price formation, API expectations, and bot rules.
- [Exchange tradeoffs](exchange-tradeoffs.md) — Recommendations weighing first-slice realism against complexity; not yet agreed.
- [Architecture principles](architecture-principles.md) — Agreed public boundaries and principles for independent change.
- [Competition](competition.md) — Return metric, time-weighted mark, Prague calendar periods, baselines, eligibility and frozen standings.
- [Coinbase reference comparison](coinbase-reference.md) — Adopted behavioral alignment, authentication exception, and evidence limits.
- [Participant website](website.md) — Dashboard/trading requirements and HTML designs agreed before live integration.
- [Live website integration](website-exchange-integration.md) — Browser authentication, live trading scope, and recovery requirements.

## System

- [Authoring conventions](conventions.md) — How agents read, capture, and maintain project knowledge.

## History

- [Update log](log.md) — Newest-first history of material wiki changes.
