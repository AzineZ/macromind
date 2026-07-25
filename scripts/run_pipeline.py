"""End-to-end demo: ingest a player's history, then coach their latest match.

    python -m scripts.run_pipeline "Faker" "KR1" --count 10

This is the screen-record-worthy path: a real match goes in, coaching comes out.
"""
from __future__ import annotations

import argparse

from game_analyzer.config import Config
from game_analyzer.db import pool
from game_analyzer.features import extract_match_features, extract_trend_features
from game_analyzer.llm.coach import coach_match, coach_trend
from game_analyzer.riot.client import RiotClient
from game_analyzer.riot.ingest import ingest_player_history


def _latest_match_id(puuid: str) -> str | None:
    with pool().connection() as conn:
        row = conn.execute(
            """
            SELECT p.match_id FROM participants p JOIN matches m USING (match_id)
            WHERE p.puuid = %s ORDER BY m.game_creation DESC LIMIT 1
            """,
            (puuid,),
        ).fetchone()
    return row[0] if row else None


def _print(coaching) -> None:
    category = coaching.primary_category.replace("_", " ").title()
    print(f"\n Focus: {category}")
    print(f"\n  ▸ {coaching.headline}\n")
    for i in coaching.insights:
        confidence = getattr(i, "confidence", "unknown").upper()
        print(f"  [{i.severity.upper()} / {confidence}] {i.title}")
        print(f"      finding: {i.finding}")
        if getattr(i, "evidence", None):
            print("      evidence:")
            for e in i.evidence:
                print(f"        - {e}")
        if getattr(i, "interpretation", None):
            print(f"      why:     {i.interpretation}")
        print(f"      fix:     {i.fix}")
        if getattr(i, "drill", None):
            print(f"      drill:   {i.drill}\n")
        else:
            print()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("game_name")
    ap.add_argument("tag_line")
    ap.add_argument("--count", type=int, default=10)
    ap.add_argument("--no-coach", action="store_true",
                    help="skip the LLM step; just ingest and print raw features "
                         "(no Anthropic key needed)")
    args = ap.parse_args()

    cfg = Config.load()
    if not cfg.riot_api_key:
        raise SystemExit("RIOT_API_KEY not set — see .env.example")

    print(f"ingesting last {args.count} matches for "
          f"{args.game_name}#{args.tag_line} ...")
    with RiotClient(cfg.riot_api_key, cfg.riot_region) as client:
        puuid = ingest_player_history(
            client, args.game_name, args.tag_line, count=args.count
        )

    match_id = _latest_match_id(puuid)
    if match_id is None:
        raise SystemExit(
            "no matches ingested (wrong queue filter, or none found)")

    features = extract_match_features(match_id, puuid)
    trend = extract_trend_features(puuid, last_n=args.count)

    if args.no_coach:
        import json
        print(f"\n=== Per-match features for {match_id} ===")
        print(json.dumps(features, indent=2))
        print("\n=== Trend features ===")
        print(json.dumps(trend, indent=2))
        return

    print(f"\n=== Per-match coaching for {match_id} ===")
    _print(coach_match(features))

    print("=== Trend coaching (recent form) ===")
    _print(coach_trend(trend))


if __name__ == "__main__":
    main()
