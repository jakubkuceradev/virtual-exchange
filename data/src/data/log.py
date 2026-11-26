"""Process-wide logging setup; call ``setup_logging()`` once from the entry point."""

import logging

from data.config import LOG_LEVEL

LOG_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-7s %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(level: str | int = LOG_LEVEL) -> None:
    logging.basicConfig(level=level, format=LOG_FORMAT, datefmt=DATE_FORMAT)
    # the websockets library logs every frame at DEBUG; cap it at INFO
    root_level = logging.getLogger().level
    logging.getLogger("websockets").setLevel(max(root_level, logging.INFO))
    # send Python warnings through the same handler so they get timestamps
    logging.captureWarnings(True)
