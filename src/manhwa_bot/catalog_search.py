"""/search through the MangaUpdates catalog: find the series, then one website that has it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from .crawler.errors import CrawlerError, Disconnected, RequestTimeout
from .ui.components.catalog import build_catalog_view
from .ui.components.error import SOURCE_CRAWLER, build_error_view
from .ui.components.progress import ProgressLayoutState

_log = logging.getLogger(__name__)

_RESULT_LIMIT = 10
_QUERY_MAX = 200
_SEARCH_TIMEOUT_S = 20.0

WebsiteSearch = Callable[[discord.Interaction], Awaitable[None]]


class CatalogSearch:
    """``search_websites`` runs the plain website search on an interaction already answered."""

    def __init__(
        self,
        bot: Any,
        query: str,
        *,
        search_websites: WebsiteSearch,
        load_websites: Callable[[], Awaitable[dict[str, dict]]],
    ) -> None:
        self._bot = bot
        self._query = query.strip()[:_QUERY_MAX]
        self._search_websites = search_websites
        self._load_websites = load_websites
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

    async def _find(
        self, interaction: discord.Interaction, series: dict, website_key: str | None = None
    ) -> None:
        websites = await self._load_websites()
        edit_lock = asyncio.Lock()
        finished = False

        async def on_website(choice: discord.Interaction, key: str) -> None:
            await choice.response.defer()
            await self._find(choice, series, key)

        async def show(found: dict | None, searching: list[str] | None = None) -> None:
            view = build_catalog_view(
                series,
                found,
                websites=websites,
                invoker_id=interaction.user.id,
                searching=searching,
                asked_website=website_key,
                other_series=[item for item in self._results if item is not series],
                on_website=on_website,
                on_series=self._on_series,
                on_search_websites=self._on_search_websites,
            )
            await interaction.edit_original_response(view=view)

        async def on_partial(data: dict) -> None:
            async with edit_lock:
                if not finished:
                    await show(None, data.get("searching"))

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
                await interaction.edit_original_response(
                    view=build_error_view(str(exc), source=SOURCE_CRAWLER, bot=self._bot)
                )
            return
        async with edit_lock:
            finished = True
            await show(found)
