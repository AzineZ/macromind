"""Postgres connection pool (psycopg 3)."""
from __future__ import annotations

from functools import lru_cache

from psycopg_pool import ConnectionPool

from .config import Config


@lru_cache(maxsize=1)
def pool() -> ConnectionPool:
    """Process-wide connection pool, opened lazily on first use."""
    cfg = Config.load()
    return ConnectionPool(cfg.database_url, min_size=1, max_size=8, open=True)
