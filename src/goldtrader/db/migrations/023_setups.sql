-- Tested setups (2026-12-01): a setup the Head trader describes exactly is run on the stored
-- 1-minute prices (brain/setups.py). Every test is kept, passed or not, so the count of setups
-- tried is known. Times are epoch milliseconds UTC.

CREATE TABLE IF NOT EXISTS setups (
    id          INTEGER PRIMARY KEY,
    created_ms  INTEGER NOT NULL,
    agent       TEXT NOT NULL,
    name        TEXT NOT NULL,
    spec_json   TEXT NOT NULL,
    spec_key    TEXT NOT NULL,                    -- the conditions without the name
    result_json TEXT NOT NULL,
    tested_ms   INTEGER NOT NULL,
    passes      INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'active'    -- active | retired | failed_live
);
CREATE UNIQUE INDEX IF NOT EXISTS setups_key ON setups(agent, spec_key);

-- One row for each order sent on a setup, to follow the setup's real results.
CREATE TABLE IF NOT EXISTS setup_entries (
    id        INTEGER PRIMARY KEY,
    setup_id  INTEGER NOT NULL,
    at_ms     INTEGER NOT NULL,
    side      TEXT NOT NULL
);
