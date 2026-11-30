# Wiki Update Log

## 2026-11-30

* **Spread control**: Fleet makers requote incrementally in one action list (keep quotes at a wanted price, cancel the rest, place what is missing), also on their own fills, and quote post-only (held a tick behind others' quotes, re-evaluated until free), after tick-tight makers were trading with each other. A start command may override the engine's action latency (`action_latency_ms`); `mm-04`, `mm-10`, `mm-13` use 10-60 ms, three levels a tick apart of 0.05-0.2 BTC, `requote_bps = 0`, 1 BTC limit. Engines take `MAX_REQUESTS_PER_SECOND` (operators: 100). Spread median 99 -> 4 ticks; 1-2 ticks 18% -> ~45% of the time; >30 ticks still 10-25%. Open: the 0.1 EUR tick (~0.017 bps) against Hyperliquid's moves.

* **Price cap for fleet takers and copiers**: They skip a trade while QCX-EUR's best price on the side they would take is more than `max_deviation_bps` (default 50) from Hyperliquid's mid, and a copy's limit stays in that band, after fleet bots bought a participant bot's seed-price ask at 100.5 with the market near 58,300.

* **Paced trades, QCX makers and copiers**: The data service writes a batch's trades 0.2 s apart (backlog capped at 50, oldest dropped); measured before it, the book updated every ~0.54 s and trades came 1.7-10/s in bursts. `Context.exchange_book` shows this exchange's own book beside a followed one. The fleet adds 5 makers priced off QCX-EUR's own book (`reference = "exchange"`) and 5 copiers repeating random Hyperliquid trades, each copy capped to a share of QCX-EUR's volume within its limit. The dev stack's operators engine now waits 100-1500 ms (was 20-150 ms) so the fleet trades steadily rather than in a burst after each book update; `dev/secrets.sh` creates the 10 new accounts.

* **Slower, shallower operator bots**: Sessions take an optional action latency (`SessionConfig.action_latency`, engine `ACTION_LATENCY` in ms as `MIN-MAX`): before sending an event's orders and cancels they wait a uniformly random time in that range. Fleet makers quoting in bps now show one level and the tick-tight makers two, about 18 book levels a side instead of 34. The dev stack's operators engine uses 20-150 ms.

* **Redis survives restarts**: `redis/start.sh` deletes the previous run's `/tmp/users.acl` before writing it. The file is owned by `redis` after the first start, and with `fs.protected_regular=2` (sticky `/tmp`) root could not reopen it, so every container restart failed with "Permission denied" and Redis restart-looped.

## 2026-11-29

* **Tick-tight operator quotes**: The fleet maker takes `half_spread_ticks` as an alternative to `half_spread_bps`; with 1 it quotes a 1-2 tick spread. `mm-10` and `mm-13` quote 1 tick and `mm-04` 2 ticks from fair, requoting on a 0.5 bps move, so QCX-EUR's best spread falls from ~2 bps (~100 ticks) to 1-2 ticks.

* **One exchange for participants and operator bots (dev stack)**: Merged the multi-instrument exchange and website into `integrate/multi-instrument-bots` with the multi-instrument bot runner. The dev exchange lists QC-EUR and QCX-EUR (configuration version 2); the separate `api-btc` BTC-SIM exchange is gone, and the operators engine and fleet trade QCX-EUR on the main exchange. `dev/operator-bot.sh` sends `instrument_id` (default QCX-EUR). Stores from the single-instrument exchange are refused, so the stack starts from `dc down -v`.

## 2026-11-28

* **Bot runner on several instruments**: A session subscribes to its instrument's `book:<id>`/`trades:<id>` channels and keeps only the account's orders and fills on that instrument (also in the account snapshot), so a bot never cancels its owner's orders on another market. The fleet file names the operator fleet's market (`instrument_id = "QCX-EUR"`) and the launcher sends it.

<<<<<<< HEAD
* **Operator fleet in the dev stack**: `compose.dev.yaml` runs `bot-launcher` on every `up` as the new ACL user `launcher`; `dev/secrets.sh` creates the 30 fleet accounts on BTC-SIM. Verified with local processes against live Hyperliquid: all 30 bots started, followed Hyperliquid and kept a 27-level book within 0.1 of its price; in ~4 quiet minutes (BTC moved ~4 bps) there were 4 trades, mostly between makers, so the takers' entry thresholds (2-10 bps) may be too high for a quiet market.

=======
>>>>>>> feat/bot-runner-multi-instrument
* **Operator fleet**: Added `bot-runner launch FLEET`, a one-shot launcher for the bots in a fleet file (run IDs `fleet:<name>`, parameters appended to the strategy as `PARAMS`, removed bots stopped), and `bot-runner/fleet/operators.toml`: 15 market makers and 15 directional takers on BTC-SIM following Hyperliquid, each on its own unlimited-funding account.

* **BTC-SIM with Hyperliquid-following operator bots (dev stack)**: Merged `feat/fair-price` into `integrate/bot-runner`. Compose runs the `data` service (`bots` profile, ACL user `data`), and `compose.dev.yaml` adds the `BTC-SIM` exchange (`api-btc`) and the `operators` engine (ACL user `engine-operators`) following `hyperliquid_ob_snapshot_fast`/`hyperliquid_trades`; `dev/secrets.sh` creates its configuration and `dev/operator-bot.sh` starts an operator bot. Verified with local processes against live Hyperliquid: the example maker on `mm-1` quoted ±5 around Hyperliquid's mid and followed it, switched to the exchange's own book 5 s after the data service stopped and back once it returned, and cancelled its quotes on stop; the ACL refused the data user writing a command stream. The images were not run (no Docker daemon).

* **Bots following Hyperliquid**: Operator engines can follow an external market: with `MARKET_BOOK_STREAM`/`MARKET_TRADES_STREAM` set, strategies see Hyperliquid's book and trades (`ctx.market_source` = `hyperliquid`) while the newest book is under 5 s old, and the exchange's own otherwise; orders, fills and balances stay on the exchange. The data service now uses TCP Redis with an ACL user, reconnects with backoff, trims its streams, and has an image and entry point. A fair-price-only stream was considered and replaced by this.

* **Bots integrated end to end**: Merged the bot registry into `integrate/bot-runner` and added `compose.dev.yaml` with `dev/secrets.sh` (replacing `redis/dev-secrets.sh`) for a configured local stack: the backend joins `bus` as ACL user `backend`. Verified with every service as a local process (Redis 8 with the generated ACL, exchange, backend, engine, frontend dev server): a participant uploaded the example market maker in the browser, it reached `running` in about 2 s and quoted, and stop cancelled its orders and reported `stopped`; a strategy without a class reported `failed` with its reason. The Docker images themselves were not run (no daemon available).

* **Rankings across instruments**: The website backend reads `/instruments`, samples each instrument's mid (else last trade) and keeps a time-weighted mark per instrument; an account is valued as its EUR plus each holding at the mark of the instrument trading it, and is unvalued only while it holds an unmarked asset. `/accounts` totals per asset replace cash/asset. Website store schema 4 keeps marks per instrument (`migrate-store` drops the old single-instrument samples and last observation). Verified against a local QC-EUR + QCX-EUR exchange: the leaderboard is live and values sum both markets.

* **Instruments on the website**: The Trade page has a market switcher when the exchange lists several instruments; the live client loads `/instruments` first, follows the selected instrument's `book:<id>`/`trades:<id>` channels and history, and shows its orders and fills over the shared balances. Bots run on a chosen instrument: `POST /bots/{id}/start` takes `{instrument_id}` (checked against `/instruments`), the start command carries it, and the Bots view has a Market column with a picker (website store schema 3). Rankings still read the old single-instrument `/accounts` and `/book` and fail against a multi-instrument exchange until the competition service values every instrument.

* **Several instruments per exchange**: One exchange now runs several instruments, each with its own book, trades, candles and `book:<id>`/`trades:<id>` channels, over shared per-asset balances (one EUR balance pays for every EUR-quoted instrument; decided: all instruments quote in EUR). `instrument_id` is required on `/book`, `/trades` and `/candles`; bare `book`/`trades` channels are refused. Configuration version 2 lists `instruments` and per-asset `balances`; `/accounts` reports `totals` per asset; store schema 3, older stores refused without migration. Trade IDs stay one sequence across instruments. The frontend, bot runner and website backend still use the single-instrument API.

* **Website store split and bot registry**: The website backend's SQLite file now also holds the bot registry (schema version 2). `Database` owns the file, lock, transactions, versions and backup; `CompetitionDataStore` and `BotRegistryStore` hold only their queries. Each bot records the user's `desired` state apart from the runner's reported `status`; an account may want at most one bot running, because a bot treats every order on its account as its own. Older stores are upgraded with `python -m pqc_website.admin migrate-store` while the backend is stopped. Business logic moved to `pqc_website.service`.

* **Bot routes (website backend)**: `GET /bots`, `POST /bots` (name and strategy source; parsed, never run; stored by SHA-256), `POST /bots/{id}/start` and `/stop`. Each request is recorded, then sent to the engine's Redis command stream; a refused command returns 503 and is resent when the user repeats the request. A background task applies `bot-runner:status` reports, ignoring those older than the bot's current status (so a late `stopped` from an earlier run cannot override a new start). Configured by `WEBSITE_REDIS_URL`; the Compose wiring of the backend to Redis is still open.

* **Bots view (frontend)**: New Bots navigation entry. Participants upload one `.py` strategy with a name, see their bots with status and failure reason, and start, stop or restart them. Start and stop return at once with `starting`/`stopping`; the view polls `/website/bots` every 2 s until the runner reports (15 s otherwise) and shows "waiting for the bot runner" after 30 s without a report. The mock build simulates the runner. Not yet exercised against a running backend and engine.

* **Bot limits and deletion**: An account keeps at most 10 bots (409 `too_many_bots`) and still wants at most one running. `DELETE /bots/{id}` removes a stopped bot (409 `bot_running` while wanted running) and deletes its strategy file once no other bot uses it. The Bots view shows `n / 10`, disables registering at the limit, and deletes after an inline confirmation.

* **Redis for bots (Compose)**: Added Redis and the bot-runner image to the root `compose.yaml` under the `bots` profile: Redis only on the internal `bus` network, ACL users built from password files at startup, append-only persistence; documented in deployment images.

* **Redis transport**: Decided Redis runs on an internal Docker network over TCP (not a shared Unix socket), with per-role ACL users (backend writes commands and reads status; each engine reads its own commands and writes status), passwords as files and an append-only file. Added the bot-runner image (UID 10001, heartbeat-file health check).

* **Bot status reporting**: Decided the engine reports each bot run as `running` (worker loaded, session synchronised, `on_start` ran), `failed` (with reason) or `stopped` on one shared Redis stream, `bot-runner:status`; the latest entry per bot run is its state. Closes the reporting open question. The sandbox is deferred to the deployment stage.

* **Strategy workers**: Decided the engine never imports or runs strategy code; each bot's strategy runs in its own worker process behind `SubprocessHost` (JSON lines over pipes, empty environment, per-call deadline, killed on failure, no auto-restart). `InProcessHost` remains for `bot-runner run`, tests and inside workers. Workers share the engine's OS user, so the sandbox is still required for untrusted code.

* **Bot runner engine**: Renamed the per-bot runtime to `Session` and added an `Engine` that runs one session per bot from a per-engine Redis stream (read whole on start, latest command per bot wins, no consumer group). Start commands carry the strategy's source; the engine imports the single concrete `BaseStrategy` subclass it defines. Tokens come from a per-account token directory until bot session grants exist. Stream retention and reporting session state to the backend remain open.

## 2026-11-27

* **Bot runner**: Added the `bot-runner` package and [its concept](/bot-runner.md). Strategies are only author code (callbacks returning `Place`/`Cancel`/`CancelAll` actions over a read-only context), wrapped by a separate engine that owns the connection, book/account resync, gap and heartbeat checks, reconnects, paced retry-safe order execution and cancel-on-exit, because strategies will be user-submitted. Layers: `strategy`, `transport`, `host`, `engine`. Recorded measured per-process costs; the sandboxed host remains open.
* **Bot runner deployment**: Decided one engine process runs an engine per bot with per-bot configuration; the bot registry belongs to the website backend and its database, with no manifest file; the backend sends the engine start/stop commands per bot rather than the engine reading the registry. Commands travel through Redis (chosen over Kafka as lighter); the Redis mechanism, payload and token handling remain open.
* **Inter-service communication**: Decided the exchange is isolated and reachable only through its REST/WebSocket API, used by browsers, backend and bots alike; other services (backend, engines) communicate through Redis.
* **Bot session grants**: Decided platform-run bots never use their owner's token. The backend obtains a signed bot grant from the exchange and sends it via Redis; the engine redeems it with its own credential for a session token. Revocation across restarts, grant renewal, key rotation and run-tagged orders remain open.
## 2026-11-26

* **Wiki histories reconciled**: Merged the `main` decision record into the implementation wiki. Implemented references win where they supersede earlier requirements (funded trading, authentication, matching, persistence). Kept from `main`: the Coinbase comparison, dependency diagram, website and live-integration pages, the authentication exemption from Coinbase alignment and its possible email-delivered v2, the Coinbase REST/WebSocket transport split, and decrement-and-cancel in the tradeoffs table. Marked the website and live-integration pages as implemented and the ranking rules as decided. Dropped the planned VM deployment notes from development setup, because deployment images keep VM details in the operator's private infrastructure repository.

## 2026-11-22

* **Hyperliquid order book source**: Recorded observed channel facts. `l2Book` sends 20 levels every ~10 s; with `fast` it sends 5 levels every ~0.5 s. `l2` sends 20-level diffs every ~0.5 s with absolute sizes and no order counts. Neither channel has per-order events. Decided to build the book from `l2`, check it against `l2Book` snapshots with resync on mismatch, and publish the full rebuilt 20-level book on every update. Reconnection and consumers remain open.

## 2026-11-15

* **Website performance**: Live market and account loads are now bounded by what the screen shows, not by exchange history. The chart shows the last 60 one-minute candles, updated per live trade. Strip statistics cover the same window ("1H" instead of "SESSION"). Trading needs only the instrument, book snapshot and account; price history has its own loading and unavailable states. The account keeps every resting order plus the 50 most recent closed orders and 50 most recent fills, becomes ready after `/account/snapshot` (30 s timeout), and loads fill history in the background. The session publishes at most one view per animation frame, and components subscribe to the slices they display. The chart now loads from the exchange's `GET /candles` (one-minute buckets kept in memory, rebuilt at startup) in one request started with the page, instead of trade pages. Exchange-side statistics and a bounded account snapshot remain proposed, not implemented.

## 2026-11-14

* **Exchange durability level**: The store now uses `synchronous=NORMAL` instead of `FULL`. Process crashes still lose nothing; an OS crash or power loss may lose the most recent commits, accepted for this exchange to drop one fsync per command.

* **Deployment images**: Added the `website` image (Caddy serving the live frontend and forwarding `/exchange/*`, including WebSockets, to `EXCHANGE_UPSTREAM` and `/website/*` to `WEBSITE_BACKEND_UPSTREAM`) and the GHCR publish workflow. The website-backend image provides a state directory owned by its user. The root Compose stack and the `container` CI job now cover all three images, including forwarding with the prefix stripped. The wiki records only the image contract; VM deployment lives in the operator's private infrastructure repository.

## 2026-11-10

* **Market news (website)**: Added the public News view: live items newest first with tags, body and an event countdown, plus an unread badge on the navigation entry (tab memory only; backlog counts until opened). The live client subscribes to `news` on its own socket so feed failures never stale the market.

* **Live rankings (frontend)**: Leaderboard and Overview show website-backend standings, the caller's valuation, profit, rank, neighbourhood and performance history in live mode through a `/website` proxy; failures or standings older than 3 minutes show the unavailable states. The live acceptance harness gives each exchange a persistent store, and the restart copy now says the account was restored (the persistence TODO is resolved).

* **Competition service (website backend)**: Decided and implemented rankings: plain return on a 5-minute time-weighted mid mark, continuous plus Europe/Prague calendar week/month/year, baselines at the boundary or at creation for late joiners, eligibility for funded accounts with a fill in the period, shared ranks for ties, frozen final standings, a 10-minute value series kept one year, a backend SQLite store with online backup, and public and authenticated `/competition/*` routes.

* **Account observations**: Added the operator-granted `observe_accounts` permission and `GET /accounts`, listing every account's funding, creation time, total cash/asset and fill count at one commit for the website backend's rankings. The store records each account's `created_at` (schema version 2; version 1 stores are refused). Bot accounts are listed; consumers filter on `funding`.

* **Exchange persistence**: Acknowledged commands are now durable. Each commit is written in one SQLite transaction (WAL, `synchronous=FULL`) before memory changes and before observations or the response; a failed write stops the exchange for recovery. Memory holds only the live book, balances and counters; history lives in the store. Restart restores the exact committed state, including queue priority and client IDs, with a new `process_id` and continuing commit IDs and watermarks. Persisted state wins over configuration; instrument or funding changes refuse startup. Stores are created only by `python -m virtual_exchange.admin init-store`, and `EXCHANGE_STATE_DIR` is required with trading. The website restart copy is a recorded TODO. Zero-fill terminal orders are pruned after 7 days (lookups then return not-found and the client UUID is free); `backup-store` and `restore-store` admin commands, the Compose volume `exchange-state` and `restart: unless-stopped` cover operations.

* **Market news (exchange)**: Added the operator-granted `publish_news` permission, `POST /news`, public newest-first `GET /news` with the standard cursor/high-watermark paging, and the public `news` WebSocket channel whose sequence equals the item count for exact recovery. News is in memory, creates no trading commit, accepts past `event_at`, and rejects whitespace-only headlines.

* **Exchange bot support**: Added IOC time in force, the maker side on public trades, and operator-configured unlimited-funding accounts whose cash and asset may go negative. Decided bot exclusion from rankings: the website ranks only `funded` accounts using the exchange-published funding policy, with every operator bot configured `unlimited`; publication comes with the ranking data slice. The bot-funding tradeoff is decided.

## 2026-11-07

* **Deployment target**: Planned GHCR-published ARM64 images (exchange, website with same-origin API/WebSocket forwarding, website backend) run by Compose on the shared VM behind Caddy and Cloudflare. `main` pushes publish `:main`; manual runs publish branch tags for test deploys. VM pulls stay manual.

* **Integration delivery base**: Browser integration now builds on a per-need branch merging the unreviewed frontend and exchange stacks, with draft PRs rebased onto `main` once both merge. Outcome restated as two people launching the website and trading against each other on one shared exchange.

* **Browser integration spec complete**: Confirmed tab-memory-only tokens, same-origin exchange proxy routing, signed-out public market viewing, and unavailable states for unimplemented live features. No fixture fallback in live mode; behavioral scope is ready for architecture handoff.

* **Browser integration scope**: Established token authentication, live Trade view, actual balances/holdings, and snapshot/reconnect/reset behavior as the next frontend-stacked integration feature. Assumes completed frontend/exchange contracts; valuation, rankings, registration, and email delivery stay separate. Browser-storage/routing/guest/demo choices remain open.

* **Integration readiness**: Inspected feature branches: corrected matching and authentication are present, funded REST trading is committed, WebSocket work is uncommitted, and the website has a React foundation with sample data plus approved HTML designs. Updated branch-specific status; live trading UI, browser access/routing, and end-to-end verification remain integration work.

* **Trading transport**: Confirmed the Coinbase-like split: REST order submission/cancellation and queries, WebSocket market/private activity updates. WebSocket order commands and FIX are outside the current milestone.

* **Live trading updates**: Included WebSockets for public book/trade and private order/fill updates in the first end-to-end trading slice, alongside REST commands and queries. This supersedes the earlier streaming exclusion; delivery/recovery/authentication details remain under specification.

* **Funded trading rules**: Agreed configured starting allocations restored on restart, fully funded spot trading without fees/borrowing/shorting, ordinary bot accounts, pre-order reservations, immediate settlement, and reservation releases for savings/cancellations/self-trade prevention. Trading/query and retry contracts remain open.

* **Authentication delivered**: Verified bearer authentication, hashed configuration, permission checks, and `/identity` on the stacked authentication branch. Funding/reservations/settlement and authenticated trading/query endpoints remain separate specification work; persistence, streaming, website integration, and rankings stay outside the first end-to-end slice.

* **Authentication spec complete**: Confirmed no automatic token expiry in v1 and multiple independently permissioned tokens per account. Individual token replacement/removal takes effect on restart without invalidating other configured tokens. Behavioral scope is ready for architecture handoff.

* **Authentication scope**: Agreed operator-provisioned bearer tokens, read/trade grants, restart-loaded private configuration, shared participant/bot authentication, and an identity endpoint; website login is deferred. Email-delivered reusable authentication tokens are a possible v2, with lifecycle and email-to-identity rules still open.

* **Coinbase behavioral alignment**: Adopted default decrement-and-cancel self-trade prevention, errors for terminal cancellation, distinct client/exchange IDs, acceptance acknowledgments, and anonymous public order linkage. Authentication remains independent. Updated provisional-interface expectations without expanding the matching-first milestone.

* **Coinbase comparison**: Verified matching alignment and documented differences in terminal cancellation, self-trade defaults, IDs/retries, acknowledgment semantics, public execution linkage, book depth, credentials, and streaming. Public documentation does not establish Coinbase's internal architecture or crash guarantees; agreed project behavior is unchanged.

* **Technical reference**: Selected official Coinbase Exchange documentation as a primary reference for technical choices. Cite relevant behavior and record deliberate departures; project scope takes precedence and API compatibility is not implied.

* **Execution price**: Selected the matched resting order's limit price for each execution in the matching core.

* **Matching rules**: Accepted price-time priority, partial fills/resting remainders, cancellation outcomes, exact tick/lot validation, lifetime duplicate-ID rejection, owner-based self-trade prevention, sequential commands, and book/order/execution inspection. Execution price remains under discussion.

* **Matching-first delivery**: Selected a standalone in-memory matching core tested with orders as the first milestone, with account integration in stacked PRs. Clarified the narrow matching/account outcome contract and retained the eventual complete trading-operation boundary.

* **Minimal exchange milestone**: Established a simple in-memory limit-order book and matching as the first trading milestone. Reset-on-restart is acceptable; durability is deferred while in-process consistency remains required. Detailed trading rules are still under discussion.

* **Visual MVP defaults**: Confirmed one asset against fictional cash, signed-in mocks with login/registration deferred, candlestick market and line performance charts, private competitor holdings, balanced density, and English. Branding should be minimal overall; club branding is allowed.

* **API / Account content**: Confirmed display name/account ID, sample credential and copy/create/revoke controls, and documentation/example request for the visual mock. Real authentication remains undecided.

* **Website mock views**: Confirmed Overview, Trade, Leaderboard, and API / Account for the first design review. Account-screen content and login/registration scope remain open.

* **HTML mock interactions**: Confirmed lightweight navigation, leaderboard period switching, and sample order submit/cancel feedback with fixed chart/financial fixtures; styling and layout are the primary review focus.

* **Dashboard content**: Confirmed account value, available cash, holdings, cash/percentage profit, performance chart, rank, nearby competitors, and continuous/weekly/monthly/yearly leaderboard views. Calculation rules remain unresolved.

* **Website responsiveness**: Confirmed desktop-first design with usable mobile layouts; the complete trading view stacks vertically on phones without removing features.

* **Website order entry**: Confirmed limit orders only for the visual MVP, with price/quantity entry and cancellable resting remainders. Market orders and a separate buy/sell-now action are excluded; detailed exchange rules remain separate.

* **Trading view**: Confirmed the complete view by default, including price chart, public order book, buy/sell form, and own open orders and fills; layout and order-entry behavior remain open.

* **Website visibility**: Confirmed the public order book and no direct access to other participants' individual trades. Anonymous market-feed presentation and holdings visibility remain open.

* **Dashboard emphasis**: Confirmed equal prominence for personal financial performance and competitive standing on the website overview; layout and comparison metrics remain open.

* **Website visual MVP**: Established HTML mocks for the first design-review PR, largely mocked backend interactions, and Prague Quant Club as the visual reference. Recorded the likely later framework/component-library round; detailed scope and technology remain open.

* **Website audiences**: Established browser trading for casual participants and a competition dashboard for status, money, profit, statistics, and comparisons, including API-driven contenders. Detailed MVP scope and metrics remain open.

* **Dependency diagram**: Added a self-contained HTML planning diagram with distinct coupling, contract, and integration lines. Recorded proposed work boundaries and unresolved contract gates without changing agreed architecture.

* **Live browser–exchange integration**: The frontend now trades live: same-origin `/exchange` proxy to `EXCHANGE_URL`, token in tab memory, public book/trades, own orders/fills/balances, limit submit/cancel with client-ID reconciliation, reconnect and restart recovery. Live is the default build; `--mode mock` keeps the demo. Documented cross-machine LAN use and the live acceptance suite.

* **Client-actionable wire fixes**: Bearer failures now return `{"error": code}` like other exchange errors; `/account/snapshot` channel baselines are an object, matching WebSocket control messages; refused subscriptions close 4401/4403 with the error code as reason instead of the protocol-error 1008.

* **Stream review fixes**: Subscriber limits now bound backlog rather than single bundles, so multi-part bundles over 1 MiB reach caught-up subscribers instead of forcing reconnects; heartbeats are queued behind earlier updates.

* **REST review fixes**: Required canonical unsigned decimal amount strings, emitted plain decimal notation, added commit IDs to /book and /balances, and served /balances without copying order history.

* **Funded exchange review fixes**: Bounded decimal digits/scale before exact arithmetic; made command cost independent of retained history through overlay candidates and paged history queries; added maker/taker `liquidity` to fills; book snapshots report their commit. History will move to storage with persistence instead of staying in memory.

* **Matching result reason removed**: Dropped the unused `MatchingResult.cancellation_reason`; snapshot prevented/cancelled quantities already record why quantity was removed, for makers as well as incoming orders.

* **Trading observations**: Added authenticated private/public WebSocket channels with settled post-commit bundles, gap-free snapshots, channel sequences, bounded queues, reconnect guidance, and cancellation-safe cleanup. Verified real Uvicorn HTTP/WebSocket trading and restart with synthetic credentials.

* **Trading REST**: Connected configured funded exchange instances to submit/cancel, private account/recovery queries, and public book/trade observations. Added acceptance receipts, sanitized errors, and cursor/client-ID reconciliation.

* **Funded exchange operations**: Added app-owned coordinated funding, exact settlement, candidate commit isolation, private queries, operator allocations, and account-scoped client-ID reconciliation. Network adapters follow in stacked changes.

* **Matching alignment**: Adopted decrement-and-cancel with explicit prevented/remaining/cancelled quantities, terminal-cancellation errors, and generated exchange IDs separate from optional client metadata. Updated acceptance examples and retained earlier executions and maker priority.

* **Authentication**: Added app-owned bearer authentication, hashed private configuration, independent read/trade permissions, and GET /identity. Documented restart-based credential changes and container configuration; trading and funding remain separate.

* **Matching core**: Implemented the agreed sequential in-memory limit book, exact tick/lot arithmetic, immutable matching outcomes, cancellation, and cancel-newest self-trade prevention. Documented the internal contract and acceptance tests; account integration and participant trading remain deferred.

* **Frontend review fixes**: Recorded the agreed live-trading routing (browser → same-origin proxy → exchange REST/WebSocket, token in tab memory only) in public interfaces. React mock now shows own open orders in public depth, applies the exchange's self-trade prevention, and derives last price/valuation from session executions. React fonts are bundled from `src/fonts/` instead of the frozen `design/` folder. Corrected the documented Node version.

* **Frontend integration status**: Marked every React source module/component with mocked backend/frontend responsibilities and implemented UI behavior; added a component replacement map to distinguish visual completeness from real API integration. Navbar rendering was compared with the HTML reference; the user confirmed it can stay unchanged.

* **React website preview**: Migrated the four approved views into React with headless Mantine controls, CSS Modules, accessible SVG charts, hash navigation, and typed local order/credential state. Preserved the HTML reference, added shared state regressions and desktop/mobile browser checks/screenshots, and retained fixture-only service boundaries.

* **Frontend foundation**: Added a separately buildable React/TypeScript/Vite app with headless Mantine, CSS Modules, local fonts, fixture account tabs, locked current stable dependencies, and frontend CI/browser checks. Full view migration and backend integration remain pending.

* **Approved website mock**: Added the final responsive Overview, Trade, Leaderboard, and API / Account HTML design with QC/EUR fixtures, local trading/credential interactions, state tests, and desktop/mobile screenshots. Uses square corners, subtle shared panels, locally licensed club fonts, and club/social footer links. Only the final mock is included; React/TypeScript/Vite with headless Mantine is the agreed next implementation stack. Production services remain health-only.

* **Absolute imports**: Converted package imports to absolute paths and configured Ruff TID252 to reject all relative imports in both Python projects. Recorded the convention in AGENTS.md and the interface/development guides.

## 2026-11-06

* **Interface documentation**: Added concise one-line module, type, callable, health-route, and test docstrings; explicitly marked public interfaces as experimental and not finalized.

* **Export convention**: Restricted __all__ to package initializers, removed redundant callable-module exports, and recorded the convention in AGENTS.md and the public interface guide.

* **Quick verification policy**: Require Ruff lint and formatting even during fast iterations; keep tests focused and use configured CI after publication. Recorded the commands in AGENTS.md and development guidance.

* **Public type ownership**: Moved dataclasses/enums into virtual_exchange.types, with auth/trading/market_data modules depending only on the standard library. Callable interfaces import those records; existing type import paths remain available through re-exports.

* **Typed public results**: Replaced generic mapping returns with immutable dataclasses for identity, orders/fills, balances, instruments, and market observations. Core contracts stay framework independent; HTTP validation and trading behavior remain deferred.

* **Backend example and package exports**: Moved trading callable bodies to interface.py and retained initializer exports. Added an independent health-only website backend, its own lock/tests/image, and CI/Compose checks for both apps. Frontend and competition remain unimplemented.

* **Version baseline**: Audited official stable releases; updated Python, uv, GitHub Actions and package minimums, and refreshed the dependency lock. Retained exact runtime/tool versions for reproducible CI and container builds.

* **Public application boundaries**: Moved the runnable package and build under exchange/, added callable authentication/trading/market-data stubs that fail explicitly, and website backend/frontend placeholders. Competition consumes exchange data outside the exchange package; internal implementation modules remain undefined. Updated commands, CI, containers, and diagrams.

* **Runnable foundation**: Added the Python API scaffold and health route, documented package boundaries and development commands, local checks, GitHub Actions, and Docker/Compose support. Trading behavior remains unimplemented.

* **Architecture proposal**: Documented deep and orthogonal module boundaries, an exchange consistency boundary, and concrete checks for independent change. Proposal remains open for discussion.

* **Dark styling**: Restyled the HTML overview using Prague Quant Club’s near-black and indigo palette, technical labels, and fine borders. Recorded the dark-style preference; retained offline use and light print styling.

* **Overview location**: Moved the HTML overview into wiki/overview.html and updated README, wiki navigation, and its internal links.

* **Visual overview**: Reworked overview.html into a concise document with an inline module-flow diagram, brief responsibility summaries, and the initial vertical slice. Kept proposed trading rules distinct from confirmed direction.

* **Realism analysis**: Added first-slice recommendations comparing exchange behavior with relative complexity, supported by exchange documentation. Kept recommendations distinct from agreed requirements.

* **Wiki consolidation**: Absorbed the remaining project document into the existing concepts, including conceptual responsibilities, operational uncertainties, pricing bootstrap, and interface questions. Removed the duplicate docs/project.md and updated the visual overview link.

* **Documentation organization**: Trimmed the README to an introduction and navigation; kept detailed scope, priorities, market and bot behavior, and competition requirements in the existing wiki concepts. Removed source links to retired README sections.

* **Initialization**: Created the project-local OKF v0.1 wiki, authoring conventions, and agent bootstrap instructions. Imported project scope, vertical-slice priorities, exchange and bot requirements, and competition decisions from the project discussion and documentation; preserved unresolved choices.
