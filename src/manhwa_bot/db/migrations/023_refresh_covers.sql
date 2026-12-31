-- Saved cover links were never refreshed. Take the link from each series' newest release,
-- with the same rating rules as TrackedStore.update_cover.
UPDATE tracked_series AS t
SET cover_url = r.cover_url,
    is_nsfw   = CASE WHEN t.is_nsfw IS NULL THEN NULL
                     ELSE COALESCE(r.is_nsfw, NULLIF(t.is_nsfw, 0)) END
FROM (
    SELECT website_key, url_name, cover_url, is_nsfw, MAX(event_id)
    FROM inbox_releases
    WHERE cover_url <> ''
    GROUP BY website_key, url_name
) AS r
WHERE r.website_key = t.website_key AND r.url_name = t.url_name
  AND t.cover_url IS NOT r.cover_url;
