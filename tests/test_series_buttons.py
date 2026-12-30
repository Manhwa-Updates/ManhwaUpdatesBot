from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import discord
import pytest

from manhwa_bot.cogs.catalog import CatalogCog
from manhwa_bot.cogs.tracking import TrackingCog
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.db.subscriptions import SubscriptionStore
from manhwa_bot.db.tracked import TrackedStore
from manhwa_bot.ui.components.series_info import SeriesActionRow

URL = "https://asura.example/solo"


def _interaction(
    pool: Any, cog: Any, *, manage_roles: bool = False, dm: bool = False, roles: Any = ()
) -> Any:
    member = create_autospec(discord.Member, instance=True)
    member.id = 5
    member.roles = [SimpleNamespace(id=role) for role in roles]
    member.guild_permissions = discord.Permissions(manage_roles=manage_roles)
    done = False

    async def answer(*_: Any, **__: Any) -> None:
        nonlocal done
        done = True

    return SimpleNamespace(
        user=member,
        guild=None if dm else SimpleNamespace(id=1),
        guild_id=None if dm else 1,
        client=SimpleNamespace(db=pool, get_cog=lambda _: cog),
        response=SimpleNamespace(
            send_message=AsyncMock(side_effect=answer),
            defer=AsyncMock(side_effect=answer),
            is_done=lambda: done,
        ),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def _press(interaction: Any, label: str) -> None:
    row = SeriesActionRow(
        website_key="asura", url_name="solo", series_url=URL, show_info_button=True
    )
    await next(item for item in row.children if item.label == label).callback(interaction)


def _with_db(tmp_path: Any, run: Any) -> None:
    async def main() -> None:
        pool = await DbPool.open(str(tmp_path / "test.db"))
        try:
            await apply_pending(pool)
            await run(pool)
        finally:
            await pool.close()

    asyncio.run(main())


def test_more_info_shows_the_details_of_that_website() -> None:
    cog = create_autospec(CatalogCog, instance=True)
    interaction = _interaction(None, cog)
    asyncio.run(_press(interaction, "More Info"))
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    cog.show_info.assert_awaited_once_with(interaction, "asura", URL)


@pytest.mark.parametrize(
    ("tracked", "access"),
    [(True, {"manage_roles": True}), (True, {"roles": [77]}), (False, {"manage_roles": True})],
)
def test_managers_track_and_subscribe_in_one_go(tmp_path: Any, tracked: bool, access: Any) -> None:
    async def run(pool: DbPool) -> None:
        await GuildSettingsStore(pool).set_bot_manager_role(1, 77)
        store = TrackedStore(pool)
        cog = create_autospec(TrackingCog, instance=True)

        async def track(*_: Any) -> tuple[str, str] | None:
            if not tracked:
                return None
            await store.upsert_series("asura", "solo-2", URL, "Solo")
            await store.add_to_guild(1, "asura", "solo-2")
            return "asura", "solo-2"

        cog.track_series.side_effect = track
        interaction = _interaction(pool, cog, **access)
        await _press(interaction, "Track and Subscribe")
        cog.track_series.assert_awaited_once_with(interaction, "asura", URL)
        subscribed = await SubscriptionStore(pool).is_subscribed(5, 1, "asura", "solo-2")
        assert subscribed is tracked
        assert interaction.followup.send.await_count == int(tracked)

    _with_db(tmp_path, run)


def test_other_members_subscribe_but_cannot_track(tmp_path: Any) -> None:
    async def run(pool: DbPool) -> None:
        store, cog = TrackedStore(pool), create_autospec(TrackingCog, instance=True)
        interaction = _interaction(pool, cog)
        await _press(interaction, "Track and Subscribe")
        assert "isn't tracked" in interaction.response.send_message.await_args.args[0]

        await store.upsert_series("asura", "solo", URL, "Solo")
        await store.add_to_guild(1, "asura", "solo")
        await _press(_interaction(pool, cog), "Track and Subscribe")
        assert await SubscriptionStore(pool).is_subscribed(5, 1, "asura", "solo")
        cog.track_series.assert_not_called()

    _with_db(tmp_path, run)


def test_anyone_can_track_in_dms(tmp_path: Any) -> None:
    async def run(pool: DbPool) -> None:
        store, cog = TrackedStore(pool), create_autospec(TrackingCog, instance=True)
        await store.upsert_series("asura", "solo", URL, "Solo")
        await store.add_to_guild(2, "asura", "solo")

        async def track(*_: Any) -> tuple[str, str]:
            await store.add_to_dm(5, "asura", "solo")
            return "asura", "solo"

        cog.track_series.side_effect = track
        for _ in range(2):  # The second press finds it already tracked.
            await _press(_interaction(pool, cog, dm=True), "Track and Subscribe")
        cog.track_series.assert_awaited_once()
        assert await SubscriptionStore(pool).is_subscribed(5, 0, "asura", "solo")

    _with_db(tmp_path, run)


def test_tracked_series_say_whether_this_server_tracks_them(tmp_path: Any) -> None:
    async def run(pool: DbPool) -> None:
        store = TrackedStore(pool)
        for key in ("asura", "comix", "unused"):
            await store.upsert_series(key, "solo", URL, "Solo")
        await store.add_to_guild(1, "asura", "solo")
        await store.add_to_guild(2, "asura", "solo")
        await store.add_to_guild(2, "comix", "solo")

        async def here(guild_id: int | None) -> dict[str, bool]:
            rows = await store.list_all_tracked(guild_id, 5)
            return {row.website_key: tracked for row, tracked in rows}

        assert await here(1) == {"asura": True, "comix": False}
        assert await here(None) == {"asura": False, "comix": False}

        # What a reader tracks in DMs counts in their own DMs only.
        await store.add_to_dm(5, "unused", "solo")
        await store.add_to_dm(6, "comix", "solo")
        assert await here(None) == {"asura": False, "comix": False, "unused": True}
        assert await here(1) == {"asura": True, "comix": False}

    _with_db(tmp_path, run)
