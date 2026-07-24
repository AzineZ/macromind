-- game_analyzer schema. Close to Riot's Match-V5 payload so ingest maps 1:1.
--
-- Split that matters:
--   participants        = end-game summary (one row per player per match)
--   participant_frames  = per-minute state   } the timeline endpoint — the reason
--   timeline_events     = discrete play-by-play } this is a coach, not a dashboard.

CREATE TABLE IF NOT EXISTS players (
    puuid        TEXT PRIMARY KEY,          -- Riot's stable cross-region id
    game_name    TEXT,
    tag_line     TEXT,
    platform     TEXT,                      -- na1, euw1, ...
    is_tracked   BOOLEAN NOT NULL DEFAULT FALSE,  -- true = a user we ingest history for
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS matches (
    match_id      TEXT PRIMARY KEY,         -- "NA1_1234567890"
    platform_id   TEXT NOT NULL,
    queue_id      INT  NOT NULL,            -- 420 = ranked solo, etc.
    game_version  TEXT NOT NULL,            -- patch, e.g. "15.14.1"
    game_creation TIMESTAMPTZ NOT NULL,     -- primary time-series axis
    game_duration INT  NOT NULL,            -- seconds
    ingested_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_matches_creation ON matches (game_creation DESC);

-- End-game summary: 10 rows per match.
CREATE TABLE IF NOT EXISTS participants (
    id              BIGSERIAL PRIMARY KEY,
    match_id        TEXT NOT NULL REFERENCES matches(match_id) ON DELETE CASCADE,
    puuid           TEXT NOT NULL REFERENCES players(puuid),
    participant_id  SMALLINT NOT NULL,      -- 1..10, in-match slot (joins to timeline)
    team_id         SMALLINT NOT NULL,      -- 100 / 200
    team_position   TEXT,                   -- TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY
    champion_id     INT NOT NULL,
    champion_name   TEXT NOT NULL,
    win             BOOLEAN NOT NULL,
    kills           SMALLINT NOT NULL,
    deaths          SMALLINT NOT NULL,
    assists         SMALLINT NOT NULL,
    total_cs        INT NOT NULL,           -- minions + neutral
    gold_earned     INT NOT NULL,
    champ_level     SMALLINT NOT NULL,
    vision_score    INT NOT NULL,
    wards_placed    INT NOT NULL,
    wards_killed    INT NOT NULL,
    dmg_to_champs   INT NOT NULL,
    challenges      JSONB,                  -- Riot's derived-stats blob — keep it
    UNIQUE (match_id, participant_id)
);
CREATE INDEX IF NOT EXISTS idx_participants_puuid ON participants (puuid);

-- Per-minute state: ~10 participants x ~30 min ~= 300 rows per match.
CREATE TABLE IF NOT EXISTS participant_frames (
    match_id       TEXT NOT NULL REFERENCES matches(match_id) ON DELETE CASCADE,
    participant_id SMALLINT NOT NULL,
    minute         SMALLINT NOT NULL,       -- frame index (0,1,2,...)
    total_gold     INT NOT NULL,
    xp             INT NOT NULL,
    level          SMALLINT NOT NULL,
    minions_killed INT NOT NULL,
    jungle_cs      INT NOT NULL,
    pos_x          INT,                     -- map is ~0..16000 on both axes
    pos_y          INT,
    PRIMARY KEY (match_id, participant_id, minute)
);

-- Discrete events: the actual play-by-play.
CREATE TABLE IF NOT EXISTS timeline_events (
    id             BIGSERIAL PRIMARY KEY,
    match_id       TEXT NOT NULL REFERENCES matches(match_id) ON DELETE CASCADE,
    ts_ms          INT NOT NULL,            -- ms into the game
    minute         SMALLINT NOT NULL,       -- floor(ts_ms/60000), for windowing
    type           TEXT NOT NULL,           -- CHAMPION_KILL, WARD_PLACED, ELITE_MONSTER_KILL...
    participant_id SMALLINT,                -- generic actor
    killer_id      SMALLINT,
    victim_id      SMALLINT,
    team_id        SMALLINT,
    monster_type   TEXT,                    -- DRAGON / RIFTHERALD / BARON_NASHOR
    building_type  TEXT,
    pos_x          INT,
    pos_y          INT,
    assist_ids     SMALLINT[],
    raw            JSONB,                   -- original event, for anything not columnized
    UNIQUE (match_id, ts_ms, type, participant_id, victim_id)
);
CREATE INDEX IF NOT EXISTS idx_events_kill ON timeline_events (match_id, victim_id)
    WHERE type = 'CHAMPION_KILL';
CREATE INDEX IF NOT EXISTS idx_events_type ON timeline_events (match_id, type);

-- v1 benchmarks: a tiny reference table so "vs role average" has a source before
-- there is enough data volume to compute real baselines. Seed with rough values;
-- swap to computed baselines later. See features.py.
CREATE TABLE IF NOT EXISTS benchmarks (
    role    TEXT NOT NULL,    -- TOP/JUNGLE/MIDDLE/BOTTOM/UTILITY
    rank    TEXT NOT NULL,    -- e.g. 'GOLD'
    metric  TEXT NOT NULL,    -- 'cs_per_min', 'vision_score', ...
    value   NUMERIC NOT NULL,
    PRIMARY KEY (role, rank, metric)
);
