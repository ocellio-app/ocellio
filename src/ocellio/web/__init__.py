"""ocellio.web — human-facing server-rendered web shell (S4).

Intentionally import-light: this package __init__ imports nothing so that
``security`` / ``deps`` / ``graph_payload`` stay importable on their own
during the build and at runtime. The router aggregation + FastAPI wiring
live in ``ocellio.web.mount`` (``mount_web`` / ``web_router``); import them
from there directly (``from ocellio.web.mount import mount_web``).
"""
