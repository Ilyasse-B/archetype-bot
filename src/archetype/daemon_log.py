"""
daemon file logging.

stdout stays on. a rotating file under data/logs keeps the same lines,
with api keys stripped out of urls.
"""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

# 5 mb, then roll. keep 5 old files.
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5
_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

# query keys that sometimes carry a secret. helius puts the key in the url.
_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:api-key|api_key|apikey|key|token|access_token)=)([^&\s]+)"
)


def redact_secrets(text: str) -> str:
    """hide secret query values. the key name stays so the line still makes sense."""
    if not text:
        return text
    return _SECRET_QUERY.sub(r"\1***", text)


class RedactFilter(logging.Filter):
    """scrub secrets on the way into a handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        cleaned = redact_secrets(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return True


def daemon_log_path(data_dir: Path) -> Path:
    """where the daemon writes its rotating log."""
    return Path(data_dir) / "logs" / "daemon.log"


def setup_daemon_logging(data_dir: Path) -> Path:
    """
    log to the terminal and to data/logs/daemon.log.

    safe to call twice. the second call does not add another file handler.
    """
    path = daemon_log_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    formatter = logging.Formatter(_FORMAT)
    redact = RedactFilter()

    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in root.handlers):
        stream = logging.StreamHandler()
        stream.setLevel(logging.INFO)
        stream.setFormatter(formatter)
        stream.addFilter(redact)
        root.addHandler(stream)

    already = False
    for handler in root.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(getattr(handler, "baseFilename", "")) == path.resolve():
            already = True
            break
    if not already:
        file_handler = RotatingFileHandler(
            path,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redact)
        root.addHandler(file_handler)

    # uvicorn and httpx have their own loggers. make them use the same file.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "httpx", "httpcore"):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = True
    return path
