"""
hold migration lines while migrations --follow is watching a coin.

agent lines still print live. migration lines wait until the thesis,
then dump in the order they arrived.
"""

from __future__ import annotations

from typing import Any


class FollowHold:
    """one follow session. holding starts on focus and ends on thesis."""

    def __init__(self) -> None:
        self.holding = False
        self.held: list[dict[str, Any]] = []

    def on_agent(self, kind: str) -> list[dict[str, Any]]:
        """
        agent event. returns migration rows that should print before this event.

        a new focus dumps anything left from the last coin. thesis ends the hold.
        """
        kind = (kind or "").strip()
        dumped: list[dict[str, Any]] = []
        if kind == "focus":
            dumped = self.dump()
            self.holding = True
            return dumped
        if kind == "thesis":
            self.holding = False
            return []
        return dumped

    def after_agent(self, kind: str) -> list[dict[str, Any]]:
        """migration rows to print after this agent event. thesis dumps here."""
        if (kind or "").strip() == "thesis":
            return self.dump()
        return []

    def on_migration(self, migration: dict[str, Any]) -> dict[str, Any] | None:
        """none means hold this row. otherwise print it now."""
        if self.holding:
            self.held.append(migration)
            return None
        return migration

    def dump(self) -> list[dict[str, Any]]:
        """give back held rows in arrival order and clear the hold list."""
        rows = list(self.held)
        self.held.clear()
        return rows
