"""Native Discord forms used by the server and DM settings panels."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from ...db.dm_settings import DmSettings
from ...db.guild_settings import ALERTS_OFF, GuildSettings
from .notification_buttons import UPDATE_BUTTON_KEYS, UPDATE_BUTTON_LABELS

_SaveSettings = Callable[[discord.Interaction, dict[str, Any]], Awaitable[None]]
_SaveOverride = Callable[[discord.Interaction, str, int | None], Awaitable[None]]
_log = logging.getLogger(__name__)

NSFW_MODES = {
    "always": ("Always spoiler", "Hide every NSFW cover behind a spoiler."),
    "nsfw_channel_aware": ("Only outside NSFW channels", "Show covers in age-restricted channels."),
    "never": ("Never spoiler", "Always show NSFW covers unblurred."),
}


class _OwnedModal(discord.ui.Modal):
    def __init__(self, title: str, user_id: int) -> None:
        super().__init__(title=title, timeout=600)
        self._user_id = user_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._user_id:
            return True
        await interaction.response.send_message(
            "This form belongs to another user.", ephemeral=True
        )
        return False

    def to_components(self) -> list[dict[str, Any]]:
        components = super().to_components()
        for label in components:
            # Discord accepts disabled only on message selects. discord.py includes it by default.
            label["component"].pop("disabled", None)
        return components

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        _log.error("Settings form submission failed", exc_info=error)
        message = (
            "Could not finish the settings update. Run /settings to check your saved settings."
        )
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


class _SettingsForm(_OwnedModal):
    def __init__(
        self, title: str, user_id: int, initial: GuildSettings | DmSettings, save: _SaveSettings
    ) -> None:
        super().__init__(title, user_id)
        self._initial = initial
        self._save = save

    def _submitted_values(self, interaction: discord.Interaction) -> dict[str, Any]:
        raise NotImplementedError

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            values = self._submitted_values(interaction)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        changes = {
            key: value for key, value in values.items() if value != getattr(self._initial, key)
        }
        await self._save(interaction, changes)


class ChannelsRolesForm(_SettingsForm):
    def __init__(
        self, user_id: int, initial: GuildSettings, guild: discord.Guild, save: _SaveSettings
    ) -> None:
        super().__init__("🛠️ Channels & Roles", user_id, initial, save)
        self._guild_id = guild.id
        self._channels = {}
        self._roles = {}

        for attr, label, hint in (
            (
                "notifications_channel_id",
                "Chapter updates channel",
                "Leave blank to clear this channel.",
            ),
            (
                "system_alerts_channel_id",
                "System alerts channel",
                "Leave blank to use the chapter updates channel.",
            ),
        ):
            existing_id = getattr(initial, attr)
            current = guild.get_channel(existing_id) if existing_id else None
            select = discord.ui.ChannelSelect(
                min_values=0,
                required=False,
                channel_types=[discord.ChannelType.text],
                default_values=(
                    [current]
                    if current is not None and current.type == discord.ChannelType.text
                    else []
                ),
            )
            self._channels[attr] = select
            self.add_item(discord.ui.Label(text=label, description=hint, component=select))

        for attr, label in (
            ("default_ping_role_id", "Default ping role"),
            ("bot_manager_role_id", "Bot manager role"),
        ):
            existing_id = getattr(initial, attr)
            current = guild.get_role(existing_id) if existing_id else None
            select = discord.ui.RoleSelect(
                min_values=0, required=False, default_values=[current] if current else []
            )
            self._roles[attr] = select
            self.add_item(
                discord.ui.Label(
                    text=label, description="Leave blank to clear this role.", component=select
                )
            )

        # A form holds five fields at most, so these two switches share one.
        self._switches = discord.ui.CheckboxGroup(
            required=False,
            min_values=0,
            max_values=2,
            options=[
                discord.CheckboxGroupOption(
                    value="auto_create_role",
                    label="Auto-create ping roles",
                    description="Create a role when /track new is used without a ping role.",
                    default=initial.auto_create_role,
                ),
                discord.CheckboxGroupOption(
                    value="alerts_off",
                    label="Turn off system alerts",
                    description="Stop announcements about the bot. Chapter updates still arrive.",
                    default=initial.system_alerts_channel_id == ALERTS_OFF,
                ),
            ],
        )
        self.add_item(discord.ui.Label(text="Options", component=self._switches))

    def _submitted_values(self, interaction: discord.Interaction) -> dict[str, Any]:
        guild = interaction.guild
        if guild is None or guild.id != self._guild_id:
            raise ValueError("Open this form from /settings in the server you want to edit.")
        values: dict[str, Any] = {"auto_create_role": "auto_create_role" in self._switches.values}
        for attr, select in self._channels.items():
            channel = select.values[0] if select.values else None
            if channel is not None and getattr(channel, "type", None) != discord.ChannelType.text:
                raise ValueError("Pick a text channel from this server.")
            values[attr] = channel.id if channel else None
        if "alerts_off" in self._switches.values:
            values["system_alerts_channel_id"] = ALERTS_OFF
        for attr, select in self._roles.items():
            role = select.values[0] if select.values else None
            if role is not None:
                if not isinstance(role, discord.Role):
                    raise ValueError("Pick a role from this server.")
                if role.id != getattr(self._initial, attr):
                    if role.managed:
                        raise ValueError(f"`{role.name}` is managed by Discord. Pick another role.")
                    if guild.me is not None and role >= guild.me.top_role:
                        raise ValueError(f"`{role.name}` is at or above the bot's top role.")
            values[attr] = role.id if role else None
        return values


class NotificationSettingsForm(_SettingsForm):
    def __init__(
        self, user_id: int, initial: GuildSettings | DmSettings, save: _SaveSettings
    ) -> None:
        is_dm = isinstance(initial, DmSettings)
        super().__init__(
            "💬 DM Settings" if is_dm else "🔔 Chapter Notifications", user_id, initial, save
        )
        delivery_options = [
            ("paid_chapter_notifs", "Paid chapters", "Notify for paid or locked releases."),
            (
                "group_chapter_notifications",
                "Group chapter releases",
                "Send one alert for chapters released together.",
            ),
        ]
        if is_dm:
            delivery_options.insert(
                0, ("notifications_enabled", "DM notifications", "Send chapter updates in DMs.")
            )
        self._delivery = discord.ui.CheckboxGroup(
            required=False,
            min_values=0,
            max_values=len(delivery_options),
            options=[
                discord.CheckboxGroupOption(
                    value=key, label=label, description=description, default=getattr(initial, key)
                )
                for key, label, description in delivery_options
            ],
        )
        self._buttons = discord.ui.CheckboxGroup(
            required=False,
            min_values=0,
            max_values=len(UPDATE_BUTTON_KEYS),
            options=[
                discord.CheckboxGroupOption(
                    value=key,
                    label=UPDATE_BUTTON_LABELS[key][0],
                    description=UPDATE_BUTTON_LABELS[key][2],
                    default=key in initial.update_buttons,
                )
                for key in UPDATE_BUTTON_KEYS
            ],
        )
        self._spoilers = discord.ui.RadioGroup(
            options=[
                discord.RadioGroupOption(
                    value=key,
                    label=label,
                    description=description,
                    default=key == initial.nsfw_spoiler_mode,
                )
                for key, (label, description) in NSFW_MODES.items()
            ],
        )
        self.add_item(discord.ui.Label(text="Chapter notifications", component=self._delivery))
        self.add_item(
            discord.ui.Label(
                text="Chapter update buttons",
                description="Uncheck every option to hide all buttons.",
                component=self._buttons,
            )
        )
        self.add_item(discord.ui.Label(text="NSFW cover spoilers", component=self._spoilers))

    def _submitted_values(self, interaction: discord.Interaction) -> dict[str, Any]:
        mode = self._spoilers.value
        if mode not in NSFW_MODES:
            raise ValueError("Choose how to display NSFW covers.")
        return {
            **{
                option.value: option.value in self._delivery.values
                for option in self._delivery.options
            },
            "update_buttons": frozenset(
                key for key in self._buttons.values if key in UPDATE_BUTTON_KEYS
            ),
            "nsfw_spoiler_mode": mode,
        }


class ScanlatorOverrideForm(_OwnedModal):
    def __init__(self, user_id: int, save: _SaveOverride, *, remove: bool = False) -> None:
        super().__init__(
            "🗑️ Remove Scanlator Override" if remove else "📡 Set Scanlator Override", user_id
        )
        self._save = save
        self._website = discord.ui.TextInput(
            required=True,
            max_length=240,
            placeholder="Website key" if remove else "Website key, name, or domain",
        )
        self.add_item(
            discord.ui.Label(
                text="Website",
                description=(
                    "Enter the website key shown on the Scanlator Channels page."
                    if remove
                    else "Find the supported website names with /supported_websites."
                ),
                component=self._website,
            )
        )
        self._destination: discord.ui.ChannelSelect | None = None
        if not remove:
            self._destination = discord.ui.ChannelSelect(
                required=True, channel_types=[discord.ChannelType.text], min_values=1, max_values=1
            )
            self.add_item(discord.ui.Label(text="Destination channel", component=self._destination))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        website = self._website.value.strip()
        if not website:
            await interaction.response.send_message("Enter a website to continue.", ephemeral=True)
            return

        channel_id = None
        if self._destination is not None:
            channel = next(iter(self._destination.values), None)
            if (
                getattr(channel, "type", None) != discord.ChannelType.text
                or getattr(channel, "guild_id", None) != interaction.guild_id
            ):
                await interaction.response.send_message(
                    "Pick a text channel from this server.", ephemeral=True
                )
                return
            channel_id = channel.id
        await self._save(interaction, website, channel_id)
