"""Engine settings: the exchange, Redis, and defaults for every session."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from bot_runner.session.config import SessionConfig, exchange_url_from_env


@dataclass(frozen=True, slots=True)
class EngineConfig:
    exchange_url: str
    #: e.g. ``redis://engine-default@redis:6379/0``; the user names the engine's
    #: Redis ACL user. Keep the password out of it: use ``redis_password_file``.
    redis_url: str = field(repr=False)
    #: A file holding the Redis password; files, unlike environment variables,
    #: are not readable through ``/proc/<pid>/environ``.
    redis_password_file: Path | None = None
    #: Touched every few seconds while the engine's event loop runs, so a
    #: container health check can tell a live engine from a stalled one.
    heartbeat_file: Path | None = None
    #: Names this engine's command stream: ``bot-runner:<engine_id>:commands``.
    engine_id: str = "default"
    #: One status stream shared by all engines; entries carry the engine ID.
    status_key: str = "bot-runner:status"
    #: Redis streams of another venue's book and trades; when set, this
    #: engine's strategies see that market while it is fresh, and the
    #: exchange's own otherwise. None for engines that see only the exchange.
    market_book_key: str | None = None
    market_trades_key: str | None = None
    #: Names that venue to strategies (``ctx.market_source``).
    market_source: str = "hyperliquid"
    #: Where per-account tokens live until bot session grants exist.
    tokens_dir: Path = Path("tokens")
    #: Seconds a strategy worker gets to answer one callback, and to load.
    callback_timeout: float = 1.0
    load_timeout: float = 5.0
    request_timeout: float = 10.0
    max_requests_per_second: float | None = 20.0
    cancel_on_exit: bool = True
    #: Seconds (min, max) each session waits, at random, before sending an
    #: event's actions; for operator bots, so they do not react instantly.
    action_latency: tuple[float, float] | None = None

    @property
    def stream_key(self) -> str:
        return f"bot-runner:{self.engine_id}:commands"

    def session(
        self,
        name: str,
        instrument_id: str | None,
        action_latency: tuple[float, float] | None = None,
    ) -> SessionConfig:
        """Settings for one bot; ``action_latency`` overrides the engine's."""
        return SessionConfig(
            self.exchange_url,
            instrument_id,
            name=name,
            request_timeout=self.request_timeout,
            max_requests_per_second=self.max_requests_per_second,
            cancel_on_exit=self.cancel_on_exit,
            action_latency=(
                self.action_latency if action_latency is None else action_latency
            ),
        )

    def redis_password(self) -> str | None:
        if self.redis_password_file is None:
            return None
        try:
            password = self.redis_password_file.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise ValueError(
                f"cannot read REDIS_PASSWORD_FILE: {error.strerror}"
            ) from None
        if not password:
            raise ValueError("REDIS_PASSWORD_FILE is empty")
        return password

    @classmethod
    def from_env(cls) -> EngineConfig:
        """EXCHANGE_URL, REDIS_URL, BOT_TOKENS_DIR; optional REDIS_PASSWORD_FILE,
        ENGINE_ID, ENGINE_HEARTBEAT_FILE, CALLBACK_TIMEOUT (seconds),
        ACTION_LATENCY (milliseconds), MAX_REQUESTS_PER_SECOND (per bot;
        0 disables pacing), and MARKET_BOOK_STREAM with
        MARKET_TRADES_STREAM and MARKET_SOURCE."""
        redis_url = os.environ.get("REDIS_URL")
        if not redis_url:
            raise ValueError("REDIS_URL is not set")
        tokens = os.environ.get("BOT_TOKENS_DIR")
        if not tokens:
            raise ValueError("BOT_TOKENS_DIR is not set")
        optional = {}
        if password_file := os.environ.get("REDIS_PASSWORD_FILE"):
            optional["redis_password_file"] = Path(password_file)
        if heartbeat := os.environ.get("ENGINE_HEARTBEAT_FILE"):
            optional["heartbeat_file"] = Path(heartbeat)
        if book_key := os.environ.get("MARKET_BOOK_STREAM"):
            trades_key = os.environ.get("MARKET_TRADES_STREAM")
            if not trades_key:
                raise ValueError("MARKET_BOOK_STREAM needs MARKET_TRADES_STREAM")
            optional["market_book_key"] = book_key
            optional["market_trades_key"] = trades_key
            if source := os.environ.get("MARKET_SOURCE"):
                optional["market_source"] = source
        if engine_id := os.environ.get("ENGINE_ID"):
            optional["engine_id"] = engine_id
        if timeout := os.environ.get("CALLBACK_TIMEOUT"):
            optional["callback_timeout"] = float(timeout)
        if rate := os.environ.get("MAX_REQUESTS_PER_SECOND"):
            optional["max_requests_per_second"] = float(rate) or None
        if latency := os.environ.get("ACTION_LATENCY"):
            optional["action_latency"] = parse_latency(latency)
        return cls(
            exchange_url_from_env(), redis_url, tokens_dir=Path(tokens), **optional
        )


def parse_latency(text: str) -> tuple[float, float]:
    """``"20-150"`` or ``"50"`` milliseconds as (min, max) seconds."""
    low, _, high = text.partition("-")
    try:
        bounds = (float(low) / 1000, float(high or low) / 1000)
    except ValueError:
        raise ValueError(
            f"ACTION_LATENCY must be MIN-MAX or MS milliseconds, not {text!r}"
        ) from None
    if not 0 <= bounds[0] <= bounds[1]:
        raise ValueError(f"ACTION_LATENCY needs 0 <= min <= max, not {text!r}")
    return bounds
