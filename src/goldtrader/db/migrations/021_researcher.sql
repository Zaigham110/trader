-- The Researcher (step 2 of D-098): the Head trader asks a question in words, the Researcher
-- tests it on stored history in its own process, and a rule that holds becomes a tested skill.
-- Times are epoch milliseconds UTC.

CREATE TABLE IF NOT EXISTS research_requests (
    id           INTEGER PRIMARY KEY,
    created_ms   INTEGER NOT NULL,
    asked_by     TEXT NOT NULL,
    question     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'queued',   -- queued | running | done | failed
    started_ms   INTEGER,
    finished_ms  INTEGER,
    run_id       TEXT,
    answer       TEXT,
    results_json TEXT
);
CREATE INDEX IF NOT EXISTS research_requests_status ON research_requests(status, id);

CREATE TABLE IF NOT EXISTS skills (
    id            INTEGER PRIMARY KEY,
    created_ms    INTEGER NOT NULL,
    request_id    INTEGER,
    name          TEXT NOT NULL,
    text          TEXT NOT NULL,
    spec_json     TEXT NOT NULL,                   -- the rule (research/rules.py)
    evidence_json TEXT NOT NULL,                   -- {"discovery": {...}, "unseen": {...}}
    status        TEXT NOT NULL DEFAULT 'tested'   -- tested | retired
);

-- One row each time the unseen years (2021 to 2023) are used. Every use makes them a little
-- less unseen, so it is counted and shown.
CREATE TABLE IF NOT EXISTS unseen_uses (
    id          INTEGER PRIMARY KEY,
    at_ms       INTEGER NOT NULL,
    request_id  INTEGER,
    rule_key    TEXT NOT NULL,
    result_json TEXT
);
