"""Regression coverage for owner system-alert broadcasts."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from manhwa_bot.cogs import dev as dev_module
from manhwa_bot.cogs.dev import DevCog
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool


async def _open() -> tuple[DbPool, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory()
    pool = await DbPool.open(str(Path(tmp.name) / "bot.db"))
    await apply_pending(pool)
    return pool, tmp


@pytest.mark.parametrize("with_media", [False, True])
@pytest.mark.parametrize("inherited", [False, True])
def test_g_update_fetches_uncached_configured_channel_before_broadcast(
    monkeypatch, with_media, inherited
) -> None:
    """Removing a valid channel from cache must not silently drop its broadcast."""

    async def _run() -> None:
        pool, tmp = await _open()
        try:
            guild_id = 123
            channel_id = 456
            store = GuildSettingsStore(pool)
            if inherited:
                # A server that never chose an alerts channel gets alerts with its updates.
                await store.set_notifications_channel(guild_id, channel_id)
            else:
                await store.set_notifications_channel(guild_id, 789)
                await store.set_system_alerts_channel(guild_id, channel_id)

            guild = SimpleNamespace(id=guild_id, name="Test Guild", me=object())
            channel = MagicMock(spec=discord.TextChannel)
            channel.guild = guild
            channel.name = "system-alerts"
            channel.permissions_for.return_value = SimpleNamespace(
                send_messages=True, attach_files=True
            )
            guild.filesize_limit = 10 * 1024 * 1024
            payloads = []
            uploads = []

            async def consume_uploads(**kwargs):
                files = kwargs.get("files", [])
                payloads.append([file.fp.read() for file in files])
                uploads.append(files)

            channel.send = AsyncMock(side_effect=consume_uploads)

            bot = SimpleNamespace(
                db=pool,
                get_channel=MagicMock(return_value=None),
                fetch_channel=AsyncMock(return_value=channel),
                get_guild=MagicMock(return_value=guild),
            )
            cog = object.__new__(DevCog)
            cog.bot = bot

            class _Confirm:
                def __init__(self, **_kwargs) -> None:
                    self.value = True

                def bind_message(self, _message) -> None:
                    return None

                async def wait(self) -> None:
                    return None

            monkeypatch.setattr(dev_module, "ConfirmLayoutView", _Confirm)

            preview = SimpleNamespace(delete=AsyncMock())

            async def edit_confirmation(**kwargs):
                assert "content" not in kwargs, "Components V2 messages cannot be edited to content"
                assert isinstance(kwargs.get("view"), discord.ui.LayoutView)

            confirmation = SimpleNamespace(edit=AsyncMock(side_effect=edit_confirmation))
            attachments = (
                [
                    SimpleNamespace(
                        filename="release preview.png",
                        size=3,
                        content_type="image/png",
                        description="Release screenshot",
                        is_spoiler=lambda: False,
                        read=AsyncMock(return_value=b"png"),
                    ),
                    SimpleNamespace(
                        filename="release notes.txt",
                        size=3,
                        content_type="text/plain",
                        description=None,
                        is_spoiler=lambda: True,
                        read=AsyncMock(return_value=b"txt"),
                    ),
                ]
                if with_media
                else []
            )

            async def send_command_message(**kwargs):
                if len(ctx.send.await_args_list) == 1:
                    await consume_uploads(**kwargs)
                    return preview
                return confirmation

            ctx = SimpleNamespace(
                message=SimpleNamespace(attachments=attachments),
                author=SimpleNamespace(id=99),
                send=AsyncMock(side_effect=send_command_message),
            )

            await DevCog.g_update.callback(
                cog, ctx, message="" if with_media else "Maintenance complete"
            )
            if with_media:
                assert payloads == [[b"png", b"txt"], [b"png", b"txt"]]
                assert all(a is not b for a, b in zip(*uploads, strict=True))
                for attachment in attachments:
                    attachment.read.assert_awaited_once()
                for send_call in (ctx.send.await_args_list[0], channel.send.await_args):
                    view = send_call.kwargs["view"]
                    gallery = next(
                        item
                        for item in view.walk_children()
                        if isinstance(item, discord.ui.MediaGallery)
                    )
                    file_item = next(
                        item for item in view.walk_children() if isinstance(item, discord.ui.File)
                    )
                    assert gallery.items[0].media.url == send_call.kwargs["files"][0].uri
                    assert gallery.items[0].description == "Release screenshot"
                    assert file_item.media.url == send_call.kwargs["files"][1].uri
                    assert file_item.spoiler
                assert (
                    ctx.send.await_args_list[0].kwargs["allowed_mentions"].to_dict()["parse"] == []
                )
            else:
                assert payloads == [[], []]

            bot.fetch_channel.assert_awaited_once_with(channel_id)
            channel.send.assert_awaited_once()
            result_view = confirmation.edit.await_args_list[-1].kwargs["view"]
            assert any(
                "Sent to 1/1." in item.content
                for item in result_view.walk_children()
                if isinstance(item, discord.ui.TextDisplay)
            )
        finally:
            await pool.close()
            tmp.cleanup()

    asyncio.run(_run())
