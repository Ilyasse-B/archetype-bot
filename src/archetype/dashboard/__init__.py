"""
local dashboard. separate from the trading daemon.

reads this machine's data and, when the daemon is up, its live feed.
"""

from __future__ import annotations

DASHBOARD_HOST = "127.0.0.1"
DASHBOARD_PORT = 8787
