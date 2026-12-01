-- 2026-12-02 restructure (owner: "you have to work as my CEO and CFO").
-- Settings the CEO may change without a code change (budget lines between roles, practice cap,
-- research focus). A row overrides the config value of the same key.
CREATE TABLE IF NOT EXISTS company_settings (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL,
  at_ms INTEGER NOT NULL,
  by TEXT NOT NULL
);

-- Every decision of the CEO (the Claude session or the CEO agent) with its reason.
CREATE TABLE IF NOT EXISTS ceo_decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  at_ms INTEGER NOT NULL,
  by TEXT NOT NULL,
  decision TEXT NOT NULL,
  reason TEXT NOT NULL
);

-- What waits for the owner's yes (a download, a push, a limit). Closed when answered.
CREATE TABLE IF NOT EXISTS owner_asks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_ms INTEGER NOT NULL,
  by TEXT NOT NULL,
  text TEXT NOT NULL,
  closed_ms INTEGER
);
