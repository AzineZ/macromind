"""Feature extraction — the heart of the project.

Turns raw timeline rows into a compact, meaningful feature dict (~20 signals),
which is what the LLM reasons over. We deliberately do NOT hand the model raw
timeline JSON: it's tens of thousands of tokens of mostly-noise, expensive, and
LLMs reason badly over raw event dumps. The interpretation is the model's job;
the *measurement* is SQL's job, and it lives here.

"""
from __future__ import annotations

from typing import Any

from .db import pool


LANE_MINUTES = (5, 10, 14, 15, 20)
WINDOW_LABELS = {0: "0-10", 1: "10-15", 2: "15-20", 3: "20+"}


def _me(conn, match_id: str, puuid: str) -> dict[str, Any] | None:
    """The tracked player's participant row for one match."""
    row = conn.execute(
        """
        SELECT participant_id, team_id, team_position, champion_name, win,
               kills, deaths, assists, total_cs, vision_score, wards_placed, 
               wards_killed, dmg_to_champs, challenges
        FROM participants WHERE match_id = %s AND puuid = %s
        """,
        (match_id, puuid),
    ).fetchone()
    if row is None:
        return None
    cols = ["participant_id", "team_id", "team_position", "champion_name",
            "win", "kills", "deaths", "assists", "total_cs", "vision_score",
            "wards_placed", "wards_killed", "dmg_to_champs", "challenges"]
    return dict(zip(cols, row))


def _deaths_by_window(conn, match_id: str, pid: int) -> dict[str, int]:
    """Flagship feature: when do this player's deaths cluster?

    width_bucket over [10,15,20] -> 0:<10  1:10-15  2:15-20  3:20+
    """
    rows = conn.execute(
        """
        SELECT width_bucket(minute, ARRAY[10,15,20]) AS w, count(*)
        FROM timeline_events
        WHERE match_id = %s AND type = 'CHAMPION_KILL' AND victim_id = %s
        GROUP BY 1
        """,
        (match_id, pid),
    ).fetchall()
    out = {v: 0 for v in WINDOW_LABELS.values()}
    for bucket, n in rows:
        out[WINDOW_LABELS[bucket]] = n
    return out


def _deaths_after_own_kill(conn, match_id: str, pid: int,
                           within_s: int = 60) -> int:
    """Deaths within `within_s` of the player getting a kill — greedy over-chasing."""
    row = conn.execute(
        """
        WITH my_kills AS (
            SELECT ts_ms FROM timeline_events
            WHERE match_id = %(m)s AND type = 'CHAMPION_KILL' AND killer_id = %(p)s
        ),
        my_deaths AS (
            SELECT ts_ms FROM timeline_events
            WHERE match_id = %(m)s AND type = 'CHAMPION_KILL' AND victim_id = %(p)s
        )
        SELECT count(*)
        FROM my_deaths d
        WHERE EXISTS (
            SELECT 1 FROM my_kills k
            WHERE d.ts_ms > k.ts_ms AND d.ts_ms - k.ts_ms <= %(w)s * 1000
        )
        """,
        {"m": match_id, "p": pid, "w": within_s},
    ).fetchone()
    return int(row[0]) if row else 0


def _gold_diff_vs_opponent_at(conn, match_id: str, me: dict,
                              minute: int) -> int | None:
    """Gold lead/deficit vs the enemy in the same role, at a given minute."""
    row = conn.execute(
        """
        WITH opp AS (
            SELECT participant_id FROM participants
            WHERE match_id = %(m)s AND team_position = %(pos)s
              AND team_id <> %(team)s
            LIMIT 1
        )
        SELECT
            (SELECT total_gold FROM participant_frames
             WHERE match_id = %(m)s AND participant_id = %(me)s AND minute = %(min)s)
          - (SELECT total_gold FROM participant_frames
             WHERE match_id = %(m)s AND participant_id = (SELECT participant_id FROM opp)
               AND minute = %(min)s)
        """,
        {"m": match_id, "pos": me["team_position"], "team": me["team_id"],
         "me": me["participant_id"], "min": minute},
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _opponent_id(conn, match_id: str, me: dict) -> int | None:
    row = conn.execute(
        """
        SELECT participant_id FROM participants
        WHERE match_id = %s AND team_position = %s AND team_id <> %s
        LIMIT 1
        """,
        (match_id, me["team_position"], me["team_id"]),
    ).fetchone()
    return int(row[0]) if row else None


def _lane_diffs_by_minute(conn, match_id: str, me: dict) -> dict[str, dict[str, int]]:
    """Gold/xp/cs/level deltas vs lane opponent at key lane-state timestamps."""
    opp_id = _opponent_id(conn, match_id, me)
    if opp_id is None:
        return {}

    rows = conn.execute(
        """
        SELECT mine.minute,
               mine.total_gold - opp.total_gold AS gold,
               mine.xp - opp.xp AS xp,
               (mine.minions_killed + mine.jungle_cs)
                   - (opp.minions_killed + opp.jungle_cs) AS cs,
               mine.level - opp.level AS level
        FROM participant_frames mine
        JOIN participant_frames opp
          ON opp.match_id = mine.match_id
         AND opp.minute = mine.minute
         AND opp.participant_id = %(opp)s
        WHERE mine.match_id = %(m)s
          AND mine.participant_id = %(me)s
          AND mine.minute = ANY(%(mins)s)
        ORDER BY mine.minute
        """,
        {"m": match_id, "me": me["participant_id"], "opp": opp_id,
         "mins": list(LANE_MINUTES)},
    ).fetchall()
    return {
        str(minute): {"gold": int(gold), "xp": int(xp), "cs": int(cs),
                      "level": int(level)}
        for minute, gold, xp, cs, level in rows
    }


def _map_zone(x: int | None, y: int | None, team_id: int) -> str | None:
    """Coarse Summoner's Rift zone from timeline coordinates."""
    if x is None or y is None:
        return None
    if x < 3500 and y < 3500:
        return "blue_base"
    if x > 12500 and y > 12500:
        return "red_base"
    if abs(x - y) <= 1800 and 3000 <= x <= 13000 and 3000 <= y <= 13000:
        return "river_or_mid"
    if x < 5200 and y > 8000:
        return "top_lane"
    if x > 8000 and y < 5200:
        return "bot_lane"
    if team_id == 100:
        return "own_jungle" if x + y < 15000 else "enemy_jungle"
    return "own_jungle" if x + y > 17000 else "enemy_jungle"


def _frame_at_or_before(conn, match_id: str, pid: int, minute: int) -> dict[str, int] | None:
    row = conn.execute(
        """
        SELECT total_gold, xp, level, minions_killed + jungle_cs AS cs
        FROM participant_frames
        WHERE match_id = %s AND participant_id = %s AND minute <= %s
        ORDER BY minute DESC LIMIT 1
        """,
        (match_id, pid, minute),
    ).fetchone()
    if row is None:
        return None
    return {"gold": int(row[0]), "xp": int(row[1]), "level": int(row[2]),
            "cs": int(row[3])}


def _death_contexts(conn, match_id: str, me: dict) -> list[dict[str, Any]]:
    """Compact VOD-review rows for each death: timing, zone, lane state, objective risk."""
    pid = me["participant_id"]
    opp_id = _opponent_id(conn, match_id, me)
    rows = conn.execute(
        """
        SELECT ts_ms, minute, killer_id, pos_x, pos_y, assist_ids
        FROM timeline_events
        WHERE match_id = %s AND type = 'CHAMPION_KILL' AND victim_id = %s
        ORDER BY ts_ms
        """,
        (match_id, pid),
    ).fetchall()

    out: list[dict[str, Any]] = []
    for ts_ms, minute, killer_id, x, y, assist_ids in rows:
        own_kill = conn.execute(
            """
            SELECT count(*) FROM timeline_events
            WHERE match_id = %(m)s AND type = 'CHAMPION_KILL'
              AND killer_id = %(p)s
              AND ts_ms < %(ts)s AND %(ts)s - ts_ms <= 60000
            """,
            {"m": match_id, "p": pid, "ts": ts_ms},
        ).fetchone()[0]
        next_enemy_objective = conn.execute(
            """
            SELECT e.type, e.monster_type, e.building_type,
                   COALESCE(killer.team_id, (e.raw->>'killerTeamId')::int, e.team_id)
            FROM timeline_events e
            LEFT JOIN participants killer
              ON killer.match_id = e.match_id
             AND killer.participant_id = e.killer_id
            WHERE e.match_id = %(m)s
              AND e.type IN ('ELITE_MONSTER_KILL', 'BUILDING_KILL')
              AND e.ts_ms > %(ts)s AND e.ts_ms - %(ts)s <= 90000
            ORDER BY e.ts_ms LIMIT 1
            """,
            {"m": match_id, "ts": ts_ms},
        ).fetchone()
        my_frame = _frame_at_or_before(conn, match_id, pid, minute)
        opp_frame = (
            _frame_at_or_before(conn, match_id, opp_id, minute)
            if opp_id is not None else None
        )
        lane_state = None
        if my_frame and opp_frame:
            lane_state = {
                key: my_frame[key] - opp_frame[key]
                for key in ("gold", "xp", "cs", "level")
            }
        objective = None
        if next_enemy_objective:
            typ, monster, building, objective_team = next_enemy_objective
            objective = {
                "type": monster or building or typ,
                "enemy_team_took_it": objective_team is not None
                and int(objective_team) != me["team_id"],
            }

        out.append({
            "minute": int(minute),
            "zone": _map_zone(x, y, me["team_id"]),
            "killer_id": int(killer_id) if killer_id is not None else None,
            "assist_count": len(assist_ids or []),
            "after_own_kill_60s": bool(own_kill),
            "lane_state_at_death": lane_state,
            "objective_within_90s_after_death": objective,
        })
    return out


def _vision_by_window(conn, match_id: str, pid: int) -> dict[str, dict[str, int]]:
    rows = conn.execute(
        """
        SELECT width_bucket(minute, ARRAY[10,15,20]) AS w,
               count(*) FILTER (WHERE type = 'WARD_PLACED') AS placed,
               count(*) FILTER (WHERE type = 'WARD_KILL') AS killed
        FROM timeline_events
        WHERE match_id = %s
          AND participant_id = %s
          AND type IN ('WARD_PLACED', 'WARD_KILL')
        GROUP BY 1
        """,
        (match_id, pid),
    ).fetchall()
    out = {v: {"placed": 0, "killed": 0} for v in WINDOW_LABELS.values()}
    for bucket, placed, killed in rows:
        out[WINDOW_LABELS[bucket]] = {
            "placed": int(placed), "killed": int(killed)}
    return out


def _objective_conversion(conn, match_id: str, me: dict,
                          window_s: int = 90) -> dict[str, int | float]:
    """How often player takedowns are followed by team objectives."""
    row = conn.execute(
        """
        WITH my_takedowns AS (
            SELECT ts_ms
            FROM timeline_events
            WHERE match_id = %(m)s AND type = 'CHAMPION_KILL'
              AND (killer_id = %(p)s OR %(p)s = ANY(assist_ids))
        ),
        objectives AS (
            SELECT e.ts_ms,
                   COALESCE(killer.team_id, (e.raw->>'killerTeamId')::int, e.team_id)
                       AS team_id
            FROM timeline_events e
            LEFT JOIN participants killer
              ON killer.match_id = e.match_id
             AND killer.participant_id = e.killer_id
            WHERE e.match_id = %(m)s
              AND e.type IN ('ELITE_MONSTER_KILL', 'BUILDING_KILL')
        )
        SELECT
            count(*) AS takedowns,
            count(*) FILTER (
                WHERE EXISTS (
                    SELECT 1 FROM objectives o
                    WHERE o.team_id = %(team)s
                      AND o.ts_ms > t.ts_ms
                      AND o.ts_ms - t.ts_ms <= %(w)s * 1000
                )
            ) AS converted
        FROM my_takedowns t
        """,
        {"m": match_id, "p": me["participant_id"], "team": me["team_id"],
         "w": window_s},
    ).fetchone()
    takedowns = int(row[0]) if row else 0
    converted = int(row[1]) if row else 0
    return {
        "takedowns": takedowns,
        f"team_objectives_within_{window_s}s": converted,
        "conversion_rate": round(converted / takedowns, 2) if takedowns else 0.0,
    }


def _team_shares(conn, match_id: str, me: dict) -> dict[str, float]:
    row = conn.execute(
        """
        SELECT
            sum(kills + assists) AS team_takedowns,
            sum(deaths) AS team_deaths,
            sum(dmg_to_champs) AS team_damage,
            sum(vision_score) AS team_vision
        FROM participants
        WHERE match_id = %s AND team_id = %s
        """,
        (match_id, me["team_id"]),
    ).fetchone()
    team_takedowns, team_deaths, team_damage, team_vision = row
    my_takedowns = me["kills"] + me["assists"]
    return {
        "takedown_share": round(my_takedowns / team_takedowns, 2)
        if team_takedowns else 0.0,
        "death_share": round(me["deaths"] / team_deaths, 2)
        if team_deaths else 0.0,
        "damage_share": round(me["dmg_to_champs"] / team_damage, 2)
        if team_damage else 0.0,
        "vision_share": round(me["vision_score"] / team_vision, 2)
        if team_vision else 0.0,
    }


def _benchmark(conn, role: str, metric: str, rank: str = "GOLD") -> float | None:
    row = conn.execute(
        "SELECT value FROM benchmarks WHERE role=%s AND rank=%s AND metric=%s",
        (role, rank, metric),
    ).fetchone()
    return float(row[0]) if row else None


def extract_match_features(match_id: str, puuid: str) -> dict[str, Any] | None:
    """Per-match coach input: one compact feature dict from one match's timeline."""
    with pool().connection() as conn:
        me = _me(conn, match_id, puuid)
        if me is None:
            return None
        pid = me["participant_id"]
        dur = conn.execute(
            "SELECT game_duration FROM matches WHERE match_id=%s", (match_id,)
        ).fetchone()[0]
        minutes = max(dur / 60, 1)
        cs_per_min = round(me["total_cs"] / minutes, 1)
        role = me["team_position"]

        return {
            "match_id": match_id,
            "champion": me["champion_name"],
            "role": role,
            "result": "WIN" if me["win"] else "LOSS",
            "kda": f"{me['kills']}/{me['deaths']}/{me['assists']}",
            "deaths_by_window": _deaths_by_window(conn, match_id, pid),
            "deaths_after_own_kill_60s": _deaths_after_own_kill(conn, match_id, pid),
            "death_contexts": _death_contexts(conn, match_id, me),
            "gold_diff_vs_opponent_at_10": _gold_diff_vs_opponent_at(conn, match_id, me, 10),
            "gold_diff_vs_opponent_at_15": _gold_diff_vs_opponent_at(conn, match_id, me, 15),
            "lane_diffs_by_minute": _lane_diffs_by_minute(conn, match_id, me),
            "cs_per_min": cs_per_min,
            "cs_per_min_benchmark": _benchmark(conn, role, "cs_per_min"),
            "vision_score": me["vision_score"],
            "wards_placed": me["wards_placed"],
            "wards_killed": me["wards_killed"],
            "vision_benchmark": _benchmark(conn, role, "vision_score"),
            "vision_by_window": _vision_by_window(conn, match_id, pid),
            "objective_conversion_after_takedowns": _objective_conversion(conn, match_id, me),
            "team_shares": _team_shares(conn, match_id, me),
            # `challenges` already carries dozens of derived stats — surface a few.
            "kill_participation": (me["challenges"] or {}).get("killParticipation"),
            "damage_share": (me["challenges"] or {}).get("teamDamagePercentage"),
        }


def extract_trend_features(puuid: str, *, last_n: int = 10) -> dict[str, Any]:
    """Trend coach input: aggregates over the last N matches.

    This GROUP BY over timeline_events is the 'why Postgres' story — the query
    Firestore couldn't do. Extend it with per-champion / per-role breakdowns.
    """
    with pool().connection() as conn:
        recent = conn.execute(
            """
            SELECT p.match_id, p.participant_id, p.team_id, p.win,
                   p.team_position, p.champion_name, p.total_cs,
                   p.vision_score, p.kills, p.deaths, p.assists,
                   p.dmg_to_champs, m.game_duration
            FROM participants p JOIN matches m USING (match_id)
            WHERE p.puuid = %s
            ORDER BY m.game_creation DESC LIMIT %s
            """,
            (puuid, last_n),
        ).fetchall()
        if not recent:
            return {"matches_analyzed": 0}

        losses = [(row[0], row[1]) for row in recent if not row[3]]
        # In how many losses did the 10-15 window hold the most deaths?
        spike_losses = 0
        for mid, pid in losses:
            windows = _deaths_by_window(conn, mid, pid)
            if windows and max(windows, key=windows.get) == "10-15" \
                    and windows["10-15"] > 0:
                spike_losses += 1

        wins = sum(1 for row in recent if row[3])
        avg_cs = round(
            sum(row[6] / max(row[12] / 60, 1) for row in recent)
            / len(recent),
            1,
        )
        avg_vision = round(sum(row[7] for row in recent) / len(recent), 1)
        avg_deaths = round(sum(row[9] for row in recent) / len(recent), 1)
        avg_gold_diff_15_values = []
        champion_counts: dict[str, dict[str, int]] = {}
        role_counts: dict[str, dict[str, int]] = {}
        first_deaths = 0
        death_zones: dict[str, int] = {}
        for row in recent:
            mid, pid, team_id, win, role, champion, *_rest = row
            me = {"participant_id": pid, "team_position": role,
                  "team_id": team_id}
            gold_diff = _gold_diff_vs_opponent_at(conn, mid, me, 15)
            if gold_diff is not None:
                avg_gold_diff_15_values.append(gold_diff)

            for bucket, key in ((champion_counts, champion), (role_counts, role)):
                bucket.setdefault(key, {"matches": 0, "wins": 0})
                bucket[key]["matches"] += 1
                bucket[key]["wins"] += int(win)

            first_death = conn.execute(
                """
                SELECT victim_id FROM timeline_events
                WHERE match_id = %s AND type = 'CHAMPION_KILL'
                  AND victim_id IS NOT NULL
                ORDER BY ts_ms LIMIT 1
                """,
                (mid,),
            ).fetchone()
            if first_death and first_death[0] == pid:
                first_deaths += 1
            zone_rows = conn.execute(
                """
                SELECT pos_x, pos_y FROM timeline_events
                WHERE match_id = %s AND type = 'CHAMPION_KILL' AND victim_id = %s
                """,
                (mid, pid),
            ).fetchall()
            for x, y in zone_rows:
                zone = _map_zone(x, y, me["team_id"]) or "unknown"
                death_zones[zone] = death_zones.get(zone, 0) + 1

        return {
            "matches_analyzed": len(recent),
            "win_rate": round(wins / len(recent), 2),
            "losses": len(losses),
            "losses_with_10_15_death_spike": spike_losses,
            "avg_cs_per_min": avg_cs,
            "avg_vision_score": avg_vision,
            "avg_deaths": avg_deaths,
            "avg_gold_diff_vs_opponent_at_15": round(
                sum(avg_gold_diff_15_values) / len(avg_gold_diff_15_values), 1
            ) if avg_gold_diff_15_values else None,
            "first_death_rate": round(first_deaths / len(recent), 2),
            "death_zones": death_zones,
            "champion_summary": champion_counts,
            "role_summary": role_counts,
        }
