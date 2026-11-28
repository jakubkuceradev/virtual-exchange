"""Turn strategy source code into a strategy class; runs inside a worker.

The source is written to the given directory and imported as its own module.
Unless a class name is given, the strategy class is the one concrete
``BaseStrategy`` subclass *defined in* that file: imported classes and abstract
helper bases do not count, and zero or several candidates are refused.
"""

import hashlib
import importlib.util
import inspect
import sys
from pathlib import Path

from bot_runner.strategy.abc_strategy import BaseStrategy


class StrategyError(Exception):
    """The source does not define exactly one usable strategy class."""


def load_strategy_class(
    source: str, directory: Path, class_name: str | None = None
) -> type[BaseStrategy]:
    digest = hashlib.sha256(source.encode()).hexdigest()
    module_name = f"bot_runner_strategy_{digest}"
    # The file name comes from the hash only, never from caller-supplied text.
    path = directory / f"{module_name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module  # dataclasses and pickling look here
    try:
        spec.loader.exec_module(module)
    except Exception as error:
        del sys.modules[module_name]
        raise StrategyError(f"the strategy failed to import: {error!r}") from error
    found = [
        value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, BaseStrategy)
        and value.__module__ == module_name
        and not inspect.isabstract(value)
        and class_name in (None, value.__name__)
    ]
    if len(found) != 1:
        del sys.modules[module_name]
        if class_name is not None:
            raise StrategyError(f"no concrete BaseStrategy subclass {class_name!r}")
        names = ", ".join(cls.__qualname__ for cls in found) or "none"
        raise StrategyError(
            f"the strategy must define exactly one concrete BaseStrategy "
            f"subclass; found {names}"
        )
    return found[0]
