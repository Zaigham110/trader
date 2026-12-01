-- 2026-12-02: every setup the factory has tried, so no setup is tried twice and the number of
-- tries (which sets how much luck a pass could be) is always known.
CREATE TABLE IF NOT EXISTS factory_tried (
  spec_key TEXT PRIMARY KEY,
  tested_ms INTEGER NOT NULL,
  trades INTEGER NOT NULL,
  mean_r REAL NOT NULL,
  t REAL NOT NULL
);
