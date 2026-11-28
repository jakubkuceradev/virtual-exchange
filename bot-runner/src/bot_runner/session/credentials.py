"""Where a session's exchange token comes from.

A session asks its ``CredentialProvider`` for a token when it starts. Today the
token is a configured one (``StaticToken``, ``TokenDirectory``). With bot
session grants, a provider will redeem the grant from the start command with
the engine's own credential, so no usable secret passes through Redis; sessions
do not change.
"""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

# Account IDs become file names: no separators, no leading dot.
_SAFE_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")


class CredentialError(Exception):
    """No credential is available for this session; retrying will not help."""


class CredentialProvider(Protocol):
    async def token(self) -> str:
        """The bearer token the session authenticates with."""
        ...


@dataclass(frozen=True, slots=True)
class StaticToken:
    value: str = field(repr=False)

    async def token(self) -> str:
        return self.value

    @classmethod
    def from_env(cls) -> StaticToken:
        """BOT_TOKEN, or the contents of the file named by BOT_TOKEN_FILE."""
        token = os.environ.get("BOT_TOKEN")
        if not token and (path := os.environ.get("BOT_TOKEN_FILE")):
            token = Path(path).read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("set BOT_TOKEN or BOT_TOKEN_FILE")
        return cls(token)


@dataclass(frozen=True, slots=True)
class TokenDirectory:
    """Development stand-in for bot session grants: ``<directory>/<account_id>``.

    The token stays on the engine's machine; start commands carry only the
    account ID.
    """

    directory: Path

    def for_account(self, account_id: str) -> StaticToken:
        if not _SAFE_NAME.fullmatch(account_id):
            raise CredentialError(f"account ID {account_id!r} is not a safe name")
        path = self.directory / account_id
        try:
            token = path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise CredentialError(
                f"no token for account {account_id}: {error.strerror}"
            ) from None
        if not token:
            raise CredentialError(f"the token file for account {account_id} is empty")
        return StaticToken(token)
