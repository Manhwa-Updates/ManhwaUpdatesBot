from __future__ import annotations

import asyncio

from manhwa_bot.crawler.chapter import Chapter
from manhwa_bot.db.bookmarks import BookmarkStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool


def test_inbox_filters_by_subscription_bookmark_and_dismissal() -> None:
    async def run() -> None:
        from manhwa_bot.db.release_inbox import ReleaseInboxStore

        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            inbox = ReleaseInboxStore(pool)
            for user, guild, date in ((1, 0, 1), (1, 100, 1), (2, 200, 1), (3, 0, 4)):
                await pool.execute(
                    "INSERT INTO subscriptions VALUES (?, ?, 'site', 'title', ?)",
                    (user, guild, f"2026-11-0{date} 00:00:00"),
                )

            async def record(event_id: int, index: int, *, paid=False, freed=False) -> None:
                await inbox.record(
                    event_id=event_id,
                    created_at="2026-11-02T01:00:00+01:00",
                    website_key="site",
                    url_name="title",
                    series_title="Title",
                    series_url="https://example.com/title",
                    chapter=Chapter(
                        f"Episode {index}", f"https://example.com/{index}", index, paid
                    ),
                    premium_freed=freed,
                )

            await record(1, 7)
            await record(2, 8, paid=True)
            await record(3, 8, freed=True)
            await BookmarkStore(pool).upsert_bookmark(1, "site", "title", last_read_index=7)

            async def ids(user: int, *, opted_out=False) -> list[int]:
                return [
                    release.event_id
                    for release in await inbox.list_pending(user, opted_out=opted_out, limit=10)
                ]

            assert await ids(1) == [2]
            assert await ids(2) == [2, 1]
            assert await ids(2, opted_out=True) == [3, 1]
            assert await ids(3) == []
            assert await ids(9) == []

            await inbox.dismiss(1, 2, opted_out=False)
            await inbox.dismiss(1, 2, opted_out=False)
            await record(2, 8, paid=True)
            assert await ids(1) == []
            assert await ids(2) == [2, 1]
            assert (await BookmarkStore(pool).get_bookmark(1, "site", "title")).last_read_index == 7
        finally:
            await pool.close()

    asyncio.run(run())
