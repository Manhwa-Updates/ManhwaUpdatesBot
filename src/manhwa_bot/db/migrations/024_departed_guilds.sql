-- Servers the bot has left, and when that was noticed. Their data is kept until it expires.
CREATE TABLE departed_guilds (
  guild_id INTEGER PRIMARY KEY CHECK (guild_id > 0),
  left_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
