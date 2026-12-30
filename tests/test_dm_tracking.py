"""Tracking in DMs works like tracking in a server, stored as a personal subscription."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from manhwa_bot import autocomplete
from manhwa_bot.cogs.settings import SettingsCog
from manhwa_bot.cogs.subscriptions import SubscriptionsCog
from manhwa_bot.cogs.tracking import TrackingCog
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.ui.components.help import build_help_view
from manhwa_bot.ui.components.tracking import build_subscribe_success_view

USER = 200
SERIES = ("asura", "solo")
URL = "https://example.test/solo"


def _text(view) -> str:
    return "\n".join(
        item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)
    )


def _dm(bot=None, user_id: int = USER) -> SimpleNamespace:
    return SimpleNamespace(
        client=bot,
        guild=None,
        guild_id=None,
        user=SimpleNamespace(id=user_id),
        response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


def _reply(interaction) -> str:
    return _text(interaction.followup.send.await_args.kwargs["view"])


@asynccontextmanager
async def _tracking(tmp_path):
    pool = await DbPool.open(str(tmp_path / "test.db"))
    await apply_pending(pool)
    crawler = SimpleNamespace(
        connected=True,
        request=AsyncMock(return_value={"chapters": []}),
        request_with_progress=AsyncMock(
            return_value={
                "website_key": SERIES[0],
                "url_name": SERIES[1],
                "series_url": URL,
                "tracked": True,
                "series": {
                    "title": "Solo",
                    "latest_chapters": [{"index": 1, "name": "Chapter 1", "url": f"{URL}/1"}],
                },
            }
        ),
    )
    bot = SimpleNamespace(db=pool, crawler=crawler, cover_relay=None)
    try:
        yield TrackingCog(bot), SubscriptionsCog(bot), bot
    finally:
        await pool.close()


async def _track(cog, bot, user_id: int = USER) -> SimpleNamespace:
    interaction = _dm(bot, user_id)
    await TrackingCog.track_new.callback(cog, interaction, f"{SERIES[0]}|{URL}")
    return interaction


def _untracks(bot) -> int:
    calls = bot.crawler.request_with_progress.await_args_list
    return sum(call.args[0] == "untrack_series" for call in calls)


def test_track_is_available_in_dms() -> None:
    assert TrackingCog.track.guild_only is False


@pytest.mark.parametrize("group", [TrackingCog.track, SubscriptionsCog.subscribe])
def test_tracking_and_subscribing_are_free(group) -> None:
    assert [command.name for command in group.commands if command.checks] == []


def test_track_new_list_and_remove_in_dms(tmp_path) -> None:
    async def run() -> None:
        async with _tracking(tmp_path) as (cog, subs, bot):
            interaction = await _track(cog, bot)
            shown = _text(interaction.edit_original_response.await_args.kwargs["view"])
            assert "Tracking Successful" in shown
            assert await subs._subs.is_subscribed(USER, 0, *SERIES)
            assert await subs._subs.list_subscribers_for_series(*SERIES) == [USER]

            listing = _dm(bot)
            await TrackingCog.track_list.callback(cog, listing)
            assert "Solo" in _reply(listing) and "Chapter 1" in _reply(listing)

            # Another reader's DMs stay separate.
            other = _dm(bot, 999)
            await TrackingCog.track_list.callback(cog, other)
            assert "You are not tracking any manga." in _reply(other)

            choices = await autocomplete.tracked_manga_in_guild(_dm(bot), "")
            assert len(choices) == 1

            removal = _dm(bot)
            await TrackingCog.track_remove.callback(cog, removal, choices[0].value)
            assert "Track removed" in _reply(removal)
            assert not await subs._subs.is_subscribed(USER, 0, *SERIES)
            assert _untracks(bot) == 1

    asyncio.run(run())


def test_track_remove_in_dms_rejects_an_untracked_series(tmp_path) -> None:
    async def run() -> None:
        async with _tracking(tmp_path) as (cog, _subs, bot):
            await _track(cog, bot, user_id=999)
            interaction = _dm(bot)
            await TrackingCog.track_remove.callback(cog, interaction, ":".join(SERIES))
            assert "not tracking that series" in _reply(interaction)
            assert _untracks(bot) == 0

    asyncio.run(run())


def test_series_is_kept_while_anyone_still_tracks_it(tmp_path) -> None:
    async def run() -> None:
        async with _tracking(tmp_path) as (cog, _subs, bot):
            await _track(cog, bot)
            await cog._tracked.add_to_guild(100, *SERIES)

            # The last server leaves, but a reader still tracks it in DMs.
            server = _dm(bot)
            server.guild_id, server.guild = 100, SimpleNamespace(id=100)
            await TrackingCog.track_remove.callback(cog, server, ":".join(SERIES))
            assert _untracks(bot) == 0
            assert await cog._tracked.find(*SERIES) is not None

            # The reader leaves, but a server tracks it again.
            await cog._tracked.add_to_guild(100, *SERIES)
            await TrackingCog.track_remove.callback(cog, _dm(bot), ":".join(SERIES))
            assert _untracks(bot) == 0
            assert await cog._tracked.find_in_guild(100, *SERIES) is not None

    asyncio.run(run())


def test_track_update_in_dms_explains_there_are_no_roles(tmp_path) -> None:
    async def run() -> None:
        async with _tracking(tmp_path) as (cog, _subs, bot):
            await _track(cog, bot)
            interaction = _dm(bot)
            await TrackingCog.track_update.callback(cog, interaction, ":".join(SERIES))
            assert "no roles to ping in DMs" in _reply(interaction)

    asyncio.run(run())


def test_subscribe_new_in_dms_points_to_track_new(tmp_path) -> None:
    async def run() -> None:
        async with _tracking(tmp_path) as (_cog, subs, bot):
            interaction = _dm(bot)
            await SubscriptionsCog.subscribe_new.callback(subs, interaction, ":".join(SERIES))
            assert "/track new" in _reply(interaction)

    asyncio.run(run())


def test_dm_settings_are_free(tmp_path) -> None:
    """Everyone gets DM alerts, so everyone needs the switch that turns them off."""

    async def run() -> None:
        async with _tracking(tmp_path) as (_cog, _subs, bot):
            bot.premium = SimpleNamespace(is_premium=AsyncMock(return_value=(False, None)))
            interaction = _dm(bot)
            await SettingsCog(bot).settings.callback(SettingsCog(bot), interaction)
            view = interaction.response.send_message.await_args.kwargs["view"]
            assert "DM notifications" in _text(view)

    asyncio.run(run())


def test_subscribing_is_explained_as_dm_alerts() -> None:
    subscribe = SubscriptionsCog.subscribe
    new = next(command for command in subscribe.commands if command.name == "new")
    assert "DM" in subscribe.description and "DM" in new.description

    help_text = _text(build_help_view(bot=None))
    line = next(line for line in help_text.splitlines() if "/subscribe new" in line)
    assert "DM" in line

    confirmation = build_subscribe_success_view(
        title="Solo",
        series_url=URL,
        ping_role=None,
        notif_channel=None,
        cover_url=None,
        is_dm=False,
    )
    assert "DM" in _text(confirmation)
