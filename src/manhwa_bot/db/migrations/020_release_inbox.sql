CREATE TABLE inbox_releases (
  event_id       INTEGER PRIMARY KEY,
  created_at     TEXT NOT NULL,
  website_key    TEXT NOT NULL,
  url_name       TEXT NOT NULL,
  series_title   TEXT NOT NULL,
  series_url     TEXT NOT NULL,
  chapter_index  INTEGER,
  chapter_name   TEXT NOT NULL,
  chapter_url    TEXT NOT NULL,
  is_premium     INTEGER NOT NULL,
  premium_freed  INTEGER NOT NULL
);

CREATE INDEX idx_inbox_releases_series ON inbox_releases(website_key, url_name, event_id);

CREATE TABLE inbox_dismissals (
  user_id  INTEGER NOT NULL,
  event_id INTEGER NOT NULL REFERENCES inbox_releases(event_id) ON DELETE CASCADE,
  PRIMARY KEY (user_id, event_id)
);
