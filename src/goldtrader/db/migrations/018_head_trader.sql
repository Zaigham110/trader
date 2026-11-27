-- D-098: the Head trader agent keeps its own alarms (when to be woken) and its own notes
-- (plans, lessons and skills it writes for itself).
CREATE TABLE IF NOT EXISTS agent_alarms (
    id          INTEGER PRIMARY KEY,
    agent       TEXT NOT NULL,
    created_ms  INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- price_above | price_below | time
    value       REAL NOT NULL,          -- a price, or for `time` the moment in ms
    reason      TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active',  -- active | fired | cancelled
    fired_ms    INTEGER
);
CREATE INDEX IF NOT EXISTS agent_alarms_active ON agent_alarms(agent, status);

CREATE TABLE IF NOT EXISTS agent_notes (
    id          INTEGER PRIMARY KEY,
    agent       TEXT NOT NULL,
    created_ms  INTEGER NOT NULL,
    kind        TEXT NOT NULL,          -- plan | lesson | skill
    text        TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS agent_notes_active ON agent_notes(agent, active);
