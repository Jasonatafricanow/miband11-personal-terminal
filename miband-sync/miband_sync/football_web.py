"""Backwards-compatible facade for the unified NAS Web Console (`web_console.py`).

Historically the `:8788` HTTP server started as the Football Readiness LAN console and
grew to host all Mobile SPPv2 Bridge, Health Connect v2, 7-source timeline, DeskCoach,
and AI Health Agent APIs. The canonical implementation now lives in `web_console.py`
with the HTML template externalized under `web_assets/readiness_console.html`.
"""

from __future__ import annotations

from .web_console import (
    load_console_html,
)
from .web_console import (
    make_console_handler as make_football_handler,
)
from .web_console import (
    run_web_console as run_football_web,
)

HTML_PAGE: str = load_console_html()

__all__ = [
    "HTML_PAGE",
    "load_console_html",
    "make_football_handler",
    "run_football_web",
]
