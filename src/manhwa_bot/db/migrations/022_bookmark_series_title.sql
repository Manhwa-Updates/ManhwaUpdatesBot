ALTER TABLE bookmarks ADD COLUMN series_title TEXT;

UPDATE bookmarks AS b SET series_title = (
    SELECT NULLIF(NULLIF(TRIM(t.title), ''), b.url_name)
    FROM tracked_series AS t
    WHERE t.website_key = b.website_key AND t.url_name = b.url_name
);

CREATE INDEX idx_bookmarks_missing_title ON bookmarks (website_key, url_name)
WHERE series_title IS NULL;
