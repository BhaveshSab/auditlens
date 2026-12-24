"""Vercel Functions entrypoint for AuditLens.

Vercel detects the top-level FastAPI ``app`` object and serves the whole
service, including the built review UI in ``ui/dist``, as one Python function.
"""

import os

# Vercel's project filesystem is read-only. The SQLite proposal store needs a
# writable path, and /tmp is the only writable location on a function instance
# (its contents are ephemeral per instance; use live mode + Postgres/Redis for
# durable, multi-instance state).
if os.environ.get("VERCEL") and not os.environ.get("COPILOT_STATE_PATH"):
    os.environ["COPILOT_STATE_PATH"] = "/tmp/auditlens/copilot.db"

from auditlens.app import create_app  # noqa: E402

app = create_app()
