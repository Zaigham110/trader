-- 2026-12-02 (owner: "Do All"): three books. `proposals.book` says which book an entry of the
-- Head trader belongs to (proven: a tested setup; practice: an untested idea, real demo order;
-- paper: the free book, no order). Rows from before this have NULL.
ALTER TABLE proposals ADD COLUMN book TEXT;

CREATE TABLE IF NOT EXISTS paper_trades (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  agent TEXT NOT NULL,
  opened_ms INTEGER NOT NULL,
  side TEXT NOT NULL,
  entry REAL NOT NULL,
  stop REAL NOT NULL,
  target REAL NOT NULL,
  thesis TEXT NOT NULL,
  closed_ms INTEGER,
  exit_price REAL,
  r REAL,
  exit_reason TEXT
);
CREATE INDEX IF NOT EXISTS paper_trades_open ON paper_trades(agent, closed_ms);
