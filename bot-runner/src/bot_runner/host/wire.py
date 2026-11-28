"""JSON form of what crosses the engine/worker pipe: events, contexts, actions.

Records are frozen dataclasses; they are encoded field by field (decimals as
strings, datetimes in ISO format, enums by value) and decoded using their type
annotations, so new fields need no codec changes. Events and actions carry
their class name as ``type``.
"""

import dataclasses
import types
import typing
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import Enum
from functools import cache
from types import MappingProxyType
from typing import Any

from bot_runner.host.events import (
    BookChanged,
    Event,
    Filled,
    OrderChanged,
    Rejected,
    Started,
    TimerFired,
    TradeHappened,
)
from bot_runner.strategy.actions import Action, Cancel, CancelAll, Place
from bot_runner.strategy.context import Context

EVENTS = {
    cls.__name__: cls
    for cls in (
        Started,
        BookChanged,
        TradeHappened,
        OrderChanged,
        Filled,
        TimerFired,
        Rejected,
    )
}
ACTIONS = {cls.__name__: cls for cls in (Place, Cancel, CancelAll)}


class WireError(Exception):
    """A message that does not decode into the expected record."""


def encode(value: Any) -> Any:
    if isinstance(value, Place | Cancel | CancelAll):
        return encode_action(value)
    if dataclasses.is_dataclass(value):
        return {f.name: encode(getattr(value, f.name)) for f in _fields(type(value))}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {key: encode(item) for key, item in value.items()}
    if isinstance(value, tuple | list):
        return [encode(item) for item in value]
    return value


def encode_event(event: Event) -> dict[str, Any]:
    return {"type": type(event).__name__, **encode(event)}


def decode_event(raw: dict[str, Any]) -> Event:
    return _decode_tagged(EVENTS, raw)


def encode_action(action: Action) -> dict[str, Any]:
    fields = {f.name: encode(getattr(action, f.name)) for f in _fields(type(action))}
    return {"type": type(action).__name__, **fields}


def decode_action(raw: dict[str, Any]) -> Action:
    return _decode_tagged(ACTIONS, raw)


def decode_context(raw: dict[str, Any]) -> Context:
    return _decode(Context, raw)


def _decode_tagged(kinds: dict[str, type], raw: dict[str, Any]) -> Any:
    try:
        cls = kinds[raw["type"]]
        fields = {k: v for k, v in raw.items() if k != "type"}
    except (KeyError, TypeError, AttributeError) as error:
        raise WireError(f"not a tagged record: {error!r}") from None
    return _decode(cls, fields)


def _decode(hint: Any, raw: Any) -> Any:
    try:
        return _convert(hint, raw)
    except WireError:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError) as error:
        raise WireError(f"cannot decode {hint}: {error!r}") from None


def _convert(hint: Any, raw: Any) -> Any:
    if isinstance(hint, typing.TypeAliasType) and hint is Action:
        return decode_action(raw)
    origin = typing.get_origin(hint)
    if origin in (types.UnionType, typing.Union):
        options = typing.get_args(hint)
        if raw is None and type(None) in options:
            return None
        (inner,) = [option for option in options if option is not type(None)]
        return _convert(inner, raw)
    if origin is tuple:
        item = typing.get_args(hint)[0]
        return tuple(_convert(item, value) for value in raw)
    if origin is not None and issubclass(origin, Mapping):
        _, item = typing.get_args(hint)
        return MappingProxyType({str(k): _convert(item, v) for k, v in raw.items()})
    if dataclasses.is_dataclass(hint):
        if not isinstance(raw, dict):
            raise TypeError(f"expected an object, got {type(raw).__name__}")
        annotations = _hints(hint)
        return hint(
            **{
                f.name: _convert(annotations[f.name], raw[f.name])
                for f in _fields(hint)
            }
        )
    if hint is Decimal:
        if not isinstance(raw, str):
            raise TypeError("decimals travel as strings")
        return Decimal(raw)
    if hint is datetime:
        return datetime.fromisoformat(raw)
    if isinstance(hint, type) and issubclass(hint, Enum):
        return hint(raw)
    if hint is float and isinstance(raw, int | float):
        return float(raw)
    if hint in (str, int, bool) and isinstance(raw, hint):
        return raw
    raise TypeError(f"expected {hint}, got {type(raw).__name__}")


@cache
def _fields(cls: type) -> tuple[dataclasses.Field, ...]:
    return dataclasses.fields(cls)


@cache
def _hints(cls: type) -> dict[str, Any]:
    return typing.get_type_hints(cls)
