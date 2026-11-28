"""Engine settings: the exchange, Redis, and defaults for every session."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from bot_runner.session.config import SessionConfig, exchange_url_from_env


@dataclass(frozen=True, slots=True)
class EngineConfig:
    exchange_url: str
    redis_url: str = field(repr=False)  # may carry a password
    #: Names this engine's command stream: ``bot-runner:<engine_id>:commands``.
    engine_id: str = "default"
    #: One status stream shared by all engines; entries carry the engine ID.
    status_key: str = "bot-runner:status"
    #: Where per-account tokens live until bot session grants exist.
    tokens_dir: Path = Path("tokens")
    #: Seconds a strategy worker gets to answer one callback, and to load.
    callback_timeout: float = 1.0
    load_timeout: float = 5.0
    request_timeout: float = 10.0
    max_requests_per_second: float | None = 20.0
    cancel_on_exit: bool = True

    @property
    def stream_key(self) -> str:
        return f"bot-runner:{self.engine_id}:commands"

    def session(self, name: str, instrument_id: str | None) -> SessionConfig:
        return SessionConfig(
            self.exchange_url,
            instrument_id,
            name=name,
            request_timeout=self.request_timeout,
            max_requests_per_second=self.max_requests_per_second,
            cancel_on_exit=self.cancel_on_exit,
        )

    @classmethod
    def from_env(cls) -> EngineConfig:
        """EXCHANGE_URL, REDIS_URL, BOT_TOKENS_DIR; optional ENGINE_ID and
        CALLBACK_TIMEOUT (seconds)."""
        redis_url = os.environ.get("REDIS_URL")
        if not redis_url:
            raise ValueError("REDIS_URL is not set")
        tokens = os.environ.get("BOT_TOKENS_DIR")
        if not tokens:
            raise ValueError("BOT_TOKENS_DIR is not set")
        optional = {}
        if engine_id := os.environ.get("ENGINE_ID"):
            optional["engine_id"] = engine_id
        if timeout := os.environ.get("CALLBACK_TIMEOUT"):
            optional["callback_timeout"] = float(timeout)
        return cls(
            exchange_url_from_env(), redis_url, tokens_dir=Path(tokens), **optional
        )
