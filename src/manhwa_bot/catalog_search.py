"""/search through the MangaUpdates catalog: find the series, then one website that has it."""

from __future__ import annotations

import asyncio
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import discord

from .crawler.errors import CrawlerError, Disconnected, RequestTimeout
from .db.tracked import TrackedSeries
from .ui.components.catalog import TrackedCopy, build_catalog_view
from .ui.components.error import SOURCE_CRAWLER, build_error_view
from .ui.components.progress import ProgressLayoutState

_log = logging.getLogger(__name__)

_RESULT_LIMIT = 10
_QUERY_MAX = 200
_SEARCH_TIMEOUT_S = 20.0

WebsiteSearch = Callable[[discord.Interaction], Awaitable[None]]


def _title_key(title: object) -> str:
    text = unicodedata.normalize("NFKD", str(title or "")).casefold()
    return "".join(ch for ch in text.replace("&", "and") if ch.isalnum())


@dataclass
class _Places:
    """What this search has learned about where one series is."""

    copies: dict[str, dict] = field(default_factory=dict)  # Found, so the buttons can use them.
    listed: dict[str, dict] = field(default_factory=dict)
    others: dict[str, None] = field(default_factory=dict)

    def add(self, found: dict) -> None:
        if result := found.get("result"):
            self.copies[str(result["website_key"])] = result
        for item in found.get("also_on") or []:
            self.listed[str(item["website_key"])] = item
        self.others |= dict.fromkeys(str(key) for key in found.get("other_websites") or [])

    def show(self, key: str | None, **found: Any) -> dict:
        also_on = {k: v for k, v in (self.copies | self.listed | self.copies).items() if k != key}
        return {
            **found,
            "result": self.copies.get(key) if key else None,
            "also_on": list(also_on.values()),
            "other_websites": [k for k in self.others if k != key and k not in also_on],
        }


class CatalogSearch:
    """``search_websites`` runs the plain website search on an interaction already answered."""

    def __init__(
        self,
        bot: Any,
        query: str,
        *,
        search_websites: WebsiteSearch,
        load_websites: Callable[[], Awaitable[dict[str, dict]]],
        load_tracked: Callable[[], Awaitable[list[tuple[TrackedSeries, bool]]]],
    ) -> None:
        self._bot = bot
        self._query = query.strip()[:_QUERY_MAX]
        self._search_websites = search_websites
        self._load_websites = load_websites
        self._load_tracked = load_tracked
        self._results: list[dict] = []

    async def run(self, interaction: discord.Interaction, *, request_id: str) -> None:
        progress = ProgressLayoutState(command_name="/search", request_id=request_id, bot=self._bot)
        progress.add("Looking up the series on MangaUpdates.")
        await interaction.response.send_message(view=progress.to_view(), ephemeral=True)
        try:
            data = await self._bot.crawler.request_with_progress(
                "catalog_search",
                request_id=request_id,
                timeout=_SEARCH_TIMEOUT_S,
                query=self._query,
                limit=_RESULT_LIMIT,
            )
        except (CrawlerError, RequestTimeout, Disconnected) as exc:
            _log.info("catalog search unavailable, searching websites instead: %s", exc)
            data = {}
        self._results = data.get("results") or []
        if not self._results:
            await self._search_websites(interaction)
            return
        await self._find(interaction, self._results[0])

    async def _on_search_websites(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self._search_websites(interaction)

    async def _on_series(self, interaction: discord.Interaction, catalog_id: str) -> None:
        await interaction.response.defer()
        series = next(item for item in self._results if str(item["catalog_id"]) == catalog_id)
        await self._find(interaction, series)

    async def _tracked_copies(self, series: dict, places: _Places) -> list[TrackedCopy]:
        """Copies that servers track, matched by title, one per website, this server's first."""
        titles = [series.get("title"), series.get("matched_title")]
        titles += series.get("alternate_titles") or []
        wanted = {_title_key(title) for title in titles} - {""}
        found = {(key, str(copy["url_name"])) for key, copy in places.copies.items()}
        copies = [
            TrackedCopy(row.website_key, row.url_name, row.title, row.series_url or None, here)
            for row, here in await self._load_tracked()
            if _title_key(row.title) in wanted or (row.website_key, row.url_name) in found
        ]
        copies.sort(key=lambda copy: not copy.here)
        by_website: dict[str, TrackedCopy] = {}
        for copy in copies:
            by_website.setdefault(copy.website_key, copy)
        return list(by_website.values())

    async def _find(
        self,
        interaction: discord.Interaction,
        series: dict,
        website_key: str | None = None,
        places: _Places | None = None,
    ) -> None:
        """Show where a series is. ``places`` is what earlier searches for it have learned."""
        places = places or _Places()
        websites = await self._load_websites()
        tracked = await self._tracked_copies(series, places)
        edit_lock = asyncio.Lock()
        finished = False

        async def on_website(choice: discord.Interaction, key: str) -> None:
            await choice.response.defer()
            await self._find(choice, series, key, places)

        async def show(found: dict | None, searching: list[str] | None = None) -> None:
            view = build_catalog_view(
                series,
                found,
                websites=websites,
                invoker_id=interaction.user.id,
                searching=searching,
                asked_website=website_key,
                tracked=tracked,
                in_dms=interaction.guild_id is None,
                other_series=[
                    item for item in self._results if item["catalog_id"] != series["catalog_id"]
                ],
                on_website=on_website,
                on_series=self._on_series,
                on_search_websites=self._on_search_websites,
            )
            await interaction.edit_original_response(view=view)

        async def on_partial(data: dict) -> None:
            async with edit_lock:
                if not finished:
                    await show(None, data.get("searching"))

        if website_key in places.copies:
            await show(places.show(website_key))
            return
        fields = {"website_key": website_key} if website_key else {}
        try:
            await show(None, [website_key] if website_key else None)
            found = await self._bot.crawler.request_with_progress(
                "catalog_find",
                on_partial=on_partial,
                catalog_id=series["catalog_id"],
                query=self._query,
                **fields,
            )
        except (CrawlerError, RequestTimeout, Disconnected) as exc:
            async with edit_lock:
                finished = True
                if website_key and places.copies:
                    # Keep the other websites within reach.
                    failed = [{"website_key": website_key, "reason": str(exc)}]
                    await show(places.show(website_key, failed_websites=failed))
                    return
                await interaction.edit_original_response(
                    view=build_error_view(str(exc), source=SOURCE_CRAWLER, bot=self._bot)
                )
            return
        places.add(found)
        # The search result has only some of the titles; this answer has them all.
        known = {**series, **(found.get("series") or {})}
        known["matched_title"] = series.get("matched_title")
        tracked = await self._tracked_copies(known, places)
        for copy in tracked:
            places.copies.setdefault(copy.website_key, copy.as_result())
        chosen = website_key
        if chosen is None:
            result = found.get("result")
            chosen = str(result["website_key"]) if result else None
            here = [copy.website_key for copy in tracked if copy.here]
            if here and chosen not in here:
                chosen = here[0]
            elif chosen is None and tracked:
                chosen = tracked[0].website_key
        async with edit_lock:
            finished = True
            await show(places.show(chosen, failed_websites=found.get("failed_websites")))
