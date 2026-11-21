"""Production entry point: gunicorn wsgi:app

Run with ONE gunicorn worker process (threads are fine): the background retry/send
worker lives inside the process, and SQLite is a single file.
"""
import os
import sys

import hitl  # noqa: F401  (loads .env)

if not os.environ.get("HITL_PASSWORD") and os.environ.get("HITL_ALLOW_NO_AUTH") != "1":
    sys.exit("Refusing to start: set HITL_PASSWORD (or HITL_ALLOW_NO_AUTH=1 if it is "
             "behind your own login/VPN). Without it anyone with the URL can approve emails.")
if not os.environ.get("HITL_SECRET"):
    sys.exit("Refusing to start: set HITL_SECRET to a long random string.")

from hitl.app import create_app  # noqa: E402

app = create_app()
