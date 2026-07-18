"""Call Claude to turn a feature dict into structured coaching insights.

Uses the Anthropic SDK's structured-output path (`messages.parse` +
`output_config.format`) so we get validated, typed insights back rather than
free text we'd have to parse. Adaptive thinking is on — the model decides how
much to reason about each game.
"""
from __future__ import annotations

from typing import Any

import anthropic
from pydantic import BaseModel, Field

from ..config import Config
from .prompt import (
    SYSTEM_PROMPT,
    TREND_SYSTEM_PROMPT,
    build_match_user_prompt,
    build_trend_user_prompt,
)


class Insight(BaseModel):
    title: str = Field(description="Short label for the issue, e.g. 'Overextending after kills'")
    finding: str = Field(description="What the numbers show, citing the specific stat(s)")
    fix: str = Field(description="The concrete habit to change")
    severity: str = Field(description="one of: high, medium, low")


class Coaching(BaseModel):
    headline: str = Field(description="The single most important takeaway, one sentence")
    insights: list[Insight]


def _client() -> anthropic.Anthropic:
    # Resolves ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN, or an `ant auth login`
    # profile from the environment — no key hardcoded.
    return anthropic.Anthropic()


def _coach(system: str, user: str) -> Coaching:
    cfg = Config.load()
    resp = _client().messages.parse(
        model=cfg.coach_model,
        max_tokens=4096,
        thinking={"type": "adaptive"},
        system=[{"type": "text", "text": system,
                 "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user}],
        output_format=Coaching,
    )
    if resp.parsed_output is None:
        raise RuntimeError(f"model did not return structured output "
                           f"(stop_reason={resp.stop_reason})")
    return resp.parsed_output


def coach_match(features: dict[str, Any]) -> Coaching:
    return _coach(SYSTEM_PROMPT, build_match_user_prompt(features))


def coach_trend(features: dict[str, Any]) -> Coaching:
    return _coach(TREND_SYSTEM_PROMPT, build_trend_user_prompt(features))
