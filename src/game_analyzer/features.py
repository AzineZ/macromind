"""Feature extraction — the heart of the project.

Turns raw timeline rows into a compact, meaningful feature dict (~20 signals),
which is what the LLM reasons over. We deliberately do NOT hand the model raw
timeline JSON: it's tens of thousands of tokens of mostly-noise, expensive, and
LLMs reason badly over raw event dumps. The interpretation is the model's job;
the *measurement* is SQL's job, and it lives here.

This is where weeks 3-5 of the project actually go — add features to
`extract_match_features` (and their trend equivalents) as you discover which
signals produce non-obvious coaching.
"""
from __future__ import annotations

from typing import Any

from .db import pool


def _me(conn, match_id: str, puuid: str) -> dict[str, Any] | None:
    """The tracked player's participant row for one match."""
    row = conn.execute(
        """
        SELECT participant_id, team_id, team_position, champion_name, win,
               kills, deaths, assists, total_cs, vision_score, wards_placed,
               dmg_to_champs, challenges
        FROM participants WHERE match_id = %s AND puuid = %s
        """,
        (match_id, puuid),
    ).fetchone()
    if row is None:
        return None
    cols = ["participant_id", "team_id", "team_position", "champion_name",
            "win", "kills", "deaths", "assists", "total_cs", "vision_score",
            "wards_placed", "dmg_to_champs", "challenges"]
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
    labels = {0: "0-10", 1: "10-15", 2: "15-20", 3: "20+"}
    out = {v: 0 for v in labels.values()}
    for bucket, n in rows:
        out[labels[bucket]] = n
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
            "gold_diff_vs_opponent_at_10": _gold_diff_vs_opponent_at(conn, match_id, me, 10),
            "gold_diff_vs_opponent_at_15": _gold_diff_vs_opponent_at(conn, match_id, me, 15),
            "cs_per_min": cs_per_min,
            "cs_per_min_benchmark": _benchmark(conn, role, "cs_per_min"),
            "vision_score": me["vision_score"],
            "vision_benchmark": _benchmark(conn, role, "vision_score"),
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
            SELECT p.match_id, p.participant_id, p.win
            FROM participants p JOIN matches m USING (match_id)
            WHERE p.puuid = %s
            ORDER BY m.game_creation DESC LIMIT %s
            """,
            (puuid, last_n),
        ).fetchall()
        if not recent:
            return {"matches_analyzed": 0}

        losses = [(mid, pid) for mid, pid, win in recent if not win]
        # In how many losses did the 10-15 window hold the most deaths?
        spike_losses = 0
        for mid, pid in losses:
            windows = _deaths_by_window(conn, mid, pid)
            if windows and max(windows, key=windows.get) == "10-15" \
                    and windows["10-15"] > 0:
                spike_losses += 1

        wins = sum(1 for _, _, win in recent if win)
        return {
            "matches_analyzed": len(recent),
            "win_rate": round(wins / len(recent), 2),
            "losses": len(losses),
            "losses_with_10_15_death_spike": spike_losses,
            # TODO: per-champion win rate, avg gold_diff@15, vision trend, etc.
        }
