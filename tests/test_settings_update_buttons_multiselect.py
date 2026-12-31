"""Settings forms submit through Discord's native modal payloads."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from manhwa_bot.cache import TtlCache
from manhwa_bot.db.dm_settings import DmSettingsStore
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.ui.components.settings import (
    DmSettingsLayoutView,
    ScanlatorChannelsLayoutView,
    SettingsLayoutView,
)


def _interaction(*, guild=None, user_id=42):
    return SimpleNamespace(
        guild=guild,
        guild_id=guild.id if guild else None,
        user=SimpleNamespace(id=user_id),
        _state=None,
        response=SimpleNamespace(
            send_modal=AsyncMock(),
            send_message=AsyncMock(),
            defer=AsyncMock(),
            edit_message=AsyncMock(),
        ),
        edit_original_response=AsyncMock(),
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _guild(*, can_manage=True, roles=()):
    member = SimpleNamespace(
        guild_permissions=discord.Permissions(manage_guild=can_manage), roles=roles
    )
    return SimpleNamespace(
        id=1,
        get_member=lambda _: member,
        get_channel=lambda _: None,
        get_role=lambda _: None,
        me=None,
    )


def _button(view, label):
    return next(
        (
            child
            for child in view.walk_children()
            if isinstance(child, discord.ui.Button) and child.label == label
        ),
        None,
    )


async def _open(view, label, *, guild=None):
    button = _button(view, label)
    assert button is not None, f"Missing {label} button"
    interaction = _interaction(guild=guild)
    await button.callback(interaction)
    args, _ = interaction.response.send_modal.await_args
    return args[0]


async def _submit(modal, interaction, selections, resolved=None):
    payloads = []
    for label in modal.to_components():
        control = label["component"]
        field = "value" if control["type"] in (4, 21, 23) else "values"
        payloads.append(
            {
                "type": 18,
                "component": {
                    "type": control["type"],
                    "custom_id": control["custom_id"],
                    field: selections[label["label"]],
                },
            }
        )
    await modal._dispatch_submit(interaction, payloads, resolved or {})


@pytest.mark.parametrize(
    "website",
    ["SCYTHESCANS", "Scythe Scans", "Scythe Weekly", "https://WWW.SCYTHE.test/series/a"],
)
def test_set_scanlator_override_uses_native_form_and_full_catalog(website: str) -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            guild = _guild()
            interaction = _interaction(guild=guild)

            async def catalog(operation):
                assert operation == "supported_websites"
                interaction.response.defer.assert_awaited_once()
                return {
                    "websites": [
                        *({"key": f"site-{index:02d}"} for index in range(55)),
                        {
                            "key": "scythescans",
                            "name": "Scythe Weekly",
                            "base_url": "https://scythe.test",
                        },
                    ]
                }

            crawler = SimpleNamespace(request=AsyncMock(side_effect=catalog))
            bot = SimpleNamespace(
                db=pool,
                crawler=crawler,
                websites_cache=TtlCache(),
                config=SimpleNamespace(supported_websites_cache=SimpleNamespace(ttl_seconds=60)),
            )
            parent = SettingsLayoutView(bot, 1, None, [])
            view = ScanlatorChannelsLayoutView(bot, 1, [], parent=parent)
            modal = await _open(view, "Set Override", guild=guild)
            crawler.request.assert_not_called()
            fields = {label["label"]: label["component"] for label in modal.to_components()}
            assert fields["Website"]["type"] == 4
            assert fields["Website"]["required"] is True
            assert fields["Destination channel"]["type"] == 8
            assert fields["Destination channel"]["channel_types"] == [0]
            assert fields["Destination channel"]["required"] is True
            assert "disabled" not in fields["Destination channel"]
            assert not any(isinstance(child, discord.ui.Select) for child in view.walk_children())

            await _submit(
                modal,
                interaction,
                {"Website": website, "Destination channel": ["101"]},
                {
                    "channels": {
                        "101": {"id": "101", "name": "updates", "type": 0, "permissions": "0"}
                    }
                },
            )
            store = GuildSettingsStore(pool)
            assert await store.list_scanlator_channels(1) == [
                {"guild_id": 1, "website_key": "scythescans", "channel_id": 101}
            ]
            assert interaction.edit_original_response.await_args.kwargs["view"] is view
        finally:
            await pool.close()

    asyncio.run(run())


def test_remove_retired_scanlator_override_without_crawler_beyond_twenty() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            for index in range(24):
                await store.set_scanlator_channel(1, f"site-{index:02d}", 100)
            await store.set_scanlator_channel(1, "zz-retired", 200)
            bot = SimpleNamespace(db=pool)
            overrides = await store.list_scanlator_channels(1)
            parent = SettingsLayoutView(bot, 1, await store.get(1), overrides)
            view = ScanlatorChannelsLayoutView(bot, 1, overrides, parent=parent)
            guild = _guild()
            modal = await _open(view, "Remove Override", guild=guild)
            assert len(modal.to_components()) == 1
            await _submit(modal, _interaction(guild=guild), {"Website": "ZZ-Retired"})

            remaining = await store.list_scanlator_channels(1)
            assert len(remaining) == 24
            assert all(row["website_key"] != "zz-retired" for row in remaining)
        finally:
            await pool.close()

    asyncio.run(run())


def test_scanlator_submit_rechecks_manage_server_permission() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            await store.set_bot_manager_role(1, 81)
            await store.set_scanlator_channel(1, "site", 100)
            bot = SimpleNamespace(db=pool)
            overrides = await store.list_scanlator_channels(1)
            parent = SettingsLayoutView(bot, 1, await store.get(1), overrides)
            view = ScanlatorChannelsLayoutView(bot, 1, overrides, parent=parent)
            modal = await _open(view, "Remove Override", guild=_guild())
            manager = _guild(can_manage=False, roles=[SimpleNamespace(id=81)])
            interaction = _interaction(guild=manager)
            await _submit(modal, interaction, {"Website": "site"})

            assert await store.list_scanlator_channels(1) == overrides
            interaction.followup.send.assert_awaited_once()
            assert "Manage Server" in interaction.followup.send.await_args.args[0]
        finally:
            await pool.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("website", "message"),
    [("Moon Scans", "matches multiple websites"), ("mooonscans", "Did you mean")],
)
def test_scanlator_invalid_website_gives_feedback_without_saving(website, message) -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            catalog = [{"key": "moonscans"}, {"key": "moon-scans"}]
            bot = SimpleNamespace(
                db=pool,
                crawler=SimpleNamespace(request=AsyncMock(return_value={"websites": catalog})),
                websites_cache=TtlCache(),
                config=SimpleNamespace(supported_websites_cache=SimpleNamespace(ttl_seconds=60)),
            )
            parent = SettingsLayoutView(bot, 1, None, [])
            view = ScanlatorChannelsLayoutView(bot, 1, [], parent=parent)
            guild = _guild()
            modal = await _open(view, "Set Override", guild=guild)
            interaction = _interaction(guild=guild)

            await _submit(
                modal,
                interaction,
                {"Website": website, "Destination channel": ["101"]},
                {
                    "channels": {
                        "101": {"id": "101", "name": "updates", "type": 0, "permissions": "0"}
                    }
                },
            )

            assert await GuildSettingsStore(pool).list_scanlator_channels(1) == []
            interaction.followup.send.assert_awaited_once()
            assert message in interaction.followup.send.await_args.args[0]
            assert "moonscans" in interaction.followup.send.await_args.args[0]
        finally:
            await pool.close()

    asyncio.run(run())


def _interleave_write(monkeypatch, pool, table, before_write):
    execute = pool.execute
    interleaved = False

    async def with_interleave(sql, params=()):
        nonlocal interleaved
        if not interleaved and table in sql:
            interleaved = True
            await before_write()
        return await execute(sql, params)

    monkeypatch.setattr(pool, "execute", with_interleave)


@pytest.mark.parametrize("scope", ["server", "dm"])
def test_modal_submit_preserves_unrelated_write_from_another_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    async def run() -> None:
        path = str(tmp_path / "settings.db")
        pool = await DbPool.open(path)
        other_pool = await DbPool.open(path)
        try:
            await apply_pending(pool)
            guild = _guild() if scope == "server" else None
            bot = SimpleNamespace(
                db=pool, premium=SimpleNamespace(is_premium=AsyncMock(return_value=(True, None)))
            )
            if guild:
                store = GuildSettingsStore(other_pool)
                owner_id = guild.id
                await store.set_notifications_channel(owner_id, 100)
                view = SettingsLayoutView(bot, owner_id, await store.get(owner_id), [])
                modal = await _open(view, "Notifications", guild=guild)
                table = "guild_settings"
            else:
                store = DmSettingsStore(other_pool)
                owner_id = 42
                await store.set_notifications_enabled(owner_id, True)
                view = DmSettingsLayoutView(bot, owner_id)
                await view.initialize()
                modal = await _open(view, "Edit DM Settings")
                table = "dm_settings"

            async def tracker_write():
                await store.set_nsfw_spoiler_mode(owner_id, "never")

            _interleave_write(monkeypatch, pool, table, tracker_write)
            await _submit(
                modal,
                _interaction(guild=guild),
                {
                    "Chapter notifications": [
                        "notifications_enabled",
                        "paid_chapter_notifs",
                        "group_chapter_notifications",
                    ],
                    "Chapter update buttons": [
                        "mark_read",
                        "bookmark",
                        "subscribe",
                        "open_chapter",
                    ],
                    "NSFW cover spoilers": "always",
                },
            )

            record = await store.get(owner_id)
            assert record is not None
            assert record.group_chapter_notifications is True
            assert record.nsfw_spoiler_mode == "never"
        finally:
            await pool.close()
            await other_pool.close()

    asyncio.run(run())


def test_submit_does_not_restore_guild_settings_deleted_from_another_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        path = str(tmp_path / "settings.db")
        pool = await DbPool.open(path)
        other_pool = await DbPool.open(path)
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(other_pool)
            await store.set_notifications_channel(1, 100)
            view = SettingsLayoutView(SimpleNamespace(db=pool), 1, await store.get(1), [])
            guild = _guild()
            modal = await _open(view, "Notifications", guild=guild)

            async def delete():
                await other_pool.execute("DELETE FROM guild_settings WHERE guild_id = ?", (1,))

            _interleave_write(monkeypatch, pool, "guild_settings", delete)
            interaction = _interaction(guild=guild)
            await _submit(
                modal,
                interaction,
                {
                    "Chapter notifications": ["paid_chapter_notifs", "group_chapter_notifications"],
                    "Chapter update buttons": [
                        "mark_read",
                        "bookmark",
                        "subscribe",
                        "open_chapter",
                    ],
                    "NSFW cover spoilers": "always",
                },
            )
            assert await store.get(1) is None
            interaction.followup.send.assert_awaited_once()
        finally:
            await pool.close()
            await other_pool.close()

    asyncio.run(run())


def test_server_notifications_selections_save_only_on_modal_submit() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            await store.set_notifications_channel(1, 100)
            await store.set_update_buttons(1, ["mark_read", "bookmark"])
            initial = await store.get(1)
            view = SettingsLayoutView(SimpleNamespace(db=pool), 1, initial, [])
            guild = _guild()
            modal = await _open(view, "Notifications", guild=guild)

            fields = {label["label"]: label for label in modal.to_components()}
            buttons = fields["Chapter update buttons"]["component"]
            assert fields["Chapter update buttons"]["type"] == 18
            assert buttons["type"] == 22
            assert buttons["min_values"] == 0
            assert buttons["max_values"] == 4
            assert {opt["value"] for opt in buttons["options"] if opt.get("default")} == {
                "mark_read",
                "bookmark",
            }
            assert fields["NSFW cover spoilers"]["component"]["type"] == 21
            assert await store.get(1) == initial

            interaction = _interaction(guild=guild)
            await _submit(
                modal,
                interaction,
                {
                    "Chapter notifications": ["paid_chapter_notifs", "group_chapter_notifications"],
                    "Chapter update buttons": [],
                    "NSFW cover spoilers": "nsfw_channel_aware",
                },
            )

            record = await store.get(1)
            assert record is not None
            assert record.notifications_channel_id == 100
            assert record.group_chapter_notifications is True
            assert record.update_buttons == frozenset()
            assert record.nsfw_spoiler_mode == "nsfw_channel_aware"
            interaction.response.defer.assert_awaited_once()
            assert interaction.edit_original_response.await_args.kwargs["view"] is view
        finally:
            await pool.close()

    asyncio.run(run())


def test_dm_form_preserves_unedited_settings_changed_since_opening() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = DmSettingsStore(pool)
            await store.set_update_buttons(42, ["subscribe"])
            await store.set_paid_chapter_notifs(42, False)
            bot = SimpleNamespace(
                db=pool, premium=SimpleNamespace(is_premium=AsyncMock(return_value=(True, None)))
            )
            view = DmSettingsLayoutView(bot, 42)
            await view.initialize()
            modal = await _open(view, "Edit DM Settings")
            await store.set_nsfw_spoiler_mode(42, "never")

            await _submit(
                modal,
                _interaction(),
                {
                    "Chapter notifications": [
                        "notifications_enabled",
                        "group_chapter_notifications",
                    ],
                    "Chapter update buttons": ["mark_read", "open_chapter"],
                    "NSFW cover spoilers": "always",
                },
            )

            record = await store.get(42)
            assert record is not None
            assert record.notifications_enabled is True
            assert record.paid_chapter_notifs is False
            assert record.group_chapter_notifications is True
            assert record.update_buttons == {"mark_read", "open_chapter"}
            assert record.nsfw_spoiler_mode == "never"
        finally:
            await pool.close()

    asyncio.run(run())


def test_server_modal_checks_manager_role_again_at_submit() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            await store.set_bot_manager_role(1, 81)
            guild = _guild(can_manage=False, roles=[SimpleNamespace(id=81)])
            bot = SimpleNamespace(db=pool)
            view = SettingsLayoutView(bot, 1, await store.get(1), [])
            modal = await _open(view, "Notifications", guild=guild)
            await store.set_bot_manager_role(1, 82)

            interaction = _interaction(guild=guild)
            await _submit(
                modal,
                interaction,
                {
                    "Chapter notifications": ["group_chapter_notifications"],
                    "Chapter update buttons": [],
                    "NSFW cover spoilers": "never",
                },
            )

            record = await store.get(1)
            assert record is not None
            assert record.group_chapter_notifications is False
            assert record.nsfw_spoiler_mode == "always"
            interaction.followup.send.assert_awaited_once()
            interaction.edit_original_response.assert_not_called()
        finally:
            await pool.close()

    asyncio.run(run())


@pytest.mark.parametrize("alerts_off", [False, True])
def test_server_destinations_resolve_new_choices_and_clear_existing_roles(alerts_off) -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            await store.set_notifications_channel(1, 100)
            await store.set_default_ping_role(1, 75)
            guild = _guild()
            channel = discord.TextChannel(
                state=None,
                guild=guild,
                data={"id": "100", "type": 0, "name": "updates", "position": 1},
            )
            guild.get_channel = {channel.id: channel}.get
            view = SettingsLayoutView(SimpleNamespace(db=pool), 1, await store.get(1), [])
            modal = await _open(view, "Channels & Roles", guild=guild)

            controls = [label["component"] for label in modal.to_components()]
            assert [control["type"] for control in controls] == [8, 8, 6, 6, 22]
            assert controls[0]["default_values"] == [{"id": 100, "type": "channel"}]
            assert all(control["required"] is False for control in controls[:4])
            assert all("disabled" not in control for control in controls[:4])

            await _submit(
                modal,
                _interaction(guild=guild),
                {
                    "Chapter updates channel": ["101"],
                    "System alerts channel": [],
                    "Default ping role": [],
                    "Bot manager role": ["81"],
                    "Options": ["auto_create_role"] + ["alerts_off"] * alerts_off,
                },
                {
                    "channels": {
                        "101": {"id": "101", "name": "new-updates", "type": 0, "permissions": "0"}
                    },
                    "roles": {"81": {"id": "81", "name": "Bot Managers"}},
                },
            )

            record = await store.get(1)
            assert record is not None
            assert record.notifications_channel_id == 101
            assert record.system_alerts_channel_id == (0 if alerts_off else None)
            assert record.alerts_channel_id == (None if alerts_off else 101)
            assert len(await store.list_with_system_alerts()) == (0 if alerts_off else 1)
            assert record.default_ping_role_id is None
            assert record.bot_manager_role_id == 81
            assert record.auto_create_role is True
        finally:
            await pool.close()

    asyncio.run(run())


def test_server_config_deletion_requires_confirmation_and_clears_overrides() -> None:
    async def run() -> None:
        pool = await DbPool.open(":memory:")
        try:
            await apply_pending(pool)
            store = GuildSettingsStore(pool)
            await store.set_notifications_channel(1, 100)
            await store.set_scanlator_channel(1, "example", 101)
            view = SettingsLayoutView(
                SimpleNamespace(db=pool),
                1,
                await store.get(1),
                await store.list_scanlator_channels(1),
            )

            def delete_button():
                return next(
                    child
                    for child in view.walk_children()
                    if isinstance(child, discord.ui.Button) and child.label == "Delete Config"
                )

            guild = _guild()
            await delete_button().callback(_interaction(guild=guild))
            assert (await store.get(1)).notifications_channel_id == 100
            assert len(await store.list_scanlator_channels(1)) == 1

            await delete_button().callback(_interaction(guild=guild))
            assert await store.get(1) is None
            assert await store.list_scanlator_channels(1) == []
        finally:
            await pool.close()

    asyncio.run(run())
