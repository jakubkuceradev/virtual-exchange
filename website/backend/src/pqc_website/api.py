"""Website HTTP API: health, competition rankings and participants' bots."""

import asyncio
import logging
import os
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated

import httpx2
from fastapi import FastAPI, Header, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis

from pqc_website.bot_runner_client import BotRunnerClient, BotRunnerUnavailable
from pqc_website.data_access.bot_registry_store import (
    AccountBusy,
    Bot,
    BotNameTaken,
    BotRegistryStore,
    BotRunning,
    UnknownBot,
)
from pqc_website.data_access.competition_store import CompetitionDataStore
from pqc_website.data_access.database import Database
from pqc_website.exchange_client import (
    ExchangeClient,
    ExchangeUnavailable,
    IdentityRejected,
)
from pqc_website.service import periods
from pqc_website.service.bot_registry import BotRegistry, InvalidBot, TooManyBots
from pqc_website.service.competition import Competition, Snapshot, Standings
from pqc_website.service.periods import Period

_log = logging.getLogger(__name__)

SAMPLE_INTERVAL = 10.0  # seconds between exchange samples
STALE_AFTER = timedelta(seconds=120)
_VALUE = Decimal("0.00000001")
_PERCENT = Decimal("0.000001")


class ConfigurationError(RuntimeError):
    """The competition configuration is incomplete or unreadable."""


class _Error(Exception):
    def __init__(
        self,
        code: str,
        status: int,
        headers: dict | None = None,
        detail: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code, self.status, self.headers = code, status, headers
        self.detail = detail


def _time(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(UTC).isoformat()


def _percent(ret: Decimal | None) -> str | None:
    return None if ret is None else format((ret * 100).quantize(_PERCENT), "f")


def _value(amount: Decimal | None) -> str | None:
    return None if amount is None else format(amount.quantize(_VALUE), "f")


def _rows(rows) -> list[dict]:
    return [
        {"rank": position, "account_id": account, "return_percent": _percent(ret)}
        for position, account, ret in rows
    ]


def _period(standings: Standings) -> dict:
    return {
        "start": _time(standings.start),
        "end": _time(standings.end),
        "participant_count": len(standings.rows),
    }


async def sample(competition: Competition, client: ExchangeClient) -> None:
    """Take one exchange sample and feed it to the competition."""
    accounts = await client.accounts()
    markets = await client.markets()
    prices = {m.instrument_id: await client.price(m.instrument_id) for m in markets}
    competition.observe(datetime.now(UTC), accounts, markets, prices)


async def run_sampler(
    competition: Competition, client: ExchangeClient, interval: float
) -> None:
    """Sample forever; failures are logged and the next tick retries."""
    while True:
        started = time.monotonic()
        try:
            await sample(competition, client)
        except ExchangeUnavailable as error:
            _log.warning("exchange sample failed: %s", error)
        except Exception:
            _log.exception("competition tick failed; state kept from the last tick")
        await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))


@dataclass(frozen=True, slots=True)
class Environment:
    """Everything configured from WEBSITE_* variables."""

    database: Database
    http: httpx2.AsyncClient
    competition: Competition
    exchange: ExchangeClient
    redis: Redis | None  # None when bots are not configured
    bots: BotRegistry | None

    async def close(self) -> None:
        await self.http.aclose()
        if self.redis is not None:
            await self.redis.aclose()
        self.database.close()


def from_environment() -> Environment | None:
    """Configure competition and bots from WEBSITE_* variables.

    None when WEBSITE_STATE_DIR is unset. Bots are configured only when
    WEBSITE_REDIS_URL is set as well.
    """
    state_dir = os.environ.get("WEBSITE_STATE_DIR")
    if not state_dir:
        return None
    token = _read_secret("WEBSITE_EXCHANGE_TOKEN_FILE", "observer token")
    redis_url = os.environ.get("WEBSITE_REDIS_URL")
    redis_password = None
    if redis_url and os.environ.get("WEBSITE_REDIS_PASSWORD_FILE"):
        redis_password = _read_secret("WEBSITE_REDIS_PASSWORD_FILE", "Redis password")

    database = Database.open(state_dir)
    url = os.environ.get("WEBSITE_EXCHANGE_URL", "http://127.0.0.1:8000")
    http = httpx2.AsyncClient(base_url=url, timeout=5.0)
    redis = bots = None
    if redis_url:
        redis = Redis.from_url(
            redis_url, password=redis_password, decode_responses=True
        )
        runner = BotRunnerClient(
            redis, engine_id=os.environ.get("WEBSITE_BOT_ENGINE_ID", "default")
        )
        bots = BotRegistry(BotRegistryStore(database), Path(state_dir), runner)
    return Environment(
        database=database,
        http=http,
        competition=Competition(CompetitionDataStore(database)),
        exchange=ExchangeClient(http, token),
        redis=redis,
        bots=bots,
    )


def _read_secret(variable: str, what: str) -> str:
    """Read a one-line secret from the file named by `variable`."""
    path = os.environ.get(variable)
    if not path:
        raise ConfigurationError(f"{variable} must name the {what} file")
    try:
        secret = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as error:
        raise ConfigurationError(f"Cannot read the {what} file: {error}") from None
    if not secret:
        raise ConfigurationError(f"The {what} file is empty")
    return secret


class StartBot(BaseModel):
    """The body of POST /bots/{id}/start."""

    instrument_id: str


class NewBot(BaseModel):
    """The body of POST /bots."""

    name: str
    source: str  # the strategy's .py file


def _bot(bot: Bot) -> dict:
    return {
        "bot_id": bot.bot_id,
        "name": bot.name,
        "created_at": _time(bot.created_at),
        "script_sha256": bot.script_sha256,
        "desired": bot.desired.value,
        "status": None if bot.status is None else bot.status.value,
        "status_reason": bot.status_reason,
        "status_at": _time(bot.status_at),
        "instrument_id": bot.instrument_id,
    }


@contextmanager
def _bot_errors() -> Iterator[None]:
    """Turn bot registry failures into API errors."""
    try:
        yield
    except InvalidBot as error:
        raise _Error(error.code, 422, detail=error.detail) from None
    except UnknownBot:
        raise _Error("unknown_bot", 404) from None
    except BotNameTaken:
        raise _Error("bot_name_taken", 409) from None
    except AccountBusy:
        raise _Error("account_busy", 409) from None
    except BotRunning:
        raise _Error("bot_running", 409) from None
    except TooManyBots:
        raise _Error("too_many_bots", 409) from None
    except BotRunnerUnavailable:
        raise _Error("bot_runner_unavailable", 503) from None


def create_app(
    *,
    competition: Competition | None = None,
    exchange: ExchangeClient | None = None,
    bots: BotRegistry | None = None,
    sample_interval: float | None = SAMPLE_INTERVAL,
    follow_reports: bool = True,
) -> FastAPI:
    """Build the website app.

    With no arguments, everything is configured from the environment;
    competition routes return 503 without WEBSITE_STATE_DIR and bot routes
    without WEBSITE_REDIS_URL. Tests inject the parts instead;
    sample_interval=None runs no sampler and follow_reports=False reads no
    bot reports.
    """
    environment = None
    if competition is None and exchange is None and bots is None:
        environment = from_environment()
        if environment is not None:
            competition = environment.competition
            exchange = environment.exchange
            bots = environment.bots

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = []
        if competition is not None and exchange is not None and sample_interval:
            tasks.append(
                asyncio.create_task(run_sampler(competition, exchange, sample_interval))
            )
        if bots is not None and follow_reports:
            tasks.append(asyncio.create_task(bots.follow_reports()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if environment is not None:
                await environment.close()

    app = FastAPI(
        title="Prague Quant Club Website",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.exception_handler(_Error)
    async def error(request, error: _Error):
        body = {"error": error.code}
        if error.detail is not None:
            body["detail"] = error.detail
        return JSONResponse(body, status_code=error.status, headers=error.headers)

    @app.get("/health")
    async def health() -> dict[str, str]:
        """Report backend liveness without contacting the exchange."""
        return {"status": "ok"}

    def ready() -> Competition:
        if competition is None:
            raise _Error("competition_unavailable", 503)
        return competition

    def current() -> Snapshot:
        snapshot = ready().snapshot
        if (
            snapshot is None
            or not any(mark is not None for mark in snapshot.marks.values())
            or datetime.now(UTC) - snapshot.computed_at > STALE_AFTER
        ):
            raise _Error("rankings_unavailable", 503)
        return snapshot

    def kind(value: str) -> Period:
        try:
            return Period(value)
        except ValueError:
            raise _Error("unknown_period", 404) from None

    async def caller(authorization: str | None) -> str:
        if exchange is None:
            raise _Error("competition_unavailable", 503)
        if not authorization:
            raise _Error(
                "authentication_required",
                401,
                {"WWW-Authenticate": 'Bearer realm="website"'},
            )
        try:
            return await exchange.identity(authorization)
        except IdentityRejected as rejected:
            raise _Error(
                rejected.body.get("error", "invalid_token"), rejected.status
            ) from None
        except ExchangeUnavailable:
            raise _Error("exchange_unavailable", 503) from None

    @app.get("/competition/leaderboard")
    async def leaderboard(response: Response) -> dict:
        """Public standings per period: rank, account ID and return only."""
        snapshot = current()
        response.headers["Cache-Control"] = "no-store"
        return {
            "computed_at": _time(snapshot.computed_at),
            "periods": {
                standings.period.value: {
                    **_period(standings),
                    "rows": _rows(standings.rows),
                }
                for standings in snapshot.standings.values()
            },
        }

    @app.get("/competition/standings")
    async def standings_list(period: str) -> dict:
        """Finished periods with frozen final standings, newest first."""
        frozen = ready().store.frozen_list(kind(period))
        return {
            "data": [
                {
                    "period": item.period,
                    "start": _time(item.start),
                    "end": _time(item.end),
                    "local_start": periods.local_date(item.start).isoformat(),
                    "frozen_at": _time(item.frozen_at),
                    "participant_count": len(item.rows),
                }
                for item in frozen
            ]
        }

    @app.get("/competition/standings/{period}/{local_start}")
    async def standings(period: str, local_start: str) -> dict:
        """One finished period's frozen standings, named by its local start date."""
        selected = kind(period)
        if selected == Period.CONTINUOUS:
            raise _Error("unknown_period", 404)
        try:
            day = date.fromisoformat(local_start)
        except ValueError:
            raise _Error("unknown_standings", 404) from None
        start = periods.start(
            selected, datetime.combine(day, datetime.min.time(), periods.ZONE)
        )
        item = ready().store.frozen(selected, start)
        if item is None or periods.local_date(start) != day:
            raise _Error("unknown_standings", 404)
        return {
            "period": item.period,
            "start": _time(item.start),
            "end": _time(item.end),
            "frozen_at": _time(item.frozen_at),
            "participant_count": len(item.rows),
            "rows": _rows(item.rows),
        }

    @app.get("/competition/me")
    async def me(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> dict:
        """The caller's value, return, rank and neighbourhood per period."""
        account = await caller(authorization)
        snapshot = current()
        if account not in snapshot.values:
            raise _Error("account_not_found", 404)
        response.headers["Cache-Control"] = "no-store"
        value = snapshot.values[account]
        result = {}
        for standings in snapshot.standings.values():
            position = standings.positions[account]
            nearby = []
            if position.rank is not None:
                index = next(
                    i for i, row in enumerate(standings.rows) if row[1] == account
                )
                nearby = _rows(standings.rows[max(0, index - 2) : index + 3])
            result[standings.period.value] = {
                **_period(standings),
                "return_percent": _percent(position.ret),
                "baseline_value": _value(position.baseline),
                "rank": position.rank,
                "unranked_reason": position.reason,
                "neighbourhood": nearby,
            }
        return {
            "account_id": account,
            "computed_at": _time(snapshot.computed_at),
            "funding": "funded" if snapshot.funded[account] else "unlimited",
            "value": _value(value),
            "periods": result,
        }

    @app.get("/competition/me/series")
    async def me_series(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> dict:
        """The caller's value every 10 minutes over at most one year."""
        account = await caller(authorization)
        points = ready().series(account)
        response.headers["Cache-Control"] = "no-store"
        return {
            "account_id": account,
            "interval_seconds": 600,
            "points": [
                {"at": _time(at), "value": _value(value)} for at, value in points
            ],
        }

    # ---- Bots ----

    def registry() -> BotRegistry:
        if bots is None:
            raise _Error("bots_unavailable", 503)
        return bots

    @app.get("/bots")
    async def my_bots(
        response: Response, authorization: Annotated[str | None, Header()] = None
    ) -> dict:
        """The caller's bots, with what was asked and what runs."""
        account = await caller(authorization)
        response.headers["Cache-Control"] = "no-store"
        return {
            "account_id": account,
            "data": [_bot(bot) for bot in registry().bots(account)],
        }

    @app.post("/bots", status_code=201)
    async def register_bot(
        body: NewBot, authorization: Annotated[str | None, Header()] = None
    ) -> dict:
        """Register a strategy as a new, stopped bot of the caller's account."""
        account = await caller(authorization)
        with _bot_errors():
            bot = registry().register(
                account, body.name, body.source, datetime.now(UTC)
            )
        return _bot(bot)

    @app.post("/bots/{bot_id}/start")
    async def start_bot(
        bot_id: int,
        body: StartBot,
        authorization: Annotated[str | None, Header()] = None,
    ) -> dict:
        """Ask for the bot to run on an instrument; `status` follows the bot
        runner's reports."""
        account = await caller(authorization)
        bots = registry()
        try:
            listed = await exchange.instrument_ids()
        except ExchangeUnavailable:
            raise _Error("exchange_unavailable", 503) from None
        if body.instrument_id not in listed:
            raise _Error("unknown_instrument", 422)
        with _bot_errors():
            bot = await bots.start(
                account, bot_id, body.instrument_id, datetime.now(UTC)
            )
        return _bot(bot)

    @app.post("/bots/{bot_id}/stop")
    async def stop_bot(
        bot_id: int, authorization: Annotated[str | None, Header()] = None
    ) -> dict:
        """Ask for the bot to stop; `status` follows the bot runner's reports."""
        account = await caller(authorization)
        with _bot_errors():
            bot = await registry().stop(account, bot_id, datetime.now(UTC))
        return _bot(bot)

    @app.delete("/bots/{bot_id}", status_code=204)
    async def delete_bot(
        bot_id: int, authorization: Annotated[str | None, Header()] = None
    ) -> Response:
        """Remove a stopped bot; a running bot must be stopped first."""
        account = await caller(authorization)
        with _bot_errors():
            registry().delete(account, bot_id)
        return Response(status_code=204)

    return app
