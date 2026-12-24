"""
daemon file logging.

stdout stays on. a size-capped file under data/logs keeps the same lines,
with api keys stripped out of urls. finished files are kept.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

# 5 mb, then start a new file. old files stay.
LOG_MAX_BYTES = 5 * 1024 * 1024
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


class KeepSizeFileHandler(logging.FileHandler):
    """
    append to one log until the next line would pass max_bytes.

    then rename that file with a utc stamp and open a fresh daemon.log.
    nothing in the folder is deleted.
    """

    def __init__(self, filename: str | Path, max_bytes: int = LOG_MAX_BYTES) -> None:
        """open the live log in append mode. max_bytes is the roll size."""
        super().__init__(filename, mode="a", encoding="utf-8", delay=False)
        self.max_bytes = max_bytes

    def should_roll(self, record: logging.LogRecord) -> bool:
        """true when this record would push the live file past the size cap."""
        if self.max_bytes <= 0:
            return False
        # skip weird paths, same idea as the stdlib rotator
        if os.path.exists(self.baseFilename) and not os.path.isfile(self.baseFilename):
            return False
        if self.stream is None:
            self.stream = self._open()
        msg = "%s\n" % self.format(record)
        self.stream.seek(0, 2)
        # empty file still takes the line, even if that one line is huge
        if self.stream.tell() == 0:
            return False
        return self.stream.tell() + len(msg) >= self.max_bytes

    def do_roll(self) -> None:
        """park the full file under a stamped name, then start daemon.log again."""
        if self.stream:
            self.stream.close()
            self.stream = None
        src = Path(self.baseFilename)
        if src.is_file() and src.stat().st_size > 0:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            dest = src.with_name(f"daemon-{stamp}.log")
            n = 2
            # same second twice is rare, but dont clobber a file we already kept
            while dest.exists():
                dest = src.with_name(f"daemon-{stamp}-{n}.log")
                n += 1
            src.rename(dest)
        if not self.delay:
            self.stream = self._open()

    def emit(self, record: logging.LogRecord) -> None:
        """write one line, rolling first if the live file is already full."""
        try:
            if self.should_roll(record):
                self.do_roll()
            logging.FileHandler.emit(self, record)
        except Exception:  # noqa: BLE001
            self.handleError(record)


def daemon_log_path(data_dir: Path) -> Path:
    """where the daemon writes the live log."""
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

    # file handlers are stream handlers too, so skip those when looking for stdout
    if not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in root.handlers
    ):
        stream = logging.StreamHandler()
        stream.setLevel(logging.INFO)
        stream.setFormatter(formatter)
        stream.addFilter(redact)
        root.addHandler(stream)

    already = False
    for handler in root.handlers:
        if isinstance(handler, KeepSizeFileHandler) and Path(getattr(handler, "baseFilename", "")) == path.resolve():
            already = True
            break
        # old rotator from a previous process start in the same interpreter
        if isinstance(handler, logging.FileHandler) and Path(getattr(handler, "baseFilename", "")) == path.resolve():
            already = True
            break
    if not already:
        file_handler = KeepSizeFileHandler(path, max_bytes=LOG_MAX_BYTES)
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
