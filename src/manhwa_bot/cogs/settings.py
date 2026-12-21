"""Settings cog — /settings command with ephemeral SettingsLayoutView."""

from __future__ import annotations

import asyncio
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from ..checks import resolve_member
from ..db.guild_settings import GuildSettingsStore
from ..ui.components.settings import (
    DmSettingsLayoutView,
    SettingsLayoutView,
    can_edit_settings,
    collect_warnings,
)


class SettingsCog(commands.Cog, name="Settings"):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot
        self._store = GuildSettingsStore(bot.db)  # type: ignore[attr-defined]
        self._save_lock = asyncio.Lock()

    @app_commands.command(
        name="settings",
        description="View and Edit the server/DM settings.",
    )
    async def settings(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await self._handle_dm(interaction)
            return
        await self._handle_guild(interaction)

    async def _handle_guild(self, interaction: discord.Interaction) -> None:
        guild_id = interaction.guild_id
        guild = interaction.guild
        if guild_id is None or guild is None:
            await interaction.response.send_message(
                "This command needs a server context.", ephemeral=True
            )
            return

        gs = await self._store.get(guild_id)
        if not can_edit_settings(resolve_member(interaction), gs):
            await interaction.response.send_message(
                "You need the **Manage Server** permission (or the configured bot "
                "manager role) to edit server settings.",
                ephemeral=True,
            )
            return
        scanlator_overrides = await self._store.list_scanlator_channels(guild_id)

        view = SettingsLayoutView(
            self.bot, guild_id, gs, scanlator_overrides, save_lock=self._save_lock
        )
        if guild.me is not None:
            view.set_warnings(collect_warnings(gs, guild, guild.me))

        await interaction.response.send_message(view=view, ephemeral=True)

    async def _handle_dm(self, interaction: discord.Interaction) -> None:
        bot: Any = self.bot
        ok, reason = await bot.premium.is_premium(
            user_id=interaction.user.id,
            guild_id=None,
            interaction=interaction,
            dm_only=True,
        )
        if not ok:
            await interaction.response.send_message(
                "DM settings require premium. Use `/patreon` for details."
                if reason is None
                else f"DM settings require premium ({reason}). Use `/patreon` for details.",
                ephemeral=True,
            )
            return

        view = DmSettingsLayoutView(bot, interaction.user.id, save_lock=self._save_lock)
        await view.initialize()
        await interaction.response.send_message(view=view, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(SettingsCog(bot))
