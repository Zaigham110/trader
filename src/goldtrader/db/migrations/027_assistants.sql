-- 2026-12-03: agents create their own assistants (step 4 of D-098, D-107). An assistant is a
-- name and a written brief; when its owner asks, one call on the cheap model answers from the
-- material the owner hands it. It has no tools and cannot reach an order.
CREATE TABLE IF NOT EXISTS assistants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  owner TEXT NOT NULL,
  name TEXT NOT NULL,
  brief TEXT NOT NULL,
  created_ms INTEGER NOT NULL,
  last_used_ms INTEGER,
  calls INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS assistants_owner ON assistants(owner, active);
