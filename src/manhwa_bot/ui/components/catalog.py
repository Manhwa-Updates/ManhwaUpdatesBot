"""Catalog layout: a series from MangaUpdates and where to read it.

MangaUpdates requires a credit with a link wherever its data is shown.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import discord

from .. import emojis
from .base import (
    BaseLayoutView,
    footer_section,
    hero_cover_gallery,
    safe_truncate,
    small_separator,
)
from .nsfw import should_spoiler
from .series_info import SeriesActionRow

_SYNOPSIS_MAX = 700
_ADULT_GENRES = {"adult", "hentai", "smut"}

_OPTIONS_MAX = 25

ButtonHandler = Callable[[discord.Interaction], Awaitable[None]]
ChoiceHandler = Callable[[discord.Interaction, str], Awaitable[None]]


def _is_adult(series: dict) -> bool:
    return any(str(genre).lower() in _ADULT_GENRES for genre in series.get("genres") or [])


def _series_container(series: dict) -> discord.ui.Container:
    title, url = str(series.get("title") or "Unknown"), series.get("url")
    details = [str(series[key]) for key in ("type", "year") if series.get(key)]
    if series.get("rating"):
        details.append(f"⭐ {series['rating']}")
    lines = [f"## [{title}]({url})" if url else f"## {title}"]
    matched = series.get("matched_title")
    if matched and matched != title:
        lines.append(f"-# Also known as {safe_truncate(str(matched), 200)}")
    if details:
        lines.append(" • ".join(details))
    if series.get("genres"):
        lines.append(f"**Genres:** {', '.join(str(genre) for genre in series['genres'][:8])}")

    container = discord.ui.Container()
    gallery = hero_cover_gallery(series.get("cover_url"), spoiler=should_spoiler(_is_adult(series)))
    if gallery is not None:
        container.add_item(gallery)
    container.add_item(discord.ui.TextDisplay("\n".join(lines)))
    return container


def _credit(series: dict) -> str:
    url = series.get("url")
    return f"Data from [MangaUpdates]({url})" if url else "Data from MangaUpdates"


@dataclass(frozen=True)
class TrackedCopy:
    """A copy of the series that some server already tracks."""

    website_key: str
    url_name: str
    title: str
    url: str | None
    here: bool

    def as_result(self) -> dict:
        return {
            "website_key": self.website_key,
            "url_name": self.url_name,
            "title": self.title,
            "url": self.url,
        }


def _website_name(key: str, websites: dict[str, dict]) -> str:
    return str(websites.get(key, {}).get("name") or key).title()


class _Choice(discord.ui.Select):
    def __init__(
        self, placeholder: str, options: list[discord.SelectOption], on_choose: ChoiceHandler
    ) -> None:
        super().__init__(placeholder=placeholder, options=options[:_OPTIONS_MAX])
        self._on_choose = on_choose

    async def callback(self, interaction: discord.Interaction) -> None:
        await self._on_choose(interaction, self.values[0])


def _series_option(series: dict) -> discord.SelectOption:
    details = [str(series[key]) for key in ("type", "year") if series.get(key)]
    return discord.SelectOption(
        label=safe_truncate(str(series.get("title") or "Unknown"), 100),
        value=str(series["catalog_id"]),
        description=" • ".join(details) or None,
    )


def build_catalog_view(
    series: dict,
    found: dict | None,
    *,
    websites: dict[str, dict],
    invoker_id: int,
    searching: list[str] | None = None,
    asked_website: str | None = None,
    tracked: list[TrackedCopy],
    in_dms: bool = False,
    other_series: list[dict],
    on_website: ChoiceHandler,
    on_series: ChoiceHandler,
    on_search_websites: ButtonHandler,
) -> BaseLayoutView:
    """Show a series and where to read it. ``found`` is None while websites are searched.

    The buttons act on the website of ``found["result"]``, which the reader can change.
    """

    def link(item: dict) -> str:
        key = str(item["website_key"])
        url = item.get("url") or websites.get(key, {}).get("base_url")
        name = _website_name(key, websites)
        return f"[{name}]({url})" if url else name

    def names(keys: list[str]) -> str:
        return ", ".join(_website_name(key, websites) for key in keys)

    container = _series_container(series)
    if series.get("description"):
        container.add_item(
            discord.ui.TextDisplay(safe_truncate(str(series["description"]), _SYNOPSIS_MAX))
        )
    container.add_item(small_separator())
    place, others = ("your DMs", "servers") if in_dms else ("this server", "other servers")
    notes = [
        f"{emojis.CHECK} **{label}** on {', '.join(link(copy.as_result()) for copy in copies)}"
        for label, copies in (
            (f"Already tracked in {place}", [copy for copy in tracked if copy.here]),
            (f"Already tracked in {others}", [copy for copy in tracked if not copy.here]),
        )
        if copies
    ]

    if found is None:
        where = f" {names(searching)}" if searching else " for a website that has it"
        lines = [f"{emojis.LOADING} Searching{where}...", *notes]
        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(footer_section(None, extra=_credit(series)))
        view = BaseLayoutView(invoker_id=invoker_id)
        view.add_item(container)
        return view

    result = found.get("result")
    also_on = found.get("also_on") or []
    failed = [str(item["website_key"]) for item in found.get("failed_websites") or []]
    if result:
        lines = [f"📖 **Read it on {link(result)}**"]
    elif asked_website in failed:
        lines = [f"{emojis.WARNING} Couldn't search {names([asked_website])}. Try again later."]
    elif asked_website:
        lines = [f"Couldn't find it on {names([asked_website])}."]
    else:
        lines = ["Couldn't find it on the websites I searched."]
        if failed:
            lines.append(f"{emojis.WARNING} Couldn't search {names(failed)}")
    if also_on:
        lines.append(f"It's also supported on {', '.join(link(item) for item in also_on)}")
    container.add_item(discord.ui.TextDisplay("\n".join([*lines, *notes])))
    container.add_item(small_separator())
    container.add_item(footer_section(None, extra=_credit(series)))

    chosen = str(result["website_key"]) if result else None
    keys = [chosen] if chosen else []
    keys += [str(item["website_key"]) for item in also_on]
    keys += [str(key) for key in found.get("other_websites") or []]
    keys = list(dict.fromkeys(keys))
    if [key for key in keys if key != chosen]:
        here = {copy.website_key for copy in tracked if copy.here}
        elsewhere = {copy.website_key for copy in tracked}
        options = [
            discord.SelectOption(
                label=safe_truncate(_website_name(key, websites), 100),
                value=key,
                default=key == chosen,
                description=f"Tracked in {place}"
                if key in here
                else f"Tracked in {others}"
                if key in elsewhere
                else None,
            )
            for key in keys
        ]
        if chosen:
            container.add_item(discord.ui.TextDisplay("Choose the website the buttons use:"))
        container.add_item(
            discord.ui.ActionRow(_Choice("Search another website", options, on_website))
        )
    if result:
        tracked_here = any(
            copy.here and (copy.website_key, copy.url_name) == (chosen, str(result["url_name"]))
            for copy in tracked
        )
        action = "Subscribe" if tracked_here else "Track and Subscribe"
        container.add_item(
            SeriesActionRow(
                website_key=str(chosen),
                url_name=str(result["url_name"]),
                series_url=result.get("url"),
                title=result.get("title"),
                show_info_button=True,
                show_bookmark_button=True,
                subscribe_label=f"{action} on {_website_name(str(chosen), websites)}",
            )
        )
    if other_series:
        options = [_series_option(item) for item in other_series]
        container.add_item(
            discord.ui.ActionRow(_Choice("Not the right series?", options, on_series))
        )
    if not result:
        button = discord.ui.Button(label="Search by title instead", emoji="🔎")
        button.callback = on_search_websites  # type: ignore[method-assign]
        container.add_item(discord.ui.ActionRow(button))

    view = BaseLayoutView(invoker_id=invoker_id)
    view.add_item(container)
    return view
