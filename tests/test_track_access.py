"""Who may use /track in a server."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import discord
import pytest

from manhwa_bot.checks import TrackingDenied
from manhwa_bot.cogs.tracking import TrackingCog
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool

MANAGER_ROLE = 77
MANAGE_ROLES = discord.Permissions(manage_roles=True)
NONE = discord.Permissions.none()


def _role(permissions: discord.Permissions) -> Any:
    everyone = SimpleNamespace(permissions=discord.Permissions(view_channel=True))
    return SimpleNamespace(permissions=permissions, guild=SimpleNamespace(default_role=everyone))


def _allowed(
    tmp_path: Any,
    command: str,
    permissions: discord.Permissions,
    *,
    roles: list[int],
    dm: bool = False,
    **options: Any,
) -> bool:
    """Run the same access check that discord.py runs before a command."""
    member = create_autospec(discord.Member, instance=True)
    member.guild_permissions = permissions
    member.roles = [SimpleNamespace(id=role) for role in roles]
    given = {"delete_role": None, "ping_role": None, "role": None, **options}
    interaction = SimpleNamespace(
        user=member,
        guild=None if dm else SimpleNamespace(id=1),
        guild_id=None if dm else 1,
        namespace=SimpleNamespace(**given),
    )

    async def run() -> bool:
        pool = await DbPool.open(str(tmp_path / "test.db"))
        try:
            await apply_pending(pool)
            await GuildSettingsStore(pool).set_bot_manager_role(1, MANAGER_ROLE)
            cog = TrackingCog(SimpleNamespace(db=pool))  # type: ignore[arg-type]
            group = next(c for c in cog.get_app_commands() if c.name == "track")
            return await group.get_command(command)._check_can_run(interaction)
        except TrackingDenied:
            return False
        finally:
            await pool.close()

    return asyncio.run(run())


@pytest.mark.parametrize("command", ["new", "update", "remove", "list"])
def test_managers_only_in_servers(tmp_path: Any, command: str) -> None:
    assert _allowed(tmp_path, command, NONE, roles=[MANAGER_ROLE])
    assert _allowed(tmp_path, command, MANAGE_ROLES, roles=[])
    assert _allowed(tmp_path, command, discord.Permissions(manage_guild=True), roles=[])
    assert not _allowed(tmp_path, command, NONE, roles=[5])
    assert _allowed(tmp_path, command, NONE, roles=[], dm=True)


def test_discord_does_not_hide_the_commands_from_bot_managers() -> None:
    assert TrackingCog.track.default_permissions is None


@pytest.mark.parametrize("option", ["ping_role", "role"])
def test_bot_managers_cannot_hand_out_permissions(tmp_path: Any, option: str) -> None:
    plain, powerful = _role(discord.Permissions(view_channel=True)), _role(MANAGE_ROLES)
    assert _allowed(tmp_path, "new", NONE, roles=[MANAGER_ROLE], **{option: plain})
    assert not _allowed(tmp_path, "new", NONE, roles=[MANAGER_ROLE], **{option: powerful})
    assert _allowed(tmp_path, "new", MANAGE_ROLES, roles=[], **{option: powerful})


def test_bot_managers_cannot_delete_roles(tmp_path: Any) -> None:
    assert not _allowed(tmp_path, "remove", NONE, roles=[MANAGER_ROLE], delete_role=True)
    assert _allowed(tmp_path, "remove", NONE, roles=[MANAGER_ROLE], delete_role=False)
    assert _allowed(tmp_path, "remove", MANAGE_ROLES, roles=[], delete_role=True)
