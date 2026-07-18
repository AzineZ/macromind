"""Apply SQL migrations in order. Run: python -m scripts.init_db"""
from __future__ import annotations

from pathlib import Path

from game_analyzer.db import pool

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"


def main() -> None:
    files = sorted(MIGRATIONS.glob("*.sql"))
    with pool().connection() as conn:
        for f in files:
            print(f"applying {f.name}")
            conn.execute(f.read_text())
        conn.commit()
    print(f"done — {len(files)} migration(s) applied")


if __name__ == "__main__":
    main()
