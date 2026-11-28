"""Private Discord view of pending releases from the user's subscriptions."""

from __future__ import annotations

import asyncio
from functools import partial

import discord

from ...crawler.chapter import Chapter
from ...db.bookmarks import BookmarkStore
from ...db.release_inbox import InboxRelease, InboxSeries, ReleaseInboxStore
from .base import BaseLayoutView, _clean_media_url, safe_truncate
from .notification_buttons import (
    _expected_next_chapter,
    _locate_chapter,
    _resolve_chapter_list,
    mark_chapter_read,
)
from .nsfw import should_spoiler

_CHAPTERS_PER_CARD = 4
_SERIES_LIMITS = {"1": 1, "2": 2, "3": 3, "all": None}
# Discord allows 40 components. The header, size picker and navigation use 6.
_CARD_COMPONENT_BUDGET = 34
_CARD_TEXT_LIMIT = 900
_CARD_ACCENT = discord.Colour(0x27A993)


def _chapter_name(release: InboxRelease) -> str:
    return release.chapter.name if release.chapter.name != "?" else "Chapter name unavailable"


def _link(label: str, url: str, *, label_limit: int = 70) -> str:
    label = discord.utils.escape_markdown(discord.utils.escape_mentions(label), as_needed=True)
    label = safe_truncate(label, label_limit)
    if (
        url.startswith(("https://", "http://"))
        and len(url) <= 300
        and not any(char.isspace() or char in "<>" for char in url)
    ):
        return f"[{label}](<{url}>)"
    return label


def _text_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


class ReleaseInboxView(BaseLayoutView):
    def __init__(
        self,
        interaction: discord.Interaction,
        store: ReleaseInboxStore,
        *,
        bookmarks: BookmarkStore,
        client: object,
        opted_out: bool,
        spoiler_mode: str = "always",
        channel_is_nsfw: bool = False,
    ) -> None:
        super().__init__(invoker_id=interaction.user.id, timeout=300)
        self._origin = interaction
        self._store = store
        self._bookmarks = bookmarks
        self._client = client
        self._user_id = interaction.user.id
        self._opted_out = opted_out
        self._spoiler_mode = spoiler_mode
        self._channel_is_nsfw = channel_is_nsfw
        self._selected: dict[tuple[str, str], int] = {}
        self._chapter_pages: dict[tuple[str, str], int] = {}
        self._chapter_lists: dict[tuple[str, str], list[Chapter]] = {}
        guild = getattr(interaction, "guild", None)
        emoji = discord.utils.get(getattr(guild, "emojis", ()), name="inbox_next_read")
        self._next_marker = (
            str(emoji) if emoji is not None and getattr(emoji, "available", True) else "▶️"
        )
        self._series_limit = "all"
        self._page = 0
        self._pages: list[list[InboxSeries]] | None = None
        self._render_lock = asyncio.Lock()

    async def refresh(self, *, page_delta: int | None = 0, series_limit: str | None = None) -> None:
        async with self._render_lock:
            if series_limit is not None and series_limit in _SERIES_LIMITS:
                self._series_limit = series_limit
                page_delta = None
            if page_delta is None or self._pages is None:
                self._page = 0
                self._chapter_pages.clear()
                self._pages = await self._build_pages()
            elif self._pages:
                self._page = min(len(self._pages) - 1, max(0, self._page + page_delta))
            page_series = self._pages[self._page] if self._pages else ()
            cards = [
                card
                for card in await asyncio.gather(
                    *(self._load_card(series) for series in page_series)
                )
                if card is not None
            ]
            has_next = self._page + 1 < len(self._pages)
            has_previous = self._page > 0
            self.clear_items()
            header = "## 📚 Release inbox"
            if has_previous or has_next:
                header += f"\n-# Page {self._page + 1}"
            if not cards:
                header += (
                    "\nNo releases left on this page."
                    if has_previous or has_next
                    else "\nYou're all caught up."
                )
            self.add_item(discord.ui.TextDisplay(header))
            picker = discord.ui.Select(
                placeholder="Series per page",
                options=[
                    discord.SelectOption(
                        label="All that fit" if maximum is None else f"{maximum} series per page",
                        value=value,
                        default=value == self._series_limit,
                    )
                    for value, maximum in _SERIES_LIMITS.items()
                ],
            )
            picker.callback = self._choose_series_limit
            self.add_item(discord.ui.ActionRow(picker))
            for card in cards:
                self.add_item(card)

            previous = discord.ui.Button(label="Previous", disabled=not has_previous)
            previous.callback = partial(self._navigate, delta=-1)
            next_page = discord.ui.Button(label="Next", disabled=not has_next)
            next_page.callback = partial(self._navigate, delta=1)
            self.add_item(discord.ui.ActionRow(previous, next_page))
            try:
                self.bind_message(
                    await self._origin.edit_original_response(
                        view=self, allowed_mentions=discord.AllowedMentions.none()
                    )
                )
            except discord.NotFound:
                # A bookmark confirmation can outlive the original inbox response.
                self.stop()

    async def _build_pages(self) -> list[list[InboxSeries]]:
        series = await self._store.list_pending_series(self._user_id, opted_out=self._opted_out)
        maximum = _SERIES_LIMITS[self._series_limit]
        pages: list[list[InboxSeries]] = []
        page: list[InboxSeries] = []
        components = 0
        for series_info in series:
            # Reserve the cover, title, actions and, for multi-chapter cards, the picker.
            card_components = 8 if series_info.chapter_count == 1 else 10
            if len(page) == maximum or components + card_components > _CARD_COMPONENT_BUDGET:
                pages.append(page)
                page = []
                components = 0
            page.append(series_info)
            components += card_components
        if page:
            pages.append(page)
        return pages

    async def _load_card(self, series: InboxSeries) -> discord.ui.Container | None:
        page = self._chapter_pages.get(series.key, 0)
        limit = 1 if series.chapter_count == 1 else _CHAPTERS_PER_CARD + 1
        while True:
            releases = await self._store.list_pending(
                self._user_id,
                opted_out=self._opted_out,
                before_id=series.newest_event_id + 1,
                series=series.key,
                limit=limit,
                offset=page * _CHAPTERS_PER_CARD,
            )
            if releases or not page:
                break
            page -= 1
        self._chapter_pages[series.key] = page
        if not releases:
            return None
        website_key, url_name = series.key
        bookmark = await self._bookmarks.get_bookmark(self._user_id, website_key, url_name)
        if series.key not in self._chapter_lists:
            self._chapter_lists[series.key] = await _resolve_chapter_list(
                client=self._client,
                tracked=None,
                website_key=website_key,
                url_name=url_name,
                catalog_url=releases[0].series_url,
            )
        chapters = self._chapter_lists[series.key]
        last_read = bookmark.last_read_chapter if bookmark else None
        if bookmark is not None and bookmark.last_read_index is not None and not last_read:
            _, saved_chapter = _locate_chapter(chapters, bookmark.last_read_index)
            last_read = saved_chapter.name if saved_chapter else "Unknown"
        _, next_chapter = _expected_next_chapter(chapters, bookmark)
        visible = releases[:_CHAPTERS_PER_CARD]
        next_release = None
        if (
            next_chapter is not None
            and next_chapter.index is not None
            and not any(release.chapter.index == next_chapter.index for release in visible)
            and series.chapter_count > 1
        ):
            matches = await self._store.list_pending(
                self._user_id,
                opted_out=self._opted_out,
                before_id=series.newest_event_id + 1,
                series=series.key,
                chapter_index=next_chapter.index,
                limit=1,
            )
            next_release = matches[0] if matches else None
        return self._series_card(
            series.key,
            visible,
            has_older=len(releases) > _CHAPTERS_PER_CARD,
            has_newer=page > 0,
            last_read=last_read,
            next_chapter=next_chapter,
            next_release=next_release,
            positions={chapter.index: position for position, chapter in enumerate(chapters)},
        )

    def _series_card(
        self,
        key: tuple[str, str],
        releases: list[InboxRelease],
        *,
        has_older: bool,
        has_newer: bool,
        last_read: str | None,
        next_chapter: Chapter | None,
        next_release: InboxRelease | None,
        positions: dict[int | None, int],
    ) -> discord.ui.Container:
        latest = releases[0]
        source = _link(
            latest.website_key.replace("_", " ").replace("-", " ").title(), "", label_limit=30
        )
        count = "1 new chapter" if len(releases) == 1 else f"{len(releases)} new chapters"
        if has_older or has_newer:
            count = "New chapters"
        title = _link(latest.series_title, "")
        title_link = _link(latest.series_title, latest.series_url)
        progress = _link(last_read or "None yet", "", label_limit=50)
        subtitle = f"\n-# {source} · {count}\n-# Last read: {progress}"
        heading = f"### {title}{subtitle}"
        chapter_lines = []
        chapter_links = []
        line_releases = []
        visible_reading_order = sorted(
            releases,
            key=lambda release: (
                release.chapter.index if release.chapter.index is not None else release.event_id
            ),
        )
        rows = [(release.chapter, release) for release in visible_reading_order]
        if next_chapter is not None and not any(
            chapter.index == next_chapter.index for chapter, _ in rows
        ):
            rows.insert(0, (next_chapter, next_release))
        prior_position = None
        for chapter, release in rows:
            position = positions.get(chapter.index)
            if (
                prior_position is not None
                and position is not None
                and position > prior_position + 1
            ):
                chapter_lines.append("…")
                chapter_links.append("…")
                line_releases.append(None)
            prior_position = position
            is_next = next_chapter is not None and chapter.index == next_chapter.index
            marker = self._next_marker if is_next else "•"
            badge = " · Now free" if release is not None and release.premium_freed else ""
            if chapter.is_premium:
                badge = " · Paid chapter"
            if is_next:
                badge += " · Next to read"
            name = chapter.name if chapter.name != "?" else "Chapter name unavailable"
            chapter_lines.append(f"{marker} {_link(name, '', label_limit=48)}{badge}")
            chapter_links.append(f"{marker} {_link(name, chapter.url, label_limit=48)}{badge}")
            line_releases.append(release)
        remaining = _CARD_TEXT_LIMIT - _text_length(heading + "\n\n" + "\n".join(chapter_lines))
        linked_ids = set()
        for index, release in enumerate(line_releases):
            extra = _text_length(chapter_links[index]) - _text_length(chapter_lines[index])
            if 0 < extra <= remaining:
                chapter_lines[index] = chapter_links[index]
                remaining -= extra
                if release is not None:
                    linked_ids.add(release.event_id)
        if _text_length(title_link) - _text_length(title) <= remaining:
            heading = f"### {title_link}{subtitle}"
        summary = discord.ui.TextDisplay(heading + "\n\n" + "\n".join(chapter_lines))
        cover = next(
            (url for release in releases if (url := _clean_media_url(release.cover_url))), None
        )
        card = discord.ui.Container(accent_colour=_CARD_ACCENT)
        if cover:
            card.add_item(
                discord.ui.Section(
                    summary,
                    accessory=discord.ui.Thumbnail(
                        cover,
                        description=safe_truncate(f"Cover of {latest.series_title}", 256),
                        spoiler=should_spoiler(
                            any(release.is_nsfw for release in releases),
                            mode=self._spoiler_mode,
                            channel_is_nsfw=self._channel_is_nsfw,
                        ),
                    ),
                )
            )
        else:
            card.add_item(summary)

        choices = ([next_release] if next_release is not None else []) + visible_reading_order
        preferred = next(
            (
                release
                for release in choices
                if next_chapter is not None and release.chapter.index == next_chapter.index
            ),
            visible_reading_order[0],
        )
        selected = next(
            (release for release in choices if release.event_id == self._selected.get(key)),
            preferred,
        )
        if len(choices) > 1 or has_older or has_newer:
            options = [
                discord.SelectOption(
                    label=safe_truncate(_chapter_name(release), 100),
                    value=str(release.event_id),
                    default=release == selected,
                )
                for release in choices
            ]
            if has_newer:
                options.insert(0, discord.SelectOption(label="Show newer chapters", value="newer"))
            if has_older:
                options.append(discord.SelectOption(label="Show older chapters", value="older"))
            picker = discord.ui.Select(
                placeholder="Choose a chapter",
                options=options,
            )
            picker.callback = partial(self._choose_chapter, key=key, releases=choices)
            card.add_item(discord.ui.ActionRow(picker))

        mark_read = discord.ui.Button(
            label="Mark Read",
            style=discord.ButtonStyle.success,
            disabled=selected.chapter.index is None or selected.chapter.index < 0,
        )
        mark_read.callback = partial(self._mark_read, release=selected)
        dismiss = discord.ui.Button(label="Dismiss", style=discord.ButtonStyle.secondary)
        dismiss.callback = partial(self._dismiss, event_id=selected.event_id)
        actions = discord.ui.ActionRow(mark_read, dismiss)
        url = _clean_media_url(selected.chapter.url)
        if (
            selected.event_id not in linked_ids
            and url
            and url.startswith(("https://", "http://"))
            and len(url) <= 512
        ):
            actions.add_item(discord.ui.Button(label="Open Chapter", url=url))
        card.add_item(actions)
        return card

    async def _choose_series_limit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        values = (interaction.data or {}).get("values", [])
        if values and values[0] in _SERIES_LIMITS:
            await self.refresh(series_limit=values[0])

    async def _choose_chapter(
        self,
        interaction: discord.Interaction,
        *,
        key: tuple[str, str],
        releases: list[InboxRelease],
    ) -> None:
        await interaction.response.defer()
        values = (interaction.data or {}).get("values", [])
        if values:
            choice = values[0]
            if choice in ("older", "newer"):
                step = 1 if choice == "older" else -1
                self._chapter_pages[key] = max(0, self._chapter_pages.get(key, 0) + step)
            else:
                for release in releases:
                    if str(release.event_id) == choice:
                        self._selected[key] = release.event_id
                        break
        await self.refresh()

    async def _navigate(self, interaction: discord.Interaction, *, delta: int) -> None:
        await interaction.response.defer()
        await self.refresh(page_delta=delta)

    async def _dismiss(self, interaction: discord.Interaction, *, event_id: int) -> None:
        await interaction.response.defer()
        await self._store.dismiss(self._user_id, event_id, opted_out=self._opted_out)
        await self.refresh()

    async def _mark_read(self, interaction: discord.Interaction, *, release: InboxRelease) -> None:
        chapter_index = release.chapter.index
        if (
            chapter_index is None
            or chapter_index < 0
            or not await self._store.is_pending(
                self._user_id, release.event_id, opted_out=self._opted_out
            )
        ):
            await interaction.response.defer()
            await self.refresh()
            return
        await mark_chapter_read(
            interaction,
            website_key=release.website_key,
            url_name=release.url_name,
            chapter_index=chapter_index,
            only_advance=True,
            fallback_chapter=release.chapter,
            after_mark_read=self.refresh,
        )
