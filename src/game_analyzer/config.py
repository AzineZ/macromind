"""Environment-driven configuration."""
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Config:
    riot_api_key: str
    riot_platform: str      # na1, euw1, kr, ...
    riot_region: str        # americas / europe / asia
    gemini_api_key: str
    database_url: str
    coach_model: str

    @classmethod
    def load(cls) -> "Config":
        return cls(
            riot_api_key=os.environ.get("RIOT_API_KEY", ""),
            riot_platform=os.environ.get("RIOT_PLATFORM", "na1"),
            riot_region=os.environ.get("RIOT_REGION", "americas"),
            gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            database_url=os.environ.get(
                "DATABASE_URL",
                "postgresql://coach:coach@localhost:5432/game_analyzer",
            ),
            # Flash is cheap/free-tier friendly and supports structured output.
            coach_model=os.environ.get("COACH_MODEL", "gemini-2.5-flash"),
        )
