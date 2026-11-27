-- D-100: the Trading floor page asks for one bot's newest proposal every second or two.
CREATE INDEX IF NOT EXISTS ix_proposals_bot_created ON proposals(bot, created_ms);
