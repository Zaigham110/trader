-- D-099: what an agent is doing, as it does it, for the live Trading floor page.
CREATE TABLE IF NOT EXISTS agent_activity (
    id      INTEGER PRIMARY KEY,
    at_ms   INTEGER NOT NULL,
    agent   TEXT NOT NULL,
    run_id  TEXT,
    kind    TEXT NOT NULL,   -- wake | look | alarm | note | decision | order | sleep
    text    TEXT NOT NULL,
    value   REAL             -- for `sleep`: the moment (ms) it asked to be woken
);
CREATE INDEX IF NOT EXISTS agent_activity_at ON agent_activity(at_ms);
