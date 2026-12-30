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
from manhwa_bot.ui import emojis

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
        guild_id=1,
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


def _cog(crawler: _Crawler, tracked: Any = ()) -> CatalogCog:
    async def get_or_set(_key, loader, _ttl):
        return await loader()

    cog = CatalogCog(
        SimpleNamespace(  # type: ignore[arg-type]
            crawler=crawler,
            db=None,
            websites_cache=SimpleNamespace(get_or_set=get_or_set),
            config=SimpleNamespace(supported_websites_cache=SimpleNamespace(ttl_seconds=1)),
        )
    )
    cog._tracked = SimpleNamespace(list_all_tracked=AsyncMock(return_value=list(tracked)))
    return cog


async def _search(crawler: _Crawler, website: str | None = None, tracked: Any = ()) -> Any:
    interaction = _interaction()
    await CatalogCog.search.callback(_cog(crawler, tracked), interaction, "deadbeat", website)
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


def _select(view: discord.ui.LayoutView, placeholder: str = "Search another website") -> Any:
    return next(i for i in view.walk_children() if getattr(i, "placeholder", "") == placeholder)


def _labels(view: discord.ui.LayoutView) -> list[str]:
    return [i.label for i in view.walk_children() if isinstance(i, discord.ui.Button)]


def _tracked(website_key: str, title: str = "The Lazy Lord", *, here: bool = True) -> Any:
    url = f"https://{website_key}.example/t"
    row = SimpleNamespace(website_key=website_key, url_name="t", title=title, series_url=url)
    return row, here


def test_searching_is_animated() -> None:
    interaction = asyncio.run(
        _search(_Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND))
    )
    assert f"{emojis.LOADING} Searching" in _text(_view(interaction, -2))


def test_buttons_follow_the_chosen_website() -> None:
    async def run() -> None:
        crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND)
        view = _view(await _search(crawler))
        assert _labels(view)[0] == "Track and Subscribe on Asura Scans"
        assert [o.value for o in _select(view).options if o.default] == ["asura"]

        flame = {**ASURA, "website_key": "flame", "url": "https://flame.example/2"}
        crawler.answers["catalog_find"] = {
            "result": flame,
            "also_on": [{"website_key": "asura", "url": None}],
            "other_websites": ["comix"],
        }
        view = _view(await _choose(view, "Search another website", "flame"))
        assert _labels(view)[0] == "Track and Subscribe on Flame"

        # Going back needs no new search.
        calls = len(crawler.calls)
        view = _view(await _choose(view, "Search another website", "asura"))
        assert _labels(view)[0] == "Track and Subscribe on Asura Scans"
        assert len(crawler.calls) == calls
        assert {o.value for o in _select(view).options} == {"asura", "webtoon", "flame", "comix"}

    asyncio.run(run())


def test_a_failed_website_leaves_the_others_within_reach() -> None:
    async def run() -> None:
        crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND)
        view = _view(await _search(crawler))
        crawler.answers["catalog_find"] = CrawlerError("website_disabled", "disabled")
        view = _view(await _choose(view, "Search another website", "comix"))
        assert "Couldn't search Comix" in _text(view)
        view = _view(await _choose(view, "Search another website", "asura"))
        assert _labels(view)[0] == "Track and Subscribe on Asura Scans"

    asyncio.run(run())


def test_a_series_tracked_here_is_named_and_used_first() -> None:
    crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND)
    tracked = [
        _tracked("mangadex", "Deadbeat Noble", here=False),
        _tracked("comix", "the lazy lord!"),
        _tracked("flame", "Another Lord"),
    ]
    interaction = asyncio.run(_search(crawler, tracked=tracked))
    for index in (-2, -1):
        text = _text(_view(interaction, index))
        assert "**Already tracked in this server** on [Comix](https://comix.example/t)" in text
        assert "**Already tracked in other servers** on [Mangadex]" in text
    view = _view(interaction)
    assert _labels(view)[0] == "Subscribe on Comix"
    options = {o.value: o.description for o in _select(view).options}
    assert options["comix"] == "Tracked in this server"
    assert options["mangadex"] == "Tracked in other servers"
    assert options["flame"] is None


def test_in_dms_the_result_speaks_of_your_dms() -> None:
    async def run() -> None:
        interaction = _interaction()
        interaction.guild_id = None
        crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=FOUND)
        cog = _cog(crawler, [_tracked("comix"), _tracked("asura", here=False)])
        await CatalogCog.search.callback(cog, interaction, "deadbeat", None)
        assert "**Already tracked in your DMs** on [Comix]" in _text(_view(interaction))
        assert "**Already tracked in servers** on [Asura Scans]" in _text(_view(interaction))

    asyncio.run(run())


def test_tracked_copies_are_known_by_other_titles_and_by_address() -> None:
    found = {**FOUND, "series": {**SERIES, "alternate_titles": ["Idle Lord"]}}
    crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find=found)
    renamed = SimpleNamespace(
        website_key="asura", url_name="deadbeat", title="TLL", series_url="https://a.example"
    )
    tracked = [_tracked("comix", "Idle Lord", here=False), (renamed, True)]
    view = _view(asyncio.run(_search(crawler, tracked=tracked)))
    assert "**Already tracked in this server** on [Asura Scans]" in _text(view)
    assert "**Already tracked in other servers** on [Comix]" in _text(view)
    assert _labels(view)[0] == "Subscribe on Asura Scans"


def test_a_tracked_copy_is_used_when_the_search_finds_nothing() -> None:
    crawler = _Crawler(catalog_search={"results": [SERIES]}, catalog_find={"result": None})
    interaction = asyncio.run(_search(crawler, tracked=[_tracked("comix", here=False)]))
    assert _labels(_view(interaction))[0] == "Track and Subscribe on Comix"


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
