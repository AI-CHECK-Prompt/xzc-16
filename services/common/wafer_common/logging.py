"""带模块前缀的日志器, 方便 grep 定位"""
import logging
import sys

from .config import settings


_PREFIXES = {
    "ingestor": "【INGEST】",
    "recognizer": "【RECOG】",
    "api": "【API】",
    "sim": "【SIM】",
    "cdc": "【CDC】",
}


def get_logger(name: str) -> logging.Logger:
    log = logging.getLogger(name)
    if not log.handlers:
        h = logging.StreamHandler(sys.stdout)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
    log.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    return log
