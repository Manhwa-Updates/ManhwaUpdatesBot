import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from manhwa_bot import autocomplete
from manhwa_bot.cogs.bookmarks import BookmarksCog
from manhwa_bot.cogs.catalog import CatalogCog
from manhwa_bot.crawler.errors import CrawlerError
from manhwa_bot.db.bookmarks import BookmarkStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.db.tracked import TrackedStore

SITE = "omegascans"
SLUG = "a-knights-oath-42"
TITLE = "A Knight's Oath!"
URL = f"https://omegascans.org/series/{SLUG}"


def _interaction(pool, crawler):
    return SimpleNamespace(
        guild_id=None,
        user=SimpleNamespace(id=1),
        client=SimpleNamespace(
            db=pool,
            crawler=crawler,
            config=SimpleNamespace(supported_websites_cache=SimpleNamespace(ttl_seconds=60)),
            websites_cache=SimpleNamespace(get_or_set=AsyncMock(return_value=[])),
        ),
        edit_original_response=AsyncMock(),
        original_response=AsyncMock(),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def _assert_choice(interaction):
    choices = await autocomplete.user_bookmarks(interaction, "(omega knight's oath")
    assert [(c.name, c.value) for c in choices] == [(f"({SITE}) {TITLE}", f"{SITE}:{SLUG}")]


def test_bookmark_command_keeps_untracked_title(tmp_path):
    async def run():
        pool = await DbPool.open(str(tmp_path / "bot.db"))
        try:
            await apply_pending(pool)
            crawler = SimpleNamespace(
                request_with_progress=AsyncMock(
                    return_value={"title": TITLE, "url_name": SLUG, "url": URL}
                ),
                request=AsyncMock(return_value={"chapters": [{"name": "Chapter 1", "url": URL}]}),
            )
            interaction = _interaction(pool, crawler)
            cog = BookmarksCog(interaction.client)
            await cog.bookmark_new.callback(cog, interaction, f"{SITE}|{URL}", "Reading")
            await _assert_choice(interaction)
            assert await TrackedStore(pool).find(SITE, SLUG) is None
            crawler.request_with_progress.assert_awaited_once()
            crawler.request.assert_awaited_once()
        finally:
            await pool.close()

    asyncio.run(run())


def test_card_bookmark_survives_progress_and_tracking_changes(tmp_path):
    async def run():
        pool = await DbPool.open(str(tmp_path / "bot.db"))
        try:
            await apply_pending(pool)
            item = {"website_key": SITE, "title": TITLE, "url_name": SLUG, "url": URL}
            crawler = SimpleNamespace(
                request_with_progress=AsyncMock(return_value={"results": [item]})
            )
            interaction = _interaction(pool, crawler)
            cog = CatalogCog(interaction.client)
            await cog.search.callback(cog, interaction, "knight", SITE)
            view = interaction.edit_original_response.await_args.kwargs["view"]
            button = next(b for b in view.walk_children() if getattr(b, "label", "") == "Bookmark")
            await button.callback(interaction)
            await _assert_choice(interaction)
            store = BookmarkStore(pool)
            await store.upsert_bookmark(1, SITE, SLUG, last_read_index=5, only_advance=True)
            tracked = TrackedStore(pool)
            await tracked.upsert_series(SITE, SLUG, URL, "Updated Title")
            rows = await store.list_user_bookmarks_with_titles(1, folder="Reading")
            assert rows[0][1] == "Updated Title"
            await tracked.delete_series(SITE, SLUG)
            await _assert_choice(interaction)
        finally:
            await pool.close()

    asyncio.run(run())


def test_backfill_repairs_shared_slug_once_without_touching_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def run():
        pool = await DbPool.open(str(tmp_path / "bot.db"))
        try:
            await apply_pending(pool)
            store = BookmarkStore(pool)
            await TrackedStore(pool).upsert_series(SITE, SLUG, URL, SLUG)
            for user_id in (1, 2):
                await store.upsert_bookmark(
                    user_id, SITE, SLUG, folder="Finished", last_read_index=7
                )
            await store.upsert_bookmark(1, SITE, "missing")
            await pool.execute(
                "UPDATE bookmarks SET updated_at = '2020-01-01' WHERE url_name = ?", (SLUG,)
            )

            async def cached(kind, *, website_key, url_name, allow_live):
                assert (kind, website_key, allow_live) == ("series_data", SITE, False)
                if url_name == "missing":
                    raise CrawlerError("not_found", "cache miss")
                return {"title": TITLE}

            crawler = SimpleNamespace(request=AsyncMock(side_effect=cached))
            interaction = _interaction(pool, crawler)
            cog = BookmarksCog(interaction.client)
            await cog.cog_load()
            await cog._title_task
            await cog.cog_unload()
            await _assert_choice(interaction)
            [(bm, title)] = await store.list_user_bookmarks_with_titles(2, folder="Finished")
            assert (title, bm.last_read_index, bm.updated_at) == (TITLE, 7, "2020-01-01")
            assert crawler.request.await_count == 2
            assert await store.missing_title_keys() == [(SITE, "missing")]
        finally:
            await pool.close()

    asyncio.run(run())
