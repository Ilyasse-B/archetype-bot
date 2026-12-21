"""
move old live run data into data/archive/<date>-old-runs.

kol wallet files stay put. the daemon has to be stopped first.
"""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

from archetype.config import REPO_ROOT
from archetype.process import already_running, pidfile_path

# live files that belong to a run, not to the wallets tool
_DATA_NAMES = (
    "trading_ledger.db",
    "trading_ledger.db-wal",
    "trading_ledger.db-shm",
    "trading_ledger.db-journal",
    "active_context.db",
    "active_context.db-wal",
    "active_context.db-shm",
    "active_context.db-journal",
    "cloud_quota.json",
    "daemon.log",
    "demo_daemon.log",
    "ai_tool_calls.jsonl",
)


def archive_old_runs(
    *,
    data_dir: Path | None = None,
    transcripts_dir: Path | None = None,
    stamp: str | None = None,
) -> Path:
    """
    move the current live run files into a dated archive folder.

    returns the archive folder. raises if the daemon is still running.
    """
    data = Path(data_dir) if data_dir is not None else REPO_ROOT / "data"
    transcripts = (
        Path(transcripts_dir) if transcripts_dir is not None else REPO_ROOT / "transcripts"
    )
    pid = already_running(pidfile_path(data))
    if pid is not None:
        raise RuntimeError(f"daemon is still running (pid {pid}). stop it first.")

    day = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    dest = data / "archive" / f"{day}-old-runs"
    # dont clobber an archive from earlier the same day
    if dest.exists():
        n = 2
        while (data / "archive" / f"{day}-old-runs-{n}").exists():
            n += 1
        dest = data / "archive" / f"{day}-old-runs-{n}"

    data_dest = dest / "data"
    tx_dest = dest / "transcripts"
    data_dest.mkdir(parents=True, exist_ok=True)
    tx_dest.mkdir(parents=True, exist_ok=True)

    for name in _DATA_NAMES:
        src = data / name
        if src.exists():
            shutil.move(str(src), str(data_dest / name))

    calls = data / "llm_calls"
    if calls.exists():
        shutil.move(str(calls), str(data_dest / "llm_calls"))

    training = data / "training"
    if training.exists():
        shutil.move(str(training), str(data_dest / "training"))

    if transcripts.is_dir():
        for path in transcripts.iterdir():
            if path.is_file():
                shutil.move(str(path), str(tx_dest / path.name))

    data.mkdir(parents=True, exist_ok=True)
    transcripts.mkdir(parents=True, exist_ok=True)
    (data / "llm_calls").mkdir(parents=True, exist_ok=True)
    return dest
