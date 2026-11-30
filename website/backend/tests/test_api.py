"""Exercise the website application with a mocked exchange transport."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import anyio
import fakeredis
import httpx2
import pytest
from fastapi.testclient import TestClient

from pqc_website.api import create_app, sample
from pqc_website.bot_runner_client import BotRunnerClient
from pqc_website.data_access.bot_registry_store import BotRegistryStore
from pqc_website.data_access.competition_store import CompetitionDataStore
from pqc_website.data_access.database import Database
from pqc_website.exchange_client import AccountRow, ExchangeClient, Market
from pqc_website.service.bot_registry import BotRegistry
from pqc_website.service.competition import Competition

D = Decimal
CREATED = datetime(2026, 1, 1, tzinfo=UTC)
TOKENS = {"Bearer alice-token": "alice", "Bearer carol-token": "carol"}


INSTRUMENTS = [
    {"instrument_id": "QC-EUR", "base_asset": "QC", "quote_asset": "EUR"},
    {"instrument_id": "QCX-EUR", "base_asset": "QCX", "quote_asset": "EUR"},
]
MARKETS = tuple(Market(*i.values()) for i in INSTRUMENTS)


class FakeExchange:
    """Answer the published exchange routes the backend uses.

    QC-EUR has the book and trades below; QCX-EUR has no market yet. Like the
    real exchange, market data needs a listed instrument_id.
    """

    def __init__(self):
        self.accounts = [
            ("alice", "funded", "1000", "0", 0),
            ("bob", "funded", "1000", "0", 0),
            ("carol", "unlimited", "0", "0", 0),
            ("dave", "funded", "1000", "0", 0),
        ]
        self.bids, self.asks, self.trades = ["99"], ["101"], []
        self.requests = []

    def rows(self):
        return [
            AccountRow(a, f == "funded", CREATED, {"EUR": D(c), "QC": D(q)}, n)
            for a, f, c, q, n in self.accounts
        ]

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/accounts":
            assert request.headers["Authorization"] == "Bearer observer"
            rows = [
                {
                    "account_id": a,
                    "funding": f,
                    "created_at": CREATED.isoformat(),
                    "totals": {"EUR": c, "QC": q, "QCX": "0"},
                    "fill_count": n,
                }
                for a, f, c, q, n in self.accounts
            ]
            return httpx2.Response(200, json={"commit_id": 1, "data": rows})
        if path in ("/book", "/trades"):
            instrument = request.url.params.get("instrument_id")
            if instrument is None:
                return httpx2.Response(400, json={"error": "invalid_request"})
            if instrument not in {i["instrument_id"] for i in INSTRUMENTS}:
                return httpx2.Response(400, json={"error": "invalid_instrument"})
            qc = instrument == "QC-EUR"
            if path == "/book":
                book = {
                    "bids": [{"price": p, "quantity": "1"} for p in self.bids if qc],
                    "asks": [{"price": p, "quantity": "1"} for p in self.asks if qc],
                }
                return httpx2.Response(200, json={"data": book})
            trades = [{"price": p} for p in self.trades if qc]
            return httpx2.Response(200, json={"data": trades})
        if path == "/instruments":
            return httpx2.Response(200, json={"process_id": "p", "data": INSTRUMENTS})
        if path == "/identity":
            account = TOKENS.get(request.headers.get("Authorization"))
            if account is None:
                return httpx2.Response(401, json={"error": "invalid_token"})
            return httpx2.Response(200, json={"account_id": account, "permissions": []})
        return httpx2.Response(404, json={"error": "not_found"})


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def setup():
    fake = FakeExchange()
    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(fake), base_url="http://exchange"
    )
    competition = Competition(CompetitionDataStore(Database.memory()))
    exchange = ExchangeClient(http, "observer")
    app = create_app(competition=competition, exchange=exchange, sample_interval=None)
    return fake, competition, exchange, app


PRICE = D(100)


def tick(competition, fake, now, price=PRICE):
    competition.observe(now, fake.rows(), MARKETS, {"QC-EUR": price})


def ranked_state(fake, competition):
    now = datetime.now(UTC) - timedelta(seconds=30)
    tick(competition, fake, now)
    fake.accounts = [
        ("alice", "funded", "1100", "0", 1),
        ("bob", "funded", "950", "0", 1),
        ("carol", "unlimited", "5000", "-40", 1),
        ("dave", "funded", "1000", "0", 0),
    ]
    tick(competition, fake, now + timedelta(seconds=10))


def test_health_reports_liveness():
    with TestClient(create_app()) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    "path", ["/does-not-exist", "/orders", "/docs", "/openapi.json"]
)
def test_unimplemented_routes_are_not_exposed(path):
    with TestClient(create_app()) as client:
        assert client.get(path).status_code == 404


def test_competition_is_unavailable_without_configuration(monkeypatch):
    monkeypatch.delenv("WEBSITE_STATE_DIR", raising=False)
    with TestClient(create_app()) as client:
        response = client.get("/competition/leaderboard")
    assert response.status_code == 503
    assert response.json() == {"error": "competition_unavailable"}


@pytest.mark.anyio
async def test_sample_reads_published_routes_and_prefers_the_mid(setup):
    fake, competition, exchange, _ = setup
    await sample(competition, exchange)
    assert competition.snapshot.marks == {"QC-EUR": D(100), "QCX-EUR": None}
    fake.asks = []
    fake.trades = ["97"]
    await sample(competition, exchange)
    assert competition._marks["QC-EUR"].samples[-1][1] == D(97)
    requested = [(r.url.path, r.url.params.get("instrument_id")) for r in fake.requests]
    assert requested == [
        ("/accounts", None),
        ("/instruments", None),
        ("/book", "QC-EUR"),
        ("/book", "QCX-EUR"),
        ("/trades", "QCX-EUR"),  # no book: the last trade instead
        ("/accounts", None),
        ("/instruments", None),
        ("/book", "QC-EUR"),
        ("/trades", "QC-EUR"),
        ("/book", "QCX-EUR"),
        ("/trades", "QCX-EUR"),
    ]


def test_public_leaderboard_exposes_only_rank_account_and_return(setup):
    fake, competition, _, app = setup
    ranked_state(fake, competition)
    with TestClient(app) as client:
        response = client.get("/competition/leaderboard")
    assert response.status_code == 200
    body = response.json()
    weekly = body["periods"]["weekly"]
    assert weekly["participant_count"] == 2
    assert weekly["rows"] == [
        {"rank": 1, "account_id": "alice", "return_percent": "10.000000"},
        {"rank": 2, "account_id": "bob", "return_percent": "-5.000000"},
    ]
    assert set(body["periods"]) == {"continuous", "weekly", "monthly", "yearly"}
    # Criterion 7: no balances, holdings or values anywhere in public output.
    text = json.dumps(body)
    for leaked in ("cash", "asset", "value", "1100", "950", "5000"):
        assert leaked not in text


def test_caller_sees_value_rank_neighbourhood_and_unranked_reason(setup):
    fake, competition, _, app = setup
    ranked_state(fake, competition)
    alice_auth = {"Authorization": "Bearer alice-token"}
    with TestClient(app) as client:
        assert client.get("/competition/me").status_code == 401
        bad = client.get("/competition/me", headers={"Authorization": "Bearer x"})
        assert (bad.status_code, bad.json()) == (401, {"error": "invalid_token"})
        alice = client.get("/competition/me", headers=alice_auth).json()
        carol = client.get(
            "/competition/me", headers={"Authorization": "Bearer carol-token"}
        ).json()
        series = client.get("/competition/me/series", headers=alice_auth).json()
    assert alice["value"] == "1100.00000000"
    weekly = alice["periods"]["weekly"]
    assert (weekly["rank"], weekly["return_percent"]) == (1, "10.000000")
    assert weekly["baseline_value"] == "1000.00000000"
    assert [row["account_id"] for row in weekly["neighbourhood"]] == ["alice", "bob"]
    assert carol["funding"] == "unlimited"
    assert carol["periods"]["weekly"]["rank"] is None
    assert carol["periods"]["weekly"]["unranked_reason"] == "not_funded"
    assert carol["periods"]["weekly"]["neighbourhood"] == []
    assert series["interval_seconds"] == 600
    assert series["points"][0]["value"] == "1000.00000000"


def test_stale_rankings_are_unavailable(setup):
    fake, competition, _, app = setup
    tick(competition, fake, datetime.now(UTC) - timedelta(minutes=3))
    with TestClient(app) as client:
        response = client.get("/competition/leaderboard")
    assert (response.status_code, response.json()) == (
        503,
        {"error": "rankings_unavailable"},
    )


def test_frozen_standings_are_listed_and_named_by_local_start(setup):
    fake, competition, _, app = setup
    monday = datetime(2026, 11, 8, 23, 0, tzinfo=UTC)
    tick(competition, fake, monday - timedelta(days=7, seconds=10))
    tick(competition, fake, monday - timedelta(days=7))
    fake.accounts[0] = ("alice", "funded", "1100", "0", 1)
    tick(competition, fake, monday - timedelta(seconds=10))
    tick(competition, fake, monday)
    with TestClient(app) as client:
        listing = client.get("/competition/standings?period=weekly").json()["data"]
        detail = client.get(
            f"/competition/standings/weekly/{listing[0]['local_start']}"
        )
        missing = client.get("/competition/standings/weekly/2026-11-03")
    assert listing[0]["local_start"] == "2026-11-02"
    assert detail.json()["rows"] == [
        {"rank": 1, "account_id": "alice", "return_percent": "10.000000"}
    ]
    assert missing.status_code == 404


# ---- Bots ----

ALICE = {"Authorization": "Bearer alice-token"}
CAROL = {"Authorization": "Bearer carol-token"}
STRATEGY = "class Maker(BaseStrategy):\n    pass\n"
START = {"instrument_id": "QC-EUR"}


@pytest.fixture
def bots_app(tmp_path):
    fake = FakeExchange()
    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(fake), base_url="http://exchange"
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    bots = BotRegistry(
        BotRegistryStore(Database.memory()), tmp_path, BotRunnerClient(redis)
    )
    app = create_app(
        exchange=ExchangeClient(http, "observer"),
        bots=bots,
        sample_interval=None,
        follow_reports=False,
    )
    return app, redis


def test_bots_are_unavailable_without_a_bot_runner(setup):
    *_, app = setup
    with TestClient(app) as client:
        response = client.get("/bots", headers=ALICE)
    assert response.status_code == 503
    assert response.json() == {"error": "bots_unavailable"}


def test_bot_routes_need_a_token(bots_app):
    app, _ = bots_app
    with TestClient(app) as client:
        assert client.get("/bots").status_code == 401
        assert client.post("/bots/1/start", json=START).status_code == 401


def test_a_participant_registers_starts_and_stops_a_bot(bots_app):
    app, redis = bots_app
    with TestClient(app) as client:
        created = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        )
        assert created.status_code == 201
        bot = created.json()
        assert (bot["name"], bot["desired"], bot["status"]) == (
            "maker",
            "stopped",
            None,
        )

        started = client.post(f"/bots/{bot['bot_id']}/start", headers=ALICE, json=START)
        assert started.status_code == 200
        assert (started.json()["desired"], started.json()["status"]) == (
            "running",
            "starting",
        )

        listed = client.get("/bots", headers=ALICE).json()
        assert listed["account_id"] == "alice"
        assert [b["bot_id"] for b in listed["data"]] == [bot["bot_id"]]
        assert client.get("/bots", headers=CAROL).json()["data"] == []

        stopped = client.post(f"/bots/{bot['bot_id']}/stop", headers=ALICE)
        assert stopped.json()["status"] == "stopping"

        commands = client.portal.call(redis.xrange, "bot-runner:default:commands")
    assert [json.loads(f["command"])["type"] for _, f in commands] == [
        "start",
        "stop",
    ]


def test_bot_errors_have_codes(bots_app):
    app, _ = bots_app
    with TestClient(app) as client:
        bot = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        ).json()
        again = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        )
        assert (again.status_code, again.json()) == (409, {"error": "bot_name_taken"})

        broken = client.post(
            "/bots", headers=ALICE, json={"name": "broken", "source": "def f(:\n"}
        )
        assert broken.status_code == 422
        assert broken.json()["error"] == "invalid_strategy"
        assert broken.json()["detail"].startswith("Line 1")

        foreign = client.post(f"/bots/{bot['bot_id']}/start", headers=CAROL, json=START)
        assert (foreign.status_code, foreign.json()) == (
            404,
            {"error": "unknown_bot"},
        )

        other = client.post(
            "/bots", headers=ALICE, json={"name": "other", "source": STRATEGY}
        ).json()
        client.post(f"/bots/{bot['bot_id']}/start", headers=ALICE, json=START)
        busy = client.post(f"/bots/{other['bot_id']}/start", headers=ALICE, json=START)
        assert (busy.status_code, busy.json()) == (409, {"error": "account_busy"})


def test_the_app_applies_bot_runner_reports_in_the_background(tmp_path):
    fake = FakeExchange()
    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(fake), base_url="http://exchange"
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    bots = BotRegistry(
        BotRegistryStore(Database.memory()),
        tmp_path,
        BotRunnerClient(redis, block_ms=10),
    )
    app = create_app(
        exchange=ExchangeClient(http, "observer"), bots=bots, sample_interval=None
    )
    with TestClient(app) as client:
        bot = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        ).json()
        client.post(f"/bots/{bot['bot_id']}/start", headers=ALICE, json=START)
        run_id = bots.bots("alice")[0].run_id
        status = {
            "bot_run_id": run_id,
            "state": "running",
            "reason": None,
            "engine_id": "default",
            "at": datetime.now(UTC).isoformat(),
        }
        client.portal.call(
            redis.xadd, "bot-runner:status", {"status": json.dumps(status)}
        )
        for _ in range(100):
            current = client.get("/bots", headers=ALICE).json()["data"][0]
            if current["status"] == "running":
                break
            client.portal.call(anyio.sleep, 0.01)
        assert current["status"] == "running"


def test_a_stopped_bot_is_deleted_and_a_running_one_refused(tmp_path):
    fake = FakeExchange()
    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(fake), base_url="http://exchange"
    )
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    bots = BotRegistry(
        BotRegistryStore(Database.memory()),
        tmp_path,
        BotRunnerClient(redis, block_ms=10),
    )
    app = create_app(
        exchange=ExchangeClient(http, "observer"), bots=bots, sample_interval=None
    )
    with TestClient(app) as client:
        bot = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        ).json()
        path = f"/bots/{bot['bot_id']}"
        client.post(f"{path}/start", headers=ALICE, json=START)
        running = client.delete(path, headers=ALICE)
        assert (running.status_code, running.json()) == (
            409,
            {"error": "bot_running"},
        )
        assert client.delete(path, headers=CAROL).status_code == 404
        client.post(f"{path}/stop", headers=ALICE)
        # Still stopping until the runner reports stopped.
        assert client.delete(path, headers=ALICE).status_code == 409
        commands = client.portal.call(redis.xrange, "bot-runner:default:commands")
        run_id = json.loads(commands[0][1]["command"])["bot_run_id"]
        status = {
            "bot_run_id": run_id,
            "state": "stopped",
            "reason": None,
            "engine_id": "default",
            "at": datetime.now(UTC).isoformat(),
        }
        client.portal.call(
            redis.xadd, "bot-runner:status", {"status": json.dumps(status)}
        )
        for _ in range(100):
            current = client.get("/bots", headers=ALICE).json()["data"][0]
            if current["status"] == "stopped":
                break
            client.portal.call(anyio.sleep, 0.01)
        assert client.delete(path, headers=ALICE).status_code == 204
        assert client.get("/bots", headers=ALICE).json()["data"] == []
        assert client.delete(path, headers=ALICE).status_code == 404


def test_the_eleventh_bot_is_refused(bots_app):
    app, _ = bots_app
    with TestClient(app) as client:
        for number in range(10):
            client.post(
                "/bots",
                headers=ALICE,
                json={"name": f"bot {number}", "source": STRATEGY},
            )
        refused = client.post(
            "/bots", headers=ALICE, json={"name": "extra", "source": STRATEGY}
        )
        assert (refused.status_code, refused.json()) == (
            409,
            {"error": "too_many_bots"},
        )


def test_a_bot_starts_on_a_listed_instrument_and_remembers_it(bots_app):
    app, redis = bots_app
    with TestClient(app) as client:
        bot = client.post(
            "/bots", headers=ALICE, json={"name": "maker", "source": STRATEGY}
        ).json()
        assert bot["instrument_id"] is None
        path = f"/bots/{bot['bot_id']}/start"
        unknown = client.post(path, headers=ALICE, json={"instrument_id": "NOPE"})
        assert (unknown.status_code, unknown.json()) == (
            422,
            {"error": "unknown_instrument"},
        )
        started = client.post(path, headers=ALICE, json={"instrument_id": "QCX-EUR"})
        assert started.json()["instrument_id"] == "QCX-EUR"
        listed = client.get("/bots", headers=ALICE).json()["data"][0]
        assert listed["instrument_id"] == "QCX-EUR"
        commands = client.portal.call(redis.xrange, "bot-runner:default:commands")
    sent = json.loads(commands[-1][1]["command"])
    assert (sent["type"], sent["instrument_id"]) == ("start", "QCX-EUR")
