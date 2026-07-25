"""Ingest a match + its timeline into Postgres.

Maps the Match-V5 payload into the schema in migrations/001_init.sql. Field
names track the current API; if Riot shifts a field, fix it here (and lean on
the `raw`/`challenges` JSONB columns to avoid re-ingesting).

Idempotent: uses ON CONFLICT so re-ingesting a match is a no-op.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from psycopg import Connection

from ..db import pool
from .client import RiotClient


def _ts(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def upsert_player(conn: Connection, puuid: str, *, game_name: str | None = None,
                  tag_line: str | None = None, platform: str | None = None,
                  is_tracked: bool = False) -> None:
    conn.execute(
        """
        INSERT INTO players (puuid, game_name, tag_line, platform, is_tracked)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (puuid) DO UPDATE SET
            game_name = COALESCE(EXCLUDED.game_name, players.game_name),
            tag_line  = COALESCE(EXCLUDED.tag_line,  players.tag_line),
            platform  = COALESCE(EXCLUDED.platform,  players.platform),
            is_tracked = players.is_tracked OR EXCLUDED.is_tracked,
            updated_at = now()
        """,
        (puuid, game_name, tag_line, platform, is_tracked),
    )


def _insert_match(conn: Connection, info: dict, metadata: dict) -> None:
    conn.execute(
        """
        INSERT INTO matches (match_id, platform_id, queue_id, game_version,
                             game_creation, game_duration)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (match_id) DO NOTHING
        """,
        (
            metadata["matchId"],
            info["platformId"],
            info["queueId"],
            info["gameVersion"],
            _ts(info["gameCreation"]),
            info["gameDuration"],
        ),
    )


def _insert_participants(conn: Connection, match_id: str, info: dict) -> None:
    for p in info["participants"]:
        # Every participant is a player row; only the tracked one is flagged.
        upsert_player(conn, p["puuid"])
        conn.execute(
            """
            INSERT INTO participants (
                match_id, puuid, participant_id, team_id, team_position,
                champion_id, champion_name, win, kills, deaths, assists,
                total_cs, gold_earned, champ_level, vision_score,
                wards_placed, wards_killed, dmg_to_champs, challenges)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (match_id, participant_id) DO NOTHING
            """,
            (
                match_id, p["puuid"], p["participantId"], p["teamId"],
                p.get("teamPosition"), p["championId"], p["championName"],
                p["win"], p["kills"], p["deaths"], p["assists"],
                p["totalMinionsKilled"] + p.get("neutralMinionsKilled", 0),
                p["goldEarned"], p["champLevel"], p["visionScore"],
                p["wardsPlaced"], p["wardsKilled"],
                p["totalDamageDealtToChampions"],
                json.dumps(p.get("challenges", {})),
            ),
        )


def _insert_timeline(conn: Connection, match_id: str, timeline: dict) -> None:
    conn.execute(
        "DELETE FROM timeline_events WHERE match_id = %s",
        (match_id,),
    )
    conn.execute(
        "DELETE FROM participant_frames WHERE match_id = %s",
        (match_id,),
    )
    frames = timeline["info"]["frames"]
    for minute, frame in enumerate(frames):
        for pid_str, pf in frame["participantFrames"].items():
            pos = pf.get("position", {})
            conn.execute(
                """
                INSERT INTO participant_frames (
                    match_id, participant_id, minute, total_gold, xp, level,
                    minions_killed, jungle_cs, pos_x, pos_y)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (match_id, participant_id, minute) DO NOTHING
                """,
                (
                    match_id, int(pid_str), minute, pf["totalGold"],
                    pf["xp"], pf["level"], pf["minionsKilled"],
                    pf["jungleMinionsKilled"], pos.get("x"), pos.get("y"),
                ),
            )
        for ev in frame["events"]:
            pos = ev.get("position", {})
            participant_id = ev.get("participantId")
            if ev["type"] == "WARD_PLACED":
                participant_id = ev.get("creatorId")
            elif ev["type"] == "WARD_KILL":
                participant_id = ev.get("killerId")
            conn.execute(
                """
                INSERT INTO timeline_events (
                    match_id, ts_ms, minute, type, participant_id, killer_id,
                    victim_id, team_id, monster_type, building_type,
                    pos_x, pos_y, assist_ids, raw)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (match_id, ts_ms, type, participant_id, victim_id)
                    DO NOTHING
                """,
                (
                    match_id, ev["timestamp"], ev["timestamp"] // 60000,
                    ev["type"], participant_id, ev.get("killerId"),
                    ev.get("victimId"), ev.get("teamId"),
                    ev.get("monsterType"), ev.get("buildingType"),
                    pos.get("x"), pos.get("y"),
                    ev.get("assistingParticipantIds"), json.dumps(ev),
                ),
            )


def ingest_match(client: RiotClient, match_id: str) -> None:
    """Fetch a match + timeline and write everything in one transaction."""
    match = client.match(match_id)
    timeline = client.timeline(match_id)
    info, metadata = match["info"], match["metadata"]

    with pool().connection() as conn:
        with conn.transaction():
            _insert_match(conn, info, metadata)
            _insert_participants(conn, metadata["matchId"], info)
            _insert_timeline(conn, metadata["matchId"], timeline)


def ingest_player_history(client: RiotClient, game_name: str, tag_line: str,
                          *, count: int = 10, queue: int | None = 420) -> str:
    """Resolve a Riot ID, mark them tracked, and ingest their recent matches.

    Returns the resolved puuid. `queue=420` is ranked solo/duo.
    """
    account = client.account_by_riot_id(game_name, tag_line)
    puuid = account["puuid"]
    with pool().connection() as conn, conn.transaction():
        upsert_player(conn, puuid, game_name=account.get("gameName"),
                      tag_line=account.get("tagLine"), is_tracked=True)

    for match_id in client.match_ids(puuid, count=count, queue=queue):
        ingest_match(client, match_id)
    return puuid
