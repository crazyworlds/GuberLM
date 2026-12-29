"""Bootstrap configuration from environment only.

Operational settings and their defaults live in SQLite (seeded by the initial
schema) and can be overridden via environment variables. Nothing here defines
an operational default.
"""

import os


def _int_env(name, default):
    v = os.environ.get(name)
    try:
        return int(v) if v is not None and str(v).strip() != "" else default
    except Exception:
        return default


# Inside Docker the project root is /app -> /app/data; outside Docker use
# <project>/data by default so no absolute host path is required.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(_PROJECT_ROOT, "data"))
DB_PATH = (os.environ.get("DB_PATH", "").strip()
           or os.path.join(DATA_DIR, "ollabrain.db"))
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _int_env("PORT", 8000)

# Bootstrap/emergency inbound API key (env-only source accepted alongside the
# DB-managed setting OLLABRAIN_API_KEY).
OLLABRAIN_API_KEY = os.environ.get("OLLABRAIN_API_KEY", "").strip()
