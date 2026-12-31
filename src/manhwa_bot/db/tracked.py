"""Store for tracked_series and tracked_in_guild tables."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .pool import DbPool


@dataclass(frozen=True)
class TrackedSeries:
    website_key: str
    url_name: str
    series_url: str
    title: str
    cover_url: str | None
    status: str | None
    added_at: str
    last_chapter_text: str | None = None
    last_chapter_url: str | None = None
    last_chapter_at: str | None = None
    is_nsfw: bool | None = None


@dataclass(frozen=True)
class GuildTrackedSeries:
    website_key: str
    url_name: str
    series_url: str
    title: str
    cover_url: str | None
    status: str | None
    added_at: str
    guild_id: int
    ping_role_id: int | None
    last_chapter_text: str | None = None
    last_chapter_url: str | None = None
    last_chapter_at: str | None = None
    is_nsfw: bool | None = None


def _as_bool(value: Any) -> bool | None:
    return None if value is None else bool(value)


def _row_to_tracked(row: Any) -> TrackedSeries:
    return TrackedSeries(
        website_key=row["website_key"],
        url_name=row["url_name"],
        series_url=row["series_url"],
        title=row["title"],
        cover_url=row["cover_url"],
        status=row["status"],
        added_at=row["added_at"],
        last_chapter_text=_optional(row, "last_chapter_text"),
        last_chapter_url=_optional(row, "last_chapter_url"),
        last_chapter_at=_optional(row, "last_chapter_at"),
        is_nsfw=_as_bool(_optional(row, "is_nsfw")),
    )


def _row_to_guild_tracked(row: Any) -> GuildTrackedSeries:
    return GuildTrackedSeries(
        website_key=row["website_key"],
        url_name=row["url_name"],
        series_url=row["series_url"],
        title=row["title"],
        cover_url=row["cover_url"],
        status=row["status"],
        added_at=row["added_at"],
        guild_id=row["guild_id"],
        ping_role_id=row["ping_role_id"],
        last_chapter_text=_optional(row, "last_chapter_text"),
        last_chapter_url=_optional(row, "last_chapter_url"),
        last_chapter_at=_optional(row, "last_chapter_at"),
        is_nsfw=_as_bool(_optional(row, "is_nsfw")),
    )


def _optional(row: Any, key: str) -> Any:
    try:
        return row[key]
    except KeyError, IndexError:
        return None


class TrackedStore:
    def __init__(self, pool: DbPool) -> None:
        self._pool = pool

    async def upsert_series(
        self,
        website_key: str,
        url_name: str,
        series_url: str,
        title: str,
        cover_url: str | None = None,
        status: str | None = None,
        *,
        last_chapter_text: str | None = None,
        last_chapter_url: str | None = None,
        last_chapter_at: str | None = None,
        is_nsfw: bool | None = None,
    ) -> None:
        await self._pool.execute(
            """
            INSERT INTO tracked_series (
              website_key, url_name, series_url, title, cover_url, status,
              last_chapter_text, last_chapter_url, last_chapter_at, is_nsfw
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(website_key, url_name) DO UPDATE SET
              series_url        = excluded.series_url,
              title             = excluded.title,
              cover_url         = excluded.cover_url,
              status            = excluded.status,
              last_chapter_text = COALESCE(excluded.last_chapter_text, last_chapter_text),
              last_chapter_url  = COALESCE(excluded.last_chapter_url,  last_chapter_url),
              last_chapter_at   = COALESCE(excluded.last_chapter_at,   last_chapter_at),
              is_nsfw           = COALESCE(excluded.is_nsfw, is_nsfw)
            """,
            (
                website_key,
                url_name,
                series_url,
                title,
                cover_url,
                status,
                last_chapter_text,
                last_chapter_url,
                last_chapter_at,
                None if is_nsfw is None else int(is_nsfw),
            ),
        )

    async def update_latest_chapter(
        self,
        website_key: str,
        url_name: str,
        *,
        text: str | None,
        url: str | None,
        at: str | None,
    ) -> None:
        await self._pool.execute(
            """
            UPDATE tracked_series
            SET last_chapter_text = ?,
                last_chapter_url  = ?,
                last_chapter_at   = ?
            WHERE website_key = ? AND url_name = ?
            """,
            (text, url, at, website_key, url_name),
        )

    async def update_cover(
        self, website_key: str, url_name: str, cover_url: str, *, is_nsfw: bool | None
    ) -> None:
        """Replace an outdated cover link.

        "Safe" was only said about the old image, so without a new rating it is dropped.
        Unrated series stay unrated: the Tracker asks the crawler about those.
        """
        await self._pool.execute(
            """
            UPDATE tracked_series
            SET cover_url = ?,
                is_nsfw   = CASE WHEN is_nsfw IS NULL THEN NULL
                                 ELSE COALESCE(?, NULLIF(is_nsfw, 0)) END
            WHERE website_key = ? AND url_name = ? AND cover_url IS NOT ?
            """,
            (
                cover_url,
                None if is_nsfw is None else int(is_nsfw),
                website_key,
                url_name,
                cover_url,
            ),
        )

    async def add_to_guild(
        self,
        guild_id: int,
        website_key: str,
        url_name: str,
        ping_role_id: int | None = None,
    ) -> None:
        await self._pool.execute(
            """
            INSERT OR IGNORE INTO tracked_in_guild (guild_id, website_key, url_name, ping_role_id)
            VALUES (?, ?, ?, ?)
            """,
            (guild_id, website_key, url_name, ping_role_id),
        )

    async def update_ping_role(
        self,
        guild_id: int,
        website_key: str,
        url_name: str,
        ping_role_id: int | None,
    ) -> None:
        await self._pool.execute(
            """
            UPDATE tracked_in_guild SET ping_role_id = ?
            WHERE guild_id = ? AND website_key = ? AND url_name = ?
            """,
            (ping_role_id, guild_id, website_key, url_name),
        )

    async def remove_from_guild(
        self, guild_id: int, website_key: str, url_name: str
    ) -> tuple[bool, int]:
        """Delete a guild's tracking row and return (was_last_tracker, remaining_count)."""
        await self._pool.execute(
            "DELETE FROM tracked_in_guild WHERE guild_id = ? AND website_key = ? AND url_name = ?",
            (guild_id, website_key, url_name),
        )
        return await self._remaining_trackers(website_key, url_name)

    async def _remaining_trackers(self, website_key: str, url_name: str) -> tuple[bool, int]:
        """Count the servers and DM readers still tracking a series: (none_left, count)."""
        row = await self._pool.fetchone(
            """
            SELECT
              (SELECT COUNT(*) FROM tracked_in_guild WHERE website_key = ?1 AND url_name = ?2)
              + (SELECT COUNT(*) FROM subscriptions
                 WHERE website_key = ?1 AND url_name = ?2 AND guild_id = 0) AS cnt
            """,
            (website_key, url_name),
        )
        remaining = row["cnt"] if row else 0
        return (remaining == 0, remaining)

    # Tracking in DMs is a personal subscription (guild_id 0), shared with the Tracker website.

    async def add_to_dm(self, user_id: int, website_key: str, url_name: str) -> None:
        await self._pool.execute(
            """
            INSERT OR IGNORE INTO subscriptions (user_id, guild_id, website_key, url_name)
            VALUES (?, 0, ?, ?)
            """,
            (user_id, website_key, url_name),
        )

    async def remove_from_dm(
        self, user_id: int, website_key: str, url_name: str
    ) -> tuple[bool, int]:
        """Stop tracking in a reader's DMs and return (was_last_tracker, remaining_count)."""
        await self._pool.execute(
            """
            DELETE FROM subscriptions
            WHERE user_id = ? AND guild_id = 0 AND website_key = ? AND url_name = ?
            """,
            (user_id, website_key, url_name),
        )
        return await self._remaining_trackers(website_key, url_name)

    async def list_for_dm(self, user_id: int) -> list[TrackedSeries]:
        """List what a reader tracks in DMs, even if the series' own row has been lost."""
        rows = await self._pool.fetchall(
            """
            SELECT s.website_key, s.url_name,
                   COALESCE(ts.series_url, '') AS series_url,
                   COALESCE(ts.title, s.url_name) AS title,
                   COALESCE(ts.added_at, s.subscribed_at) AS added_at,
                   ts.cover_url, ts.status, ts.last_chapter_text, ts.last_chapter_url,
                   ts.last_chapter_at, ts.is_nsfw
            FROM subscriptions s
            LEFT JOIN tracked_series ts
              ON ts.website_key = s.website_key AND ts.url_name = s.url_name
            WHERE s.user_id = ? AND s.guild_id = 0
            ORDER BY title
            """,
            (user_id,),
        )
        return [_row_to_tracked(row) for row in rows]

    async def delete_series(self, website_key: str, url_name: str) -> None:
        await self._pool.execute(
            "DELETE FROM tracked_series WHERE website_key = ? AND url_name = ?",
            (website_key, url_name),
        )

    async def list_for_guild(
        self, guild_id: int, *, limit: int | None = None, offset: int = 0
    ) -> list[GuildTrackedSeries]:
        if limit is None:
            query = """
                SELECT ts.*, tig.guild_id, tig.ping_role_id
                FROM tracked_in_guild tig
                JOIN tracked_series ts USING (website_key, url_name)
                WHERE tig.guild_id = ?
                ORDER BY ts.title
            """
            args: tuple[int, ...] = (guild_id,)
            if offset:
                query += " LIMIT -1 OFFSET ?"
                args = (guild_id, offset)
        else:
            query = """
                SELECT ts.*, tig.guild_id, tig.ping_role_id
                FROM tracked_in_guild tig
                JOIN tracked_series ts USING (website_key, url_name)
                WHERE tig.guild_id = ?
                ORDER BY ts.title
                LIMIT ? OFFSET ?
            """
            args = (guild_id, limit, offset)
        rows = await self._pool.fetchall(
            query,
            args,
        )
        return [_row_to_guild_tracked(r) for r in rows]

    async def find_in_guild(
        self, guild_id: int, website_key: str, url_name: str
    ) -> GuildTrackedSeries | None:
        """Return one guild's tracked row by its canonical series identifier."""
        row = await self._pool.fetchone(
            """
            SELECT ts.*, tig.guild_id, tig.ping_role_id
            FROM tracked_in_guild tig
            JOIN tracked_series ts USING (website_key, url_name)
            WHERE tig.guild_id = ? AND tig.website_key = ? AND tig.url_name = ?
            """,
            (guild_id, website_key, url_name),
        )
        return _row_to_guild_tracked(row) if row else None

    async def find(self, website_key: str, url_name: str) -> TrackedSeries | None:
        row = await self._pool.fetchone(
            "SELECT * FROM tracked_series WHERE website_key = ? AND url_name = ?",
            (website_key, url_name),
        )
        return _row_to_tracked(row) if row else None

    async def list_all_tracked(
        self, guild_id: int | None, user_id: int
    ) -> list[tuple[TrackedSeries, bool]]:
        """Every series that servers track, and whether it is tracked here.

        Here is ``guild_id`` or, when that is None, the reader's DMs.
        """
        rows = await self._pool.fetchall(
            """
            SELECT ts.*, MAX(t.here) AS tracked_here
            FROM (
              SELECT website_key, url_name, guild_id = ?1 AS here FROM tracked_in_guild
              UNION ALL
              SELECT website_key, url_name, 1 FROM subscriptions
              WHERE ?1 = 0 AND guild_id = 0 AND user_id = ?2
            ) t
            JOIN tracked_series ts USING (website_key, url_name)
            GROUP BY ts.website_key, ts.url_name
            """,
            (guild_id or 0, user_id),
        )
        return [(_row_to_tracked(row), bool(row["tracked_here"])) for row in rows]

    async def list_guilds_tracking(
        self, website_key: str, url_name: str
    ) -> list[GuildTrackedSeries]:
        rows = await self._pool.fetchall(
            """
            SELECT ts.*, tig.guild_id, tig.ping_role_id
            FROM tracked_in_guild tig
            JOIN tracked_series ts USING (website_key, url_name)
            WHERE tig.website_key = ? AND tig.url_name = ?
            """,
            (website_key, url_name),
        )
        return [_row_to_guild_tracked(r) for r in rows]

    async def count_for_guild(self, guild_id: int) -> int:
        row = await self._pool.fetchone(
            "SELECT COUNT(*) AS cnt FROM tracked_in_guild WHERE guild_id = ?",
            (guild_id,),
        )
        return row["cnt"] if row else 0

    async def count_tracked_in_servers(self) -> int:
        """Count the series tracked in servers the bot is still in."""
        row = await self._pool.fetchone(
            """
            SELECT COUNT(*) AS cnt FROM (
              SELECT DISTINCT website_key, url_name FROM tracked_in_guild
              WHERE guild_id NOT IN (SELECT guild_id FROM departed_guilds)
            )
            """
        )
        return row["cnt"] if row else 0

    async def list_distinct_series_refs(self) -> list[dict[str, int | str]]:
        rows = await self._pool.fetchall(
            """
            SELECT
              ts.website_key,
              ts.url_name,
              COUNT(*) AS tracked
            FROM tracked_in_guild tig
            JOIN tracked_series ts
              ON ts.website_key = tig.website_key AND ts.url_name = tig.url_name
            GROUP BY ts.website_key, ts.url_name
            """
        )
        return [
            {
                "website_key": str(row["website_key"]),
                "url_name": str(row["url_name"]),
                "tracked": int(row["tracked"]),
            }
            for row in rows
        ]
