-- The floor meeting and the Coach (step 3 of D-098): the Head trader holds a meeting with the
-- agents, the Coach scores each on measured facts, and what the Head trader decides reaches the
-- agents as guidance. Times are epoch milliseconds UTC.

CREATE TABLE IF NOT EXISTS meetings (
    id           INTEGER PRIMARY KEY,
    started_ms   INTEGER NOT NULL,
    finished_ms  INTEGER,
    kind         TEXT NOT NULL,                    -- daily | weekly | called
    reason       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'running',  -- running | done | failed
    summary      TEXT,
    minutes_json TEXT,
    cost_usd     REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS meetings_status ON meetings(status, started_ms);

-- What the Head trader, after hearing the Coach, tells an agent to do differently.
-- At most one active row per agent: a new one deactivates the old.
CREATE TABLE IF NOT EXISTS agent_guidance (
    id         INTEGER PRIMARY KEY,
    created_ms INTEGER NOT NULL,
    meeting_id INTEGER,
    agent      TEXT NOT NULL,
    text       TEXT NOT NULL,
    active     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS agent_guidance_active ON agent_guidance(agent, active);
CREATE UNIQUE INDEX IF NOT EXISTS agent_guidance_one_active ON agent_guidance(agent)
    WHERE active = 1;

CREATE TABLE IF NOT EXISTS agent_scores (
    id         INTEGER PRIMARY KEY,
    meeting_id INTEGER,
    at_ms      INTEGER NOT NULL,
    agent      TEXT NOT NULL,
    score      INTEGER NOT NULL,                   -- 1 (poor) .. 5 (very good)
    why        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_scores_agent ON agent_scores(agent, id);

CREATE TABLE IF NOT EXISTS meeting_requests (
    id         INTEGER PRIMARY KEY,
    created_ms INTEGER NOT NULL,
    asked_by   TEXT NOT NULL,
    reason     TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'queued'      -- queued | taken
);
