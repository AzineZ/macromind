"""Call Gemini to turn a feature dict into structured coaching insights.

Uses Gemini structured output with the Pydantic models below so we get
validated, typed insights back rather than free text we'd have to parse.
"""
from __future__ import annotations

from typing import Any, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from ..config import Config
from .prompt import (
    SYSTEM_PROMPT,
    TREND_SYSTEM_PROMPT,
    build_match_user_prompt,
    build_trend_user_prompt,
)

CoachingCategory = Literal[
    "lane_and_resources",
    "survival_and_positioning",
    "fights",
    "objectives_and_vision",
    "consistency"
]


class Insight(BaseModel):
    category: CoachingCategory = Field(
        description="The coaching category this insight belongs to"
    )
    title: str = Field(
        description="Short label for the issue, e.g. 'Overextending after kills'")
    finding: str = Field(
        description="What the numbers show, citing the specific stat(s)")
    evidence: list[str] = Field(
        description="Two to four exact input-backed stats that support the finding"
    )
    interpretation: str = Field(
        description="The likely decision pattern: trigger -> choice -> consequence"
    )
    fix: str = Field(description="The concrete habit to change")
    drill: str = Field(
        description="One measurable habit to practice for the next 3 games")
    confidence: str = Field(description="one of: high, medium, low")
    severity: str = Field(description="one of: high, medium, low")


class Coaching(BaseModel):
    primary_category: CoachingCategory = Field(
        description="The single category the player should focus on first"
    )
    headline: str = Field(
        description="The single most important takeaway, one sentence")
    insights: list[Insight] = Field(
        min_length=1,
        max_length=2,
        description="One primary insight and at most one closely related insight"
    )


def _client(cfg: Config) -> genai.Client:
    if not cfg.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY not set — see .env.example")
    return genai.Client(api_key=cfg.gemini_api_key)


def _coach(system: str, user: str) -> Coaching:
    cfg = Config.load()
    with _client(cfg) as client:
        resp = client.models.generate_content(
            model=cfg.coach_model,
            contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system,
                max_output_tokens=4096,
                response_mime_type="application/json",
                response_schema=Coaching,
            ),
        )
    if isinstance(resp.parsed, Coaching):
        return resp.parsed
    if resp.parsed is not None:
        return Coaching.model_validate(resp.parsed)
    if resp.text:
        return Coaching.model_validate_json(resp.text)
    raise RuntimeError("model did not return structured coaching output")


def coach_match(features: dict[str, Any]) -> Coaching:
    return _coach(SYSTEM_PROMPT, build_match_user_prompt(features))


def coach_trend(features: dict[str, Any]) -> Coaching:
    return _coach(TREND_SYSTEM_PROMPT, build_trend_user_prompt(features))
