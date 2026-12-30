"""Store for the bookmarks table."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .pool import DbPool


@dataclass(frozen=True)
class Bookmark:
    user_id: int
    website_key: str
    url_name: str
    folder: str
    last_read_chapter: str | None
    last_read_index: int | None
    created_at: str
    updated_at: str
    series_title: str | None = None


def _row_to_bookmark(row: Any) -> Bookmark:
    return Bookmark(
        user_id=row["user_id"],
        website_key=row["website_key"],
        url_name=row["url_name"],
        folder=row["folder"],
        last_read_chapter=row["last_read_chapter"],
        last_read_index=row["last_read_index"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        series_title=row["series_title"],
    )


class BookmarkStore:
    def __init__(self, pool: DbPool) -> None:
        self._pool = pool

    async def upsert_bookmark(
        self,
        user_id: int,
        website_key: str,
        url_name: str,
        folder: str = "Reading",
        last_read_chapter: str | None = None,
        last_read_index: int | None = None,
        *,
        only_advance: bool = False,
        series_title: str | None = None,
    ) -> bool:
        cursor = await self._pool.execute(
            """
            INSERT INTO bookmarks
              (user_id, website_key, url_name, folder, last_read_chapter, last_read_index, series_title)
            VALUES (?1, ?2, ?3, ?4, ?5, ?6, COALESCE(
              NULLIF(NULLIF(TRIM(?7), ''), ?3),
              (SELECT NULLIF(NULLIF(TRIM(title), ''), ?3) FROM tracked_series
               WHERE website_key = ?2 AND url_name = ?3)
            ))
            ON CONFLICT(user_id, website_key, url_name) DO UPDATE SET
              series_title      = COALESCE(excluded.series_title, bookmarks.series_title),
              folder            = CASE WHEN ?8 THEN bookmarks.folder ELSE excluded.folder END,
              last_read_chapter = excluded.last_read_chapter,
              last_read_index   = excluded.last_read_index,
              updated_at        = CURRENT_TIMESTAMP
            WHERE NOT ?8 OR bookmarks.last_read_index IS NULL
              OR excluded.last_read_index > bookmarks.last_read_index
            """,
            (
                user_id,
                website_key,
                url_name,
                folder,
                last_read_chapter,
                last_read_index,
                series_title,
                only_advance,
            ),
        )
        return cursor.rowcount == 1

    async def get_bookmark(self, user_id: int, website_key: str, url_name: str) -> Bookmark | None:
        row = await self._pool.fetchone(
            "SELECT * FROM bookmarks WHERE user_id = ? AND website_key = ? AND url_name = ?",
            (user_id, website_key, url_name),
        )
        return _row_to_bookmark(row) if row else None

    async def list_user_bookmarks(
        self,
        user_id: int,
        *,
        folder: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> list[Bookmark]:
        if folder is not None:
            rows = await self._pool.fetchall(
                """
                SELECT * FROM bookmarks
                WHERE user_id = ? AND folder = ?
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, folder, limit, offset),
            )
        else:
            rows = await self._pool.fetchall(
                """
                SELECT * FROM bookmarks
                WHERE user_id = ?
                ORDER BY updated_at DESC
                LIMIT ? OFFSET ?
                """,
                (user_id, limit, offset),
            )
        return [_row_to_bookmark(r) for r in rows]

    async def list_user_bookmarks_with_titles(
        self,
        user_id: int,
        *,
        folder: str | None = None,
        limit: int = 25,
        offset: int = 0,
    ) -> list[tuple[Bookmark, str]]:
        """Prefer the current tracked title, then the title saved with the bookmark."""
        rows = await self._pool.fetchall(
            """
            SELECT b.*, COALESCE(NULLIF(NULLIF(TRIM(t.title), ''), b.url_name),
                                 b.series_title, b.url_name) AS display_title
            FROM bookmarks b LEFT JOIN tracked_series t USING (website_key, url_name)
            WHERE b.user_id = ? AND (? IS NULL OR b.folder = ?)
            ORDER BY b.updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (user_id, folder, folder, limit, offset),
        )
        return [(_row_to_bookmark(r), str(r["display_title"])) for r in rows]

    async def missing_title_keys(self) -> list[tuple[str, str]]:
        rows = await self._pool.fetchall(
            """
            SELECT b.website_key, b.url_name
            FROM bookmarks b LEFT JOIN tracked_series t USING (website_key, url_name)
            WHERE b.series_title IS NULL AND NULLIF(NULLIF(TRIM(t.title), ''), b.url_name) IS NULL
            GROUP BY b.website_key, b.url_name
            ORDER BY MAX(b.updated_at) DESC
            """
        )
        return [(r["website_key"], r["url_name"]) for r in rows]

    async def fill_missing_title(self, website_key: str, url_name: str, title: str | None) -> None:
        """Fill only missing titles, preserving reading progress and sort order."""
        title = (title or "").strip()
        if title and title != url_name:
            await self._pool.execute(
                """
                UPDATE bookmarks SET series_title = ?
                WHERE website_key = ? AND url_name = ? AND series_title IS NULL
                """,
                (title, website_key, url_name),
            )

    async def delete_bookmark(self, user_id: int, website_key: str, url_name: str) -> None:
        await self._pool.execute(
            "DELETE FROM bookmarks WHERE user_id = ? AND website_key = ? AND url_name = ?",
            (user_id, website_key, url_name),
        )

    async def update_last_read(
        self,
        user_id: int,
        website_key: str,
        url_name: str,
        *,
        chapter_text: str,
        chapter_index: int,
    ) -> None:
        await self._pool.execute(
            """
            UPDATE bookmarks
            SET last_read_chapter = ?, last_read_index = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND website_key = ? AND url_name = ?
            """,
            (chapter_text, chapter_index, user_id, website_key, url_name),
        )

    async def update_folder(
        self, user_id: int, website_key: str, url_name: str, folder: str
    ) -> None:
        await self._pool.execute(
            """
            UPDATE bookmarks
            SET folder = ?, updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND website_key = ? AND url_name = ?
            """,
            (folder, user_id, website_key, url_name),
        )

    async def count_for_user(self, user_id: int) -> int:
        row = await self._pool.fetchone(
            "SELECT COUNT(*) AS cnt FROM bookmarks WHERE user_id = ?",
            (user_id,),
        )
        return row["cnt"] if row else 0

    async def list_distinct_series_refs(self) -> list[dict[str, int | str]]:
        rows = await self._pool.fetchall(
            """
            SELECT website_key, url_name, COUNT(*) AS bookmarks
            FROM bookmarks
            GROUP BY website_key, url_name
            """
        )
        return [
            {
                "website_key": str(row["website_key"]),
                "url_name": str(row["url_name"]),
                "bookmarks": int(row["bookmarks"]),
            }
            for row in rows
        ]
