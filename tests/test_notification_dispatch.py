"""UpdatesCog.dispatch fan-out tests with real DB stores + mocked Discord I/O."""

from __future__ import annotations

import asyncio
import tempfile
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from manhwa_bot.cogs.updates import UpdatesCog
from manhwa_bot.config import (
    AppConfig,
    BotConfig,
    CrawlerConfig,
    DbConfig,
    DiscordPremiumConfig,
    NotificationsConfig,
    PatreonPremiumConfig,
    PremiumConfig,
    SupportedWebsitesCacheConfig,
)
from manhwa_bot.db.bookmarks import BookmarkStore
from manhwa_bot.db.dm_settings import DmSettingsStore
from manhwa_bot.db.guild_settings import GuildSettings, GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.db.subscriptions import SubscriptionStore
from manhwa_bot.db.tracked import TrackedStore
from manhwa_bot.notification_cover_relay import CoverAttachmentAsset, NotificationCoverRelay
from manhwa_bot.ui.components.notifications import build_chapter_update_view


def _build_config(*, respect_paid_chapter: bool = True) -> AppConfig:
    return AppConfig(
        bot=BotConfig(
            owner_ids=(),
            log_level="INFO",
            logger_levels=(("discord", "WARNING"),),
            dev_guild_id=0,
            command_prefix="?",
        ),
        crawler=CrawlerConfig(
            ws_url="ws://unused",
            http_base_url="http://unused",
            request_timeout_seconds=5.0,
            reconnect_initial_delay_seconds=0.1,
            reconnect_max_delay_seconds=1.0,
            reconnect_jitter_seconds=0.0,
            consumer_key="test",
            api_key="test",
        ),
        db=DbConfig(path=":memory:"),
        premium=PremiumConfig(
            enabled=False,
            owner_bypass=True,
            log_decisions=False,
            discord=DiscordPremiumConfig(
                enabled=False, user_sku_ids=(), guild_sku_ids=(), upgrade_url=""
            ),
            patreon=PatreonPremiumConfig(
                enabled=False,
                campaign_id=0,
                poll_interval_seconds=600,
                freshness_seconds=1800,
                required_tier_ids=(),
                pledge_url="",
                access_token="",
            ),
        ),
        notifications=NotificationsConfig(
            fanout_concurrency=8,
            dm_fanout_concurrency=4,
            respect_paid_chapter_setting=respect_paid_chapter,
        ),
        supported_websites_cache=SupportedWebsitesCacheConfig(ttl_seconds=3600),
        discord_bot_token="test",
    )


@dataclass
class _BotStub:
    db: DbPool
    config: AppConfig
    cover_relay: NotificationCoverRelay
    crawler: object  # unused in dispatch path
    get_channel: MagicMock
    fetch_channel: AsyncMock
    fetch_user: AsyncMock
    premium: object  # PremiumService-like; .is_premium(...) -> (bool, str | None)


def _payload(*, website_key: str = "comick", url_name: str = "demo", premium: bool = False) -> dict:
    return {
        "id": 1,
        "website_key": website_key,
        "url_name": url_name,
        "chapter_index": 1,
        "payload": {
            "event": "new_chapter",
            "website_key": website_key,
            "url_name": url_name,
            "series_title": "Demo",
            "series_url": f"https://example.com/{url_name}",
            "chapter": {
                "index": 1,
                "name": "Chapter 1",
                "url": f"https://example.com/{url_name}/1",
                "is_premium": premium,
            },
        },
        "created_at": "2026-04-26T00:00:00+00:00",
    }


def _freed_payload(*, website_key: str = "comick", url_name: str = "demo") -> dict:
    """A chapter that lost its premium status (premium_freed marker set)."""
    return {
        "id": 3,
        "website_key": website_key,
        "url_name": url_name,
        "chapter_index": 1,
        "payload": {
            "event": "new_chapter",
            "premium_freed": True,
            "website_key": website_key,
            "url_name": url_name,
            "series_title": "Demo",
            "series_url": f"https://example.com/{url_name}",
            "chapter": {
                "index": 1,
                "name": "Chapter 1",
                "url": f"https://example.com/{url_name}/1",
                "is_premium": False,
            },
        },
        "created_at": "2026-04-26T00:00:00+00:00",
    }


def _status_payload(*, terminal: bool = False) -> dict:
    return {
        "id": 2,
        "website_key": "comick",
        "url_name": "demo",
        "chapter_index": None,
        "payload": {
            "event": "status_change",
            "website_key": "comick",
            "url_name": "demo",
            "series_title": "Demo",
            "series_url": "https://example.com/demo",
            "old_status": "Ongoing",
            "new_status": "Completed" if terminal else "Hiatus",
            "terminal": terminal,
        },
        "created_at": "2026-04-26T00:00:00+00:00",
    }


async def _setup() -> tuple[_BotStub, UpdatesCog, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    pool = await DbPool.open(str(Path(tmp.name) / "bot.db"))
    await apply_pending(pool)
    config = _build_config()
    bot = _BotStub(
        db=pool,
        config=config,
        cover_relay=NotificationCoverRelay(config.notifications),
        crawler=SimpleNamespace(),
        get_channel=MagicMock(),
        fetch_channel=AsyncMock(return_value=None),
        fetch_user=AsyncMock(),
        premium=SimpleNamespace(is_premium=AsyncMock(return_value=(True, "disabled"))),
    )
    cog = UpdatesCog(bot)  # type: ignore[arg-type]
    return bot, cog, tmp


def test_notification_consumer_shares_command_cover_cache():
    async def run():
        bot, cog, tmp = await _setup()
        try:
            assert cog._cover_relay is bot.cover_relay
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


async def _seed_tracked(
    pool: DbPool,
    *,
    guild_ids: list[int],
    website_key: str = "comick",
    url_name: str = "demo",
    ping_role_id: int | None = None,
    cover_url: str | None = None,
) -> None:
    tracked = TrackedStore(pool)
    await tracked.upsert_series(
        website_key, url_name, "https://example.com/demo", "Demo", cover_url, None
    )
    for gid in guild_ids:
        await tracked.add_to_guild(gid, website_key, url_name, ping_role_id=ping_role_id)


def _make_channel() -> MagicMock:
    """Returns a MagicMock that satisfies isinstance(..., discord.abc.Messageable)."""
    channel = MagicMock(spec=discord.TextChannel)
    channel.send = AsyncMock()
    return channel


def _media_gallery_urls(view: discord.ui.LayoutView) -> list[str]:
    urls: list[str] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.MediaGallery):
            urls.extend(gallery_item.media.url for gallery_item in item.items)
    return urls


def _media_gallery_spoilers(view: discord.ui.LayoutView) -> list[bool]:
    spoilers: list[bool] = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.MediaGallery):
            spoilers.extend(gallery_item.spoiler for gallery_item in item.items)
    return spoilers


def _top_level_text(view: discord.ui.LayoutView) -> list[str]:
    return [item.content for item in view.children if isinstance(item, discord.ui.TextDisplay)]


def _all_text(view: discord.ui.LayoutView) -> str:
    return "\n".join(
        item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay)
    )


def _button_custom_ids(view: discord.ui.LayoutView) -> list[str]:
    return [
        item.custom_id
        for item in view.walk_children()
        if isinstance(item, discord.ui.Button) and item.custom_id
    ]


def test_dispatch_persists_compact_context_for_long_comix_slug() -> None:
    slug = "the-final-boss-prince-is-somehow-obsessed-with-the-chubby-villainess-reincarnated-me"

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1], website_key="comix", url_name=slug)
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)
            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload(website_key="comix", url_name=slug))

            sent_view = channel.send.await_args.kwargs["view"]
            custom_ids = _button_custom_ids(sent_view)
            assert len(custom_ids) == 4
            assert all(custom_id.startswith("mu:u:") for custom_id in custom_ids)
            row = await bot.db.fetchone("SELECT * FROM notification_action_contexts")
            assert row is not None
            assert row["website_key"] == "comix"
            assert row["url_name"] == slug
            assert row["chapter_index"] == 1
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_dispatch_resolves_human_scanlator_name_from_website_cache() -> None:
    class _Cache:
        async def get_or_set(self, _key, loader, _ttl):
            return await loader()

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1], website_key="comix")
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)
            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None
            bot.websites_cache = _Cache()  # type: ignore[attr-defined]
            bot.crawler = SimpleNamespace(
                request=AsyncMock(return_value={"websites": [{"key": "comix", "name": "Comix"}]})
            )
            record = _payload(website_key="comix")
            record["payload"]["source"] = "main"

            await cog.dispatch(record)

            sent_view = channel.send.await_args.kwargs["view"]
            assert "-# Scanlator: Comix • via main check" in _all_text(sent_view)
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_three_guilds_one_missing_channel_skipped() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1, 2, 3])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_notifications_channel(2, 200)
            # guild 3: no notification channel set

            channels = {100: _make_channel(), 200: _make_channel()}
            bot.get_channel.side_effect = lambda cid: channels.get(cid)

            await cog.dispatch(_payload())

            assert channels[100].send.await_count == 1
            assert channels[200].send.await_count == 1
            # No channel resolved for guild 3 → no extra sends.
            assert sum(c.send.await_count for c in channels.values()) == 2
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_dispatch_fetches_a_configured_channel_missing_from_cache() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)
            channel = _make_channel()
            bot.get_channel.return_value = None
            bot.fetch_channel.return_value = channel

            await cog.dispatch(_payload())

            bot.fetch_channel.assert_awaited_once_with(100)
            assert channel.send.await_count == 1
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_dispatch_uses_tracked_cover_when_notification_payload_lacks_cover() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(
                bot.db,
                guild_ids=[1],
                cover_url="https://example.com/tracked-cover.jpg",
            )
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload())

            assert channel.send.await_count == 1
            sent_view = channel.send.await_args.kwargs["view"]
            assert _media_gallery_urls(sent_view) == ["https://example.com/tracked-cover.jpg"]
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_new_release_replaces_the_saved_cover() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            old, new = "https://example.com/old.jpg", "https://example.com/new.jpg"
            await _seed_tracked(bot.db, guild_ids=[], cover_url=old)
            tracked = TrackedStore(bot.db)

            async def after_release(saved: bool | None, **fields: object) -> tuple:
                await bot.db.execute(
                    "UPDATE tracked_series SET cover_url = ?, is_nsfw = ?", (old, saved)
                )
                record = _payload()
                record["payload"].update(fields)
                await cog.dispatch(record)
                series = await tracked.find("comick", "demo")
                return series.cover_url, series.is_nsfw

            assert await after_release(None, cover_url=new, is_nsfw=True) == (new, None)
            assert await after_release(False, cover_url=new, is_nsfw=True) == (new, True)
            assert await after_release(True, cover_url=new, is_nsfw=False) == (new, False)
            # Without a new rating, "safe" does not carry over to another image.
            assert await after_release(False, cover_url=new) == (new, None)
            assert await after_release(True, cover_url=new) == (new, True)
            # The same image keeps its rating, and a release without a cover changes nothing.
            assert await after_release(False, cover_url=old) == (old, False)
            assert await after_release(False) == (old, False)
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_comix_cover_is_prepared_once_and_uploaded_fresh_per_recipient() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            cover_url = "https://i.ibb.co/demo/cover.jpg"
            await _seed_tracked(
                bot.db,
                guild_ids=[1, 2],
                website_key="comix",
                cover_url=cover_url,
            )
            settings = GuildSettingsStore(bot.db)
            await settings.set_notifications_channel(1, 100)
            await settings.set_notifications_channel(2, 200)
            channels = {100: _make_channel(), 200: _make_channel()}
            bot.get_channel.side_effect = lambda channel_id: channels.get(channel_id)
            asset = CoverAttachmentAsset(b"cover", "comix-cover-deadbeef.jpg")
            cog._cover_relay = SimpleNamespace(
                prepare=AsyncMock(return_value=asset), close=AsyncMock()
            )

            await cog.dispatch(_payload(website_key="comix"))

            cog._cover_relay.prepare.assert_awaited_once_with(
                website_key="comix", cover_url=cover_url
            )
            first_kwargs = channels[100].send.await_args.kwargs
            second_kwargs = channels[200].send.await_args.kwargs
            assert first_kwargs["file"] is not second_kwargs["file"]
            assert _media_gallery_urls(first_kwargs["view"]) == [first_kwargs["file"].uri]
            assert _media_gallery_urls(second_kwargs["view"]) == [second_kwargs["file"].uri]
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_comix_status_cover_is_prepared_once_and_uploaded() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            cover_url = "https://i.ibb.co/demo/cover.jpg"
            await _seed_tracked(
                bot.db,
                guild_ids=[1],
                website_key="comix",
                cover_url=cover_url,
            )
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)
            channel = _make_channel()
            bot.get_channel.side_effect = lambda channel_id: channel if channel_id == 100 else None
            asset = CoverAttachmentAsset(b"cover", "comix-cover-deadbeef.jpg")
            cog._cover_relay = SimpleNamespace(
                prepare=AsyncMock(return_value=asset), close=AsyncMock()
            )
            record = _status_payload()
            record["payload"]["website_key"] = "comix"

            await cog.dispatch(record)

            cog._cover_relay.prepare.assert_awaited_once_with(
                website_key="comix", cover_url=cover_url
            )
            kwargs = channel.send.await_args.kwargs
            assert _media_gallery_urls(kwargs["view"]) == [kwargs["file"].uri]
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_attachment_http_failure_retries_recipient_with_remote_cover() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            cover_url = "https://i.ibb.co/demo/cover.jpg"
            await _seed_tracked(
                bot.db,
                guild_ids=[1],
                website_key="comix",
                cover_url=cover_url,
            )
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)
            channel = _make_channel()
            response = MagicMock(status=400, reason="Bad Request")
            channel.send.side_effect = [
                discord.HTTPException(response, "bad attachment"),
                None,
            ]
            bot.get_channel.side_effect = lambda channel_id: channel if channel_id == 100 else None
            cog._cover_relay = SimpleNamespace(
                prepare=AsyncMock(
                    return_value=CoverAttachmentAsset(b"cover", "comix-cover-deadbeef.jpg")
                ),
                close=AsyncMock(),
            )

            await cog.dispatch(_payload(website_key="comix"))

            assert channel.send.await_count == 2
            first_kwargs = channel.send.await_args_list[0].kwargs
            retry_kwargs = channel.send.await_args_list[1].kwargs
            assert first_kwargs["file"].uri.startswith("attachment://")
            assert "file" not in retry_kwargs
            assert _media_gallery_urls(retry_kwargs["view"]) == [cover_url]
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_premium_chapter_skipped_when_paid_disabled() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_paid_chapter_notifs(1, False)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload(premium=True))
            assert channel.send.await_count == 0
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_freed_chapter_delivered_to_paid_disabled_guild() -> None:
    """A premium->free transition reaches exactly the guilds that suppressed
    the premium version (paid_chapter_notifs OFF)."""

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_paid_chapter_notifs(1, False)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_freed_payload())
            assert channel.send.await_count == 1
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_freed_chapter_skipped_for_paid_enabled_guild() -> None:
    """Guilds with paid_chapter_notifs ON already got the premium version, so a
    freed transition must NOT double-notify them."""

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            # Default paid_chapter_notifs is True (premium already delivered).

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_freed_payload())
            assert channel.send.await_count == 0
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_per_scanlator_channel_overrides_default() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_scanlator_channel(1, "comick", 200)

            channels = {100: _make_channel(), 200: _make_channel()}
            bot.get_channel.side_effect = lambda cid: channels.get(cid)

            await cog.dispatch(_payload())
            assert channels[200].send.await_count == 1
            assert channels[100].send.await_count == 0
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_dm_forbidden_does_not_fail_dispatch() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await SubscriptionStore(bot.db).subscribe(42, 1, "comick", "demo")

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            user = MagicMock()
            user.send = AsyncMock(
                side_effect=discord.Forbidden(MagicMock(status=403), "DMs disabled")
            )
            bot.fetch_user.return_value = user

            await cog.dispatch(_payload())  # must not raise
            assert channel.send.await_count == 1
            assert user.send.await_count == 1
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_ping_role_resolution_uses_row_ping_role() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1], ping_role_id=42)
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_default_ping_role(1, 99)  # pinged alongside custom

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload())
            assert channel.send.await_count == 1
            kwargs = channel.send.await_args.kwargs
            assert "content" not in kwargs
            assert kwargs["allowed_mentions"].to_dict()["parse"] == ["roles"]
            assert _top_level_text(kwargs["view"])[0] == "<@&42> <@&99>"
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_ping_role_falls_back_to_default() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1], ping_role_id=None)
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_default_ping_role(1, 99)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload())
            assert channel.send.await_count == 1
            kwargs = channel.send.await_args.kwargs
            assert "content" not in kwargs
            assert kwargs["allowed_mentions"].to_dict()["parse"] == ["roles"]
            assert _top_level_text(kwargs["view"])[0] == "<@&99>"
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_dm_disabled_user_is_skipped() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await SubscriptionStore(bot.db).subscribe(42, 1, "comick", "demo")
            await DmSettingsStore(bot.db).set_notifications_enabled(42, False)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            user = MagicMock()
            user.send = AsyncMock()
            bot.fetch_user.return_value = user

            await cog.dispatch(_payload())
            assert user.send.await_count == 0
            assert bot.fetch_user.await_count == 0
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_non_premium_subscriber_gets_a_dm_that_says_why() -> None:
    """Release and status DMs are free for every subscriber, and on by default."""

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            bot.premium.is_premium = AsyncMock(return_value=(False, None))
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await SubscriptionStore(bot.db).subscribe(42, 1, "comick", "demo")

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            user = MagicMock()
            user.send = AsyncMock()
            bot.fetch_user.return_value = user

            await cog.dispatch(_payload())

            # Saving another DM setting leaves notifications on.
            await DmSettingsStore(bot.db).patch(42, {"nsfw_spoiler_mode": "never"})
            await cog.dispatch({**_status_payload(), "id": 2})

            assert channel.send.await_count == user.send.await_count == 2
            for call in user.send.await_args_list:
                assert "because you are subscribed to this series" in _all_text(call.kwargs["view"])
            for call in channel.send.await_args_list:
                assert "because you are subscribed" not in _all_text(call.kwargs["view"])
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_default_paid_chapter_setting_allows_premium() -> None:
    """Default settings (paid_chapter_notifs=True) must let premium chapters through."""

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            # Don't toggle paid_chapter_notifs — defaults to True via guild_settings.

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload(premium=True))
            assert channel.send.await_count == 1
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


# Ensure the imports above are not flagged as unused by linters.
_ = (GuildSettings,)


def test_guild_with_no_buttons_setting_sends_view_without_buttons() -> None:
    import discord

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            await settings_store.set_update_buttons(1, [])

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload())
            assert channel.send.await_count == 1
            view = channel.send.await_args.kwargs["view"]
            buttons = [c for c in view.walk_children() if isinstance(c, discord.ui.Button)]
            assert buttons == []
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_guild_default_settings_sends_view_with_all_buttons() -> None:
    import discord

    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            # Don't touch update_buttons — default = all four.

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_payload())
            view = channel.send.await_args.kwargs["view"]
            buttons = [c for c in view.walk_children() if isinstance(c, discord.ui.Button)]
            assert len(buttons) == 4
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_status_change_dispatch_sends_without_buttons() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1], ping_role_id=42)
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            await cog.dispatch(_status_payload())

            assert channel.send.await_count == 1
            view = channel.send.await_args.kwargs["view"]
            buttons = [c for c in view.walk_children() if isinstance(c, discord.ui.Button)]
            assert buttons == []
            assert _top_level_text(view)[0] == "<@&42>"
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_status_change_dispatch_spoilers_nsfw_cover() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(
                bot.db,
                guild_ids=[1],
                cover_url="https://example.com/nsfw-cover.jpg",
            )
            await GuildSettingsStore(bot.db).set_notifications_channel(1, 100)

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None

            record = _status_payload()
            record["payload"]["is_nsfw"] = True
            await cog.dispatch(record)

            view = channel.send.await_args.kwargs["view"]
            assert _media_gallery_spoilers(view) == [True]
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_terminal_status_change_dispatch_removes_local_tracking_and_subscriptions() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await _seed_tracked(bot.db, guild_ids=[1])
            settings_store = GuildSettingsStore(bot.db)
            await settings_store.set_notifications_channel(1, 100)
            subs = SubscriptionStore(bot.db)
            await subs.subscribe(42, 1, "comick", "demo")

            channel = _make_channel()
            bot.get_channel.side_effect = lambda cid: channel if cid == 100 else None
            user = MagicMock()
            user.send = AsyncMock()
            bot.fetch_user.return_value = user

            await cog.dispatch(_status_payload(terminal=True))

            assert channel.send.await_count == 1
            assert user.send.await_count == 1
            assert await TrackedStore(bot.db).find("comick", "demo") is None
            assert await subs.list_subscribers_for_series("comick", "demo") == []
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_release_grouping_respects_recipient_settings_and_chapter_filters() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            guilds = GuildSettingsStore(bot.db)
            dms = DmSettingsStore(bot.db)
            channels = {guild_id: _make_channel() for guild_id in (100, 200)}
            bot.get_channel.side_effect = channels.get
            user = SimpleNamespace(send=AsyncMock())
            bot.fetch_user.return_value = user
            await _seed_tracked(bot.db, guild_ids=[100, 200], ping_role_id=42)
            for guild_id in channels:
                await guilds.set_notifications_channel(guild_id, guild_id)
                channels[guild_id].guild = None
            bot.get_guild = MagicMock(return_value=None)
            await guilds.set_group_chapter_notifications(100, True)
            await guilds.set_paid_chapter_notifs(100, False)
            await dms.set_group_chapter_notifications(300, True)
            await SubscriptionStore(bot.db).subscribe(300, 0, "comick", "demo")

            records = []
            for index in range(1, 4):
                record = _payload(premium=index == 2)
                record["id"] = index
                record["chapter_index"] = index
                record["payload"]["chapter"].update(
                    index=index, name=f"Episode {index}", url=f"https://example.com/demo/{index}"
                )
                records.append(record)

            await cog.dispatch_batch(records)

            assert channels[100].send.await_count == 1
            grouped = channels[100].send.await_args.kwargs["view"]
            assert _top_level_text(grouped) == ["<@&42>"]
            assert "[Episode 1](https://example.com/demo/1)" in _all_text(grouped)
            assert "[Episode 3](https://example.com/demo/3)" in _all_text(grouped)
            assert "Episode 2" not in _all_text(grouped)
            button_ids = _button_custom_ids(grouped)
            assert len(set(button_ids)) == len(button_ids) == 7
            assert sum(custom_id.startswith("mu:u:lr:") for custom_id in button_ids) == 1

            assert channels[200].send.await_count == 3
            assert all(
                _top_level_text(call.kwargs["view"]) == ["<@&42>"]
                for call in channels[200].send.await_args_list
            )
            assert user.send.await_count == 1
            assert "Episode 2" in _all_text(user.send.await_args.kwargs["view"])
            assert (
                await TrackedStore(bot.db).find("comick", "demo")
            ).last_chapter_text == "Episode 3"
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())


def test_inbox_is_private_and_dismisses_without_a_dm() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await bot.db.execute(
                "INSERT INTO subscriptions VALUES (300, 0, 'comick', 'demo', '2026-04-25')"
            )
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            await cog.dispatch(_payload())
            bot.fetch_user.assert_not_awaited()

            interaction = SimpleNamespace(
                user=SimpleNamespace(id=300),
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            await cog.inbox.callback(cog, interaction)
            assert interaction.response.defer.await_args.kwargs["ephemeral"] is True
            view = interaction.edit_original_response.await_args.kwargs["view"]
            assert "Chapter 1" in _all_text(view)

            dismiss = next(
                item for item in view.walk_children() if getattr(item, "label", "") == "Dismiss"
            )
            click = SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
            await dismiss.callback(click)
            assert "You're all caught up" in _all_text(view)

            await cog.inbox.callback(cog, interaction)
            view = interaction.edit_original_response.await_args.kwargs["view"]
            assert "You're all caught up" in _all_text(view)
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_inbox_shows_one_cover_and_action_set_for_a_series() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await bot.db.execute(
                "INSERT INTO subscriptions VALUES (300, 0, 'comick', 'demo', '2026-04-25')"
            )
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            cover_url = "https://example.com/demo-cover.jpg"
            records = []
            for index in (1, 2):
                record = _payload()
                record["id"] = index
                record["payload"].update(cover_url=cover_url, is_nsfw=True)
                record["payload"]["chapter"].update(index=index, name=f"Episode {index}")
                records.append(record)
            await cog.dispatch_batch(records)

            interaction = SimpleNamespace(
                user=SimpleNamespace(id=300),
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            await cog.inbox.callback(cog, interaction)
            view = interaction.edit_original_response.await_args.kwargs["view"]
            assert "Episode 1" in _all_text(view) and "Episode 2" in _all_text(view)
            covers = [
                item for item in view.walk_children() if isinstance(item, discord.ui.Thumbnail)
            ]
            assert [(item.media.url, item.spoiler) for item in covers] == [(cover_url, True)]
            actions = [
                item.label for item in view.walk_children() if isinstance(item, discord.ui.Button)
            ]
            assert actions.count("Mark Read") == actions.count("Dismiss") == 1
            picker = next(
                item
                for item in view.walk_children()
                if isinstance(item, discord.ui.Select) and item.placeholder == "Choose a chapter"
            )
            click = SimpleNamespace(
                response=SimpleNamespace(defer=AsyncMock()), data={"values": ["2"]}
            )
            await picker.callback(click)
            dismiss = next(
                item for item in view.walk_children() if getattr(item, "label", "") == "Dismiss"
            )
            await dismiss.callback(click)
            assert "Episode 1" in _all_text(view) and "Episode 2" not in _all_text(view)
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_inbox_mark_read_edits_in_place_without_pulling_from_next_page() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await bot.db.execute(
                """INSERT INTO subscriptions VALUES
                   (300, 0, 'comick', 'demo', '2026-04-25'),
                   (300, 0, 'comick', 'other', '2026-04-25')"""
            )
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            other = _payload(url_name="other")
            other["payload"]["series_title"] = "Other series"
            await cog.dispatch(other)

            records = []
            for index in range(73, 77):
                record = _payload()
                record["id"] = index
                record["payload"]["chapter"].update(index=index, name=f"Chapter {index}")
                records.append(record)
            await cog.dispatch_batch(records)
            bot.crawler = SimpleNamespace(
                request=AsyncMock(
                    return_value={
                        "chapters": [record["payload"]["chapter"] for record in records],
                    }
                )
            )

            user = SimpleNamespace(id=300)
            origin = SimpleNamespace(
                user=user,
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            click = SimpleNamespace(
                client=bot,
                user=user,
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await cog.inbox.callback(cog, origin)
            view = origin.edit_original_response.await_args.kwargs["view"]

            def layout_picker() -> discord.ui.Select:
                return next(
                    item
                    for item in view.walk_children()
                    if isinstance(item, discord.ui.Select) and item.placeholder == "Series per page"
                )

            def button(label: str) -> discord.ui.Button:
                return next(
                    item
                    for item in view.walk_children()
                    if isinstance(item, discord.ui.Button) and item.label == label
                )

            assert "Chapter 73" in _all_text(view) and "Other series" in _all_text(view)
            click.data = {"values": ["1"]}
            await layout_picker().callback(click)
            assert "Chapter 73" in _all_text(view) and "Other series" not in _all_text(view)
            click.response.defer.reset_mock()
            await button("Mark Read").callback(click)
            visible = _all_text(view)
            assert "Last read: Chapter 73" in visible and "Chapter 74" in visible
            assert "• Chapter 73" not in visible and "• [Chapter 73]" not in visible
            assert "Other series" not in visible
            click.response.defer.assert_awaited_once_with()
            click.followup.send.assert_not_awaited()
            await button("Next").callback(click)
            assert "Other series" in _all_text(view)
            await button("Previous").callback(click)
            assert "Chapter 74" in _all_text(view) and "Other series" not in _all_text(view)
            assert button("Previous").disabled
            assert not button("Next").disabled
            assert not any(getattr(item, "label", "") == "Refresh" for item in view.walk_children())
            assert "Other series" not in _all_text(view)
            click.data = {"values": ["all"]}
            await layout_picker().callback(click)
            assert "Other series" in _all_text(view)
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_inbox_all_keeps_overflow_series_and_chapters_accessible() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            for number in range(1, 6):
                slug = f"series-{number}"
                await bot.db.execute(
                    "INSERT INTO subscriptions VALUES (300, 0, 'comick', ?, '2026-04-25')",
                    (slug,),
                )
                records = []
                for index in range(1, 7):
                    record = _payload(url_name=slug)
                    record["id"] = number * 10 + index
                    record["payload"].update(
                        series_title=f"Series {number}",
                        cover_url="https://example.com/cover.jpg",
                    )
                    record["payload"]["chapter"].update(index=index, name=f"Episode {index}")
                    records.append(record)
                await cog.dispatch_batch(records)

            origin = SimpleNamespace(
                user=SimpleNamespace(id=300),
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            await cog.inbox.callback(cog, origin)
            view = origin.edit_original_response.await_args.kwargs["view"]
            click = SimpleNamespace(
                response=SimpleNamespace(defer=AsyncMock()), data={"values": ["older"]}
            )
            first_card = next(
                item for item in view.children if isinstance(item, discord.ui.Container)
            )
            chapter_picker = next(
                item for item in first_card.walk_children() if isinstance(item, discord.ui.Select)
            )
            assert "Episode 1" not in _all_text(view)
            await chapter_picker.callback(click)
            assert "Episode 1" in _all_text(view)
            assert len(list(view.walk_children())) <= 40 and view.content_length() <= 4000
            text = _all_text(view)
            assert "Series 5" in text and "Series 3" in text and "Series 2" not in text
            next_page = next(
                item for item in view.walk_children() if getattr(item, "label", "") == "Next"
            )
            await next_page.callback(click)
            text = _all_text(view)
            assert "Series 2" in text and "Series 1" in text and "Series 3" not in text
            assert any(
                item.label == "Next" and item.disabled
                for item in view.walk_children()
                if isinstance(item, discord.ui.Button)
            )
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_inbox_shows_saved_progress_and_the_gap_before_notified_chapters() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await bot.db.execute(
                "INSERT INTO subscriptions VALUES (300, 0, 'comick', 'demo', '2026-04-25')"
            )
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            await BookmarkStore(bot.db).upsert_bookmark(
                300, "comick", "demo", last_read_chapter="Chapter 202", last_read_index=602
            )
            catalog = [
                {
                    "chapter_index": chapter * 3 - 4,
                    "name": f"Chapter {chapter}",
                    "url": f"https://example.com/demo/{chapter}",
                }
                for chapter in range(202, 209)
            ]
            bot.crawler = SimpleNamespace(request=AsyncMock(return_value={"chapters": catalog}))
            for index, chapter in enumerate(catalog[3:], 1):
                record = _payload()
                record["id"] = index
                record["payload"]["chapter"] = {**chapter, "index": chapter["chapter_index"]}
                await cog.dispatch(record)

            interaction = SimpleNamespace(
                user=SimpleNamespace(id=300),
                guild=SimpleNamespace(
                    emojis=[discord.PartialEmoji(name="inbox_next_read", id=4321)]
                ),
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            await cog.inbox.callback(cog, interaction)
            view = interaction.edit_original_response.await_args.kwargs["view"]
            text = _all_text(view)
            assert "Last read: Chapter 202" in text
            assert "<:inbox_next_read:4321> [Chapter 203]" in text
            assert text.index("Chapter 203") < text.index("\n…\n") < text.index("Chapter 205")
            assert text.index("Chapter 205") < text.index("Chapter 208")
            assert "Chapter 204" not in text
            assert any(
                item.label == "Previous" and item.disabled
                for item in view.walk_children()
                if isinstance(item, discord.ui.Button)
            )
            assert any(
                item.label == "Next" and item.disabled
                for item in view.walk_children()
                if isinstance(item, discord.ui.Button)
            )
            await BookmarkStore(bot.db).upsert_bookmark(
                300, "comick", "demo", last_read_chapter="Chapter 204"
            )
            await cog.inbox.callback(cog, interaction)
            view = interaction.edit_original_response.await_args.kwargs["view"]
            text = _all_text(view)
            assert "Last read: Chapter 204" in text
            assert "<:inbox_next_read:4321> [Chapter 205]" in text
            assert text.count("Chapter 205") == 1 and "\n…\n" not in text
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_inbox_mark_read_confirms_skips_then_refreshes_progress() -> None:
    async def run() -> None:
        bot, cog, tmp = await _setup()
        try:
            await bot.db.execute(
                "INSERT INTO subscriptions VALUES (300, 0, 'comick', 'demo', '2026-04-25')"
            )
            await DmSettingsStore(bot.db).set_notifications_enabled(300, False)
            record = _payload()
            await cog.dispatch(record)
            bot.crawler = SimpleNamespace(
                request=AsyncMock(
                    return_value={
                        "chapters": [
                            {"index": 0, "name": "Prologue", "url": "https://example.com/demo/0"},
                            record["payload"]["chapter"],
                        ],
                    }
                )
            )
            user = SimpleNamespace(id=300)
            origin = SimpleNamespace(
                user=user,
                response=SimpleNamespace(defer=AsyncMock()),
                edit_original_response=AsyncMock(),
            )
            await cog.inbox.callback(cog, origin)
            view = origin.edit_original_response.await_args.kwargs["view"]
            mark_read = next(
                item for item in view.walk_children() if getattr(item, "label", "") == "Mark Read"
            )
            click = SimpleNamespace(
                client=bot,
                user=user,
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await mark_read.callback(click)

            bookmarks = BookmarkStore(bot.db)
            assert await bookmarks.get_bookmark(300, "comick", "demo") is None
            confirmation = click.followup.send.await_args.kwargs["view"]
            assert "Prologue" in _all_text(confirmation)
            proceed = next(
                item
                for item in confirmation.walk_children()
                if getattr(item, "label", "") == "Proceed"
            )
            click.response.edit_message = AsyncMock()
            await proceed.callback(click)
            bookmark = await bookmarks.get_bookmark(300, "comick", "demo")
            assert bookmark is not None and bookmark.last_read_chapter == "Chapter 1"
            assert "You're all caught up" in _all_text(view)
            assert not await bookmarks.upsert_bookmark(
                300, "comick", "demo", last_read_index=0, only_advance=True
            )
            assert await bookmarks.get_bookmark(300, "comick", "demo") == bookmark
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(run())


def test_a_full_grouped_dm_stays_within_discords_component_limit() -> None:
    chapters = [
        {**_payload()["payload"], "cover_url": "https://example.com/c.jpg", "source": "main"}
        for _ in range(5)
    ]
    for index, chapter in enumerate(chapters):
        chapter["action_token"] = f"token{index}"
    view = build_chapter_update_view(chapters[0], additional_chapters=chapters[1:], is_dm=True)
    assert len(list(view.walk_children())) <= 40


def test_long_grouped_release_only_pings_in_first_message() -> None:
    async def _run() -> None:
        bot, cog, tmp = await _setup()
        try:
            channel = _make_channel()
            channel.guild = None
            bot.get_guild = MagicMock(return_value=None)
            bot.get_channel.return_value = channel
            guilds = GuildSettingsStore(bot.db)
            await guilds.set_notifications_channel(100, 100)
            await guilds.set_group_chapter_notifications(100, True)
            await _seed_tracked(bot.db, guild_ids=[100], ping_role_id=42)

            records = []
            for index in range(1, 8):
                record = _payload()
                record["id"] = index
                record["payload"]["chapter"].update(
                    index=index, name=f"Episode {index}", url=f"https://example.com/demo/{index}"
                )
                records.append(record)

            await cog.dispatch_batch(records)

            first, continuation = [call.kwargs for call in channel.send.await_args_list]
            assert _top_level_text(first["view"]) == ["<@&42>"]
            assert _top_level_text(continuation["view"]) == []
            assert continuation["silent"] is True
            assert continuation["allowed_mentions"].to_dict()["parse"] == []
            assert len(list(first["view"].walk_children())) <= 40
            assert "Episode 7" in _all_text(continuation["view"])
            assert not any(
                custom_id.startswith("mu:u:lr:")
                for custom_id in _button_custom_ids(continuation["view"])
            )
        finally:
            await bot.db.close()
            tmp.cleanup()

    asyncio.run(_run())
