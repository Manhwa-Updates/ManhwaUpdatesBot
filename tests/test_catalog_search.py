from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import discord

from manhwa_bot.cogs.catalog import CatalogCog
from manhwa_bot.crawler.errors import CrawlerError
from manhwa_bot.db.bookmarks import BookmarkStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool

SERIES = {
    "catalog_id": 7,
    "title": "The Lazy Lord",
    "matched_title": "Deadbeat Noble",
    "url": "https://www.mangaupdates.com/series/7",
    "cover_url": "https://cdn.example/7.jpg",
    "type": "Manhwa",
    "year": "2021",
    "rating": 7.69,
    "genres": ["Action", "Fantasy"],
    "description": "A story.",
}
OTHER = {**SERIES, "catalog_id": 9, "title": "Another Lord", "matched_title": "Another Lord"}
ASURA = {
    "website_key": "asura",
    "url_name": "deadbeat",
    "title": "Deadbeat Noble",
    "url": "https://asura.example/deadbeat",
}
FOUND = {
    "partials": [{"searching": ["asura"]}],
    "result": ASURA,
    "also_on": [
        {"website_key": "webtoon", "url": None},
        {"website_key": "flame", "url": "https://flame.example/2"},
    ],
    "other_websites": ["comix"],
}


def _interaction() -> Any:
    return SimpleNamespace(
        user=SimpleNamespace(id=123),
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        edit_original_response=AsyncMock(),
        original_response=AsyncMock(),
    )


class _Crawler:
    def __init__(self, **answers: Any) -> None:
        self.answers, self.calls = answers, []

    async def request(self, type_: str, **_: Any) -> dict:
        return {
            "websites": [
                {"key": "asura", "name": "asura scans"},
                {"key": "webtoon", "base_url": "https://webtoon.example"},
            ]
        }

    async def request_with_progress(self, type_: str, *, on_partial=None, **fields: Any) -> dict:
        self.calls.append((type_, fields))
        answer = self.answers[type_]
        if isinstance(answer, Exception):
            raise answer
        for partial in answer.get("partials", []):
            await on_partial(partial)
        return answer


def _cog(crawler: _Crawler) -> CatalogCog:
    async def get_or_set(_key, loader, _ttl):
        return await loader()

    return CatalogCog(
        SimpleNamespace(  # type: ignore[arg-type]
            crawler=crawler,
            db=None,
            websites_cache=SimpleNamespace(get_or_set=get_or_set),
            config=SimpleNamespace(supported_websites_cache=SimpleNamespace(ttl_seconds=1)),
        )
    )


async def _search(crawler: _Crawler, website: str | None = None) -> Any:
    interaction = _interaction()
    await CatalogCog.search.callback(_cog(crawler), interaction, "deadbeat", website)
    return interaction


def _view(interaction: Any, index: int = -1) -> discord.ui.LayoutView:
    return interaction.edit_original_response.await_args_list[index].kwargs["view"]


def _text(view: discord.ui.LayoutView) -> str:
    return "\n".join(getattr(item, "content", "") for item in view.walk_children())


def _button(view: discord.ui.LayoutView, label: str) -> Any:
    return next(item for item in view.walk_children() if getattr(item, "label", "") == label)


async def _choose(view: discord.ui.LayoutView, placeholder: str, value: str) -> Any:
    select = next(
        item for item in view.walk_children() if getattr(item, "placeholder", "") == placeholder
    )
    assert value in [option.value for option in select.options]
    select._values = [value]
    interaction = _interaction()
    await select.callback(interaction)
    return interaction


def test_search_shows_the_series_on_one_website_and_links_the_others() -> None:
    crawler = _Crawler(catalog_search={"results": [SERIES, OTHER]}, catalog_find=FOUND)
    interaction = asyncio.run(_search(crawler))

    assert crawler.calls[-1] == ("catalog_find", {"catalog_id": 7, "query": "deadbeat"})
    assert "Searching Asura Scans..." in _text(_view(interaction, -2))
    view = _view(interaction)
    text = _text(view)
    assert "[The Lazy Lord](https://www.mangaupdates.com/series/7)" in text
    assert "Also known as Deadbeat Noble" in text
    assert "**Read it on [Asura Scans](https://asura.example/deadbeat)**" in text
    assert (
        "It's also supported on [Webtoon](https://webtoon.example), "
        "[Flame](https://flame.example/2)" in text
    )
    assert "Data from [MangaUpdates]" in text
    assert _button(view, "Bookmark")


def test_another_website_can_be_searched() -> None:
    async def run() -> None:
        crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND)
        view = _view(await _search(crawler))
        crawler.answers["catalog_find"] = {**FOUND, "result": None}
        interaction = await _choose(view, "Search another website", "comix")
        assert crawler.calls[-1][1]["website_key"] == "comix"
        assert "Couldn't find it on Comix." in _text(_view(interaction))

    asyncio.run(run())


def test_another_series_can_be_chosen() -> None:
    async def run() -> None:
        crawler = _Crawler(catalog_search={"results": [SERIES, OTHER]}, catalog_find=FOUND)
        interaction = await _choose(_view(await _search(crawler)), "Not the right series?", "9")
        assert crawler.calls[-1] == ("catalog_find", {"catalog_id": 9, "query": "deadbeat"})
        assert "Another Lord" in _text(_view(interaction))

    asyncio.run(run())


def test_no_website_has_it() -> None:
    async def run() -> None:
        missing = {
            "result": None,
            "failed_websites": [{"website_key": "comix", "reason": "took too long"}],
        }
        crawler = _Crawler(
            catalog_search={"results": [SERIES]}, catalog_find=missing, search={"results": []}
        )
        view = _view(await _search(crawler))
        assert "Couldn't find it on the websites I searched." in _text(view)
        assert "Couldn't search Comix" in _text(view)

        again = _interaction()
        await _button(view, "Search by title instead").callback(again)
        assert crawler.calls[-1][0] == "search"
        assert "No results" in _text(_view(again))

    asyncio.run(run())


def test_websites_are_searched_when_the_catalog_cannot_help() -> None:
    for answer in ({"results": []}, CrawlerError("unknown_type", "unsupported message type")):
        crawler = _Crawler(catalog_search=answer, search={"results": []})
        interaction = asyncio.run(_search(crawler))
        assert [type_ for type_, _ in crawler.calls] == ["catalog_search", "search"]
        interaction.response.send_message.assert_awaited_once()


def test_choosing_a_website_skips_the_catalog() -> None:
    crawler = _Crawler(search={"results": []})
    asyncio.run(_search(crawler, "asura"))
    assert [type_ for type_, _ in crawler.calls] == ["search"]


def test_adult_covers_are_spoilered() -> None:
    adult = {**SERIES, "genres": ["Smut"]}
    view = _view(
        asyncio.run(_search(_Crawler(catalog_search={"results": [adult]}, catalog_find=FOUND)))
    )
    gallery = next(i for i in view.walk_children() if isinstance(i, discord.ui.MediaGallery))
    assert gallery.items[0].spoiler is True


def test_bookmark_from_the_result_keeps_the_series_title(tmp_path) -> None:
    async def run() -> None:
        pool = await DbPool.open(str(tmp_path / "test.db"))
        await apply_pending(pool)
        try:
            view = _view(
                await _search(_Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND))
            )
            interaction = _interaction()
            interaction.client = SimpleNamespace(db=pool)
            await _button(view, "Bookmark").callback(interaction)
            [(_, title)] = await BookmarkStore(pool).list_user_bookmarks_with_titles(123)
            assert title == ASURA["title"]
        finally:
            await pool.close()

    asyncio.run(run())
