"""Durable chapter releases and per-user dismissals for the Discord inbox."""

from __future__ import annotations

from dataclasses import dataclass

from ..crawler.chapter import Chapter
from .pool import DbPool


@dataclass(frozen=True)
class InboxRelease:
    event_id: int
    website_key: str
    url_name: str
    series_title: str
    series_url: str
    chapter: Chapter
    premium_freed: bool
    cover_url: str | None
    is_nsfw: bool | None


@dataclass(frozen=True)
class InboxSeries:
    key: tuple[str, str]
    newest_event_id: int
    chapter_count: int


_PENDING = """
    FROM (
        SELECT website_key, url_name, MIN(julianday(subscribed_at)) AS subscribed_at
        FROM subscriptions
        WHERE user_id = ?1
        GROUP BY website_key, url_name
    ) AS subscription
    JOIN inbox_releases AS release
        ON release.website_key = subscription.website_key
        AND release.url_name = subscription.url_name
    LEFT JOIN bookmarks AS bookmark
        ON bookmark.user_id = ?1
        AND bookmark.website_key = release.website_key
        AND bookmark.url_name = release.url_name
    WHERE subscription.subscribed_at <= julianday(release.created_at)
    AND NOT EXISTS (
        SELECT 1 FROM inbox_dismissals AS dismissal
        WHERE dismissal.user_id = ?1 AND dismissal.event_id = release.event_id
    )
    AND (
        release.chapter_index IS NULL OR bookmark.last_read_index IS NULL
        OR release.chapter_index > bookmark.last_read_index
    )
    AND ((release.premium_freed = 1 AND ?2 = 1)
         OR (release.premium_freed = 0 AND (release.is_premium = 0 OR ?2 = 0)))
"""


class ReleaseInboxStore:
    def __init__(self, pool: DbPool) -> None:
        self._pool = pool

    async def record(
        self,
        *,
        event_id: int,
        created_at: str,
        website_key: str,
        url_name: str,
        series_title: str,
        series_url: str,
        chapter: Chapter,
        premium_freed: bool,
        cover_url: str | None = None,
        is_nsfw: bool | None = None,
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO inbox_releases (
                event_id, created_at, website_key, url_name, series_title, series_url,
                chapter_index, chapter_name, chapter_url, is_premium, premium_freed,
                cover_url, is_nsfw
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (event_id) DO UPDATE SET
                cover_url = COALESCE(excluded.cover_url, inbox_releases.cover_url),
                is_nsfw = COALESCE(excluded.is_nsfw, inbox_releases.is_nsfw)
            """,
            (
                event_id,
                created_at,
                website_key,
                url_name,
                series_title,
                series_url,
                chapter.index,
                chapter.name,
                chapter.url,
                int(chapter.is_premium),
                int(premium_freed),
                cover_url,
                None if is_nsfw is None else int(is_nsfw),
            ),
        )

    async def list_pending_series(self, user_id: int, *, opted_out: bool) -> list[InboxSeries]:
        rows = await self._pool.fetchall(
            f"""
            SELECT release.website_key, release.url_name,
                MAX(release.event_id) AS newest_event_id, COUNT(*) AS chapter_count
            {_PENDING}
            GROUP BY release.website_key, release.url_name
            ORDER BY newest_event_id DESC
            """,
            (user_id, opted_out),
        )
        return [
            InboxSeries(
                (row["website_key"], row["url_name"]), row["newest_event_id"], row["chapter_count"]
            )
            for row in rows
        ]

    async def list_pending(
        self,
        user_id: int,
        *,
        opted_out: bool,
        limit: int,
        before_id: int | None = None,
        series: tuple[str, str] | None = None,
        offset: int = 0,
        chapter_index: int | None = None,
    ) -> list[InboxRelease]:
        website_key, url_name = series if series is not None else (None, None)
        rows = await self._pool.fetchall(
            f"""
            SELECT pending.*,
                COALESCE(NULLIF(pending.cover_url, ''), tracked.cover_url) AS display_cover,
                COALESCE(pending.is_nsfw, tracked.is_nsfw) AS cover_is_nsfw
            FROM (
                SELECT release.* {_PENDING}
                AND (?3 IS NULL OR release.event_id < ?3)
                AND (?4 IS NULL OR (release.website_key = ?4 AND release.url_name = ?5))
                AND (?8 IS NULL OR release.chapter_index = ?8)
                ORDER BY release.event_id DESC LIMIT ?6 OFFSET ?7
            ) AS pending
            LEFT JOIN tracked_series AS tracked
                ON tracked.website_key = pending.website_key AND tracked.url_name = pending.url_name
            ORDER BY pending.event_id DESC
            """,
            (user_id, opted_out, before_id, website_key, url_name, limit, offset, chapter_index),
        )
        return [
            InboxRelease(
                event_id=row["event_id"],
                website_key=row["website_key"],
                url_name=row["url_name"],
                series_title=row["series_title"],
                series_url=row["series_url"],
                chapter=Chapter(
                    name=row["chapter_name"],
                    url=row["chapter_url"],
                    index=row["chapter_index"],
                    is_premium=bool(row["is_premium"]),
                ),
                premium_freed=bool(row["premium_freed"]),
                cover_url=row["display_cover"],
                is_nsfw=None if row["cover_is_nsfw"] is None else bool(row["cover_is_nsfw"]),
            )
            for row in rows
        ]

    async def is_pending(self, user_id: int, event_id: int, *, opted_out: bool) -> bool:
        row = await self._pool.fetchone(
            f"SELECT 1 {_PENDING} AND release.event_id = ?3",
            (user_id, opted_out, event_id),
        )
        return row is not None

    async def dismiss(self, user_id: int, event_id: int, *, opted_out: bool) -> None:
        await self._pool.execute(
            f"""
            INSERT OR IGNORE INTO inbox_dismissals (user_id, event_id)
            SELECT ?1, release.event_id {_PENDING} AND release.event_id = ?3
            """,
            (user_id, opted_out, event_id),
        )
