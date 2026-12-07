"""Server and DM settings panels and scanlator channel overrides."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable
from difflib import get_close_matches
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import discord

from ...checks import can_manage_guild, resolve_member
from ...db.dm_settings import DmSettings, DmSettingsStore
from ...db.guild_settings import GuildSettings, GuildSettingsStore
from .. import emojis
from .base import (
    LIST_MAX,
    BaseLayoutView,
    footer_section,
    safe_truncate,
    small_separator,
)
from .error import build_success_view
from .notification_buttons import UPDATE_BUTTON_KEYS, UPDATE_BUTTON_LABELS
from .settings_forms import (
    NSFW_MODES,
    ChannelsRolesForm,
    NotificationSettingsForm,
    ScanlatorOverrideForm,
)

_log = logging.getLogger(__name__)

_REQUIRED_GUILD_PERMS = discord.Permissions(
    manage_roles=True,
    send_messages=True,
    embed_links=True,
    attach_files=True,
    use_external_emojis=True,
)
_REQUIRED_CHANNEL_PERMS = discord.Permissions(
    send_messages=True,
    embed_links=True,
    attach_files=True,
    use_external_emojis=True,
)


def collect_warnings(
    settings: GuildSettings | None,
    guild: discord.Guild,
    me: discord.Member,
) -> list[str]:
    warnings: list[str] = []

    missing_guild = [
        name.replace("_", " ").title()
        for name, has_it in me.guild_permissions
        if getattr(_REQUIRED_GUILD_PERMS, name, False) and not has_it
    ]
    if missing_guild:
        warnings.append(
            f"{emojis.ERROR} Bot missing guild permissions: `{', '.join(missing_guild)}`"
        )

    if settings is None:
        return warnings

    for attr, label in (
        ("notifications_channel_id", "Notifications channel"),
        ("system_alerts_channel_id", "System alerts channel"),
    ):
        ch_id = getattr(settings, attr)
        if not ch_id:
            continue
        ch = guild.get_channel(ch_id)
        if ch is None:
            warnings.append(f"{emojis.WARNING} {label} not found — it may have been deleted.")
        elif isinstance(ch, discord.TextChannel):
            my_perms = ch.permissions_for(me)
            missing = [
                name.replace("_", " ").title()
                for name, has_it in my_perms
                if getattr(_REQUIRED_CHANNEL_PERMS, name, False) and not has_it
            ]
            if missing:
                warnings.append(
                    f"{emojis.ERROR} Missing permissions in {ch.mention}: `{', '.join(missing)}`"
                )

    for attr, label in (
        ("default_ping_role_id", "Default ping role"),
        ("bot_manager_role_id", "Bot manager role"),
    ):
        role_id = getattr(settings, attr)
        if not role_id:
            continue
        role = guild.get_role(role_id)
        if role is None:
            warnings.append(f"{emojis.WARNING} {label} not found — it may have been deleted.")
        elif role.managed:
            warnings.append(
                f"{emojis.WARNING} {label} is bot-managed and cannot be assigned by this bot."
            )
        elif role >= me.top_role:
            warnings.append(
                f"{emojis.WARNING} {label} is higher than the bot's top role — "
                "the bot can't assign it."
            )

    return warnings


_MANAGE_SETTINGS = (
    "You need the **Manage Server** permission (or the configured bot manager role) "
    "to edit server settings."
)


_MANAGE_OVERRIDES = "You need the **Manage Server** permission to edit scanlator overrides."


def can_edit_settings(member: discord.Member | None, settings: GuildSettings | None) -> bool:
    if can_manage_guild(member):
        return True
    manager_role_id = settings.bot_manager_role_id if settings else None
    return bool(member and manager_role_id and any(r.id == manager_role_id for r in member.roles))


def _guild_defaults(guild_id: int) -> GuildSettings:
    return GuildSettings(
        guild_id=guild_id,
        notifications_channel_id=None,
        system_alerts_channel_id=None,
        default_ping_role_id=None,
        bot_manager_role_id=None,
        paid_chapter_notifs=True,
        auto_create_role=False,
        update_buttons=frozenset(UPDATE_BUTTON_KEYS),
        updated_at="",
    )


def _dm_defaults(user_id: int) -> DmSettings:
    return DmSettings(
        user_id=user_id,
        notifications_enabled=True,
        paid_chapter_notifs=True,
        update_buttons=frozenset(UPDATE_BUTTON_KEYS),
        updated_at="",
    )


def _settings_button(
    label: str,
    callback: Callable[[discord.Interaction], Awaitable[None]],
    *,
    emoji: str,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
) -> discord.ui.Button:
    button = discord.ui.Button(label=label, emoji=emoji, style=style)
    button.callback = callback
    return button


def _bool_emoji(value: bool) -> str:
    return emojis.CHECK if value else emojis.ERROR


def _enabled(value: bool) -> str:
    return f"{_bool_emoji(value)} {'On' if value else 'Off'}"


def _channel(channel_id: int | None) -> str:
    return f"<#{channel_id}>" if channel_id else "Not set"


def _role(role_id: int | None) -> str:
    return f"<@&{role_id}>" if role_id else "Not set"


def _notifications_summary(settings: GuildSettings | DmSettings) -> str:
    buttons = ", ".join(
        UPDATE_BUTTON_LABELS[key][0] for key in UPDATE_BUTTON_KEYS if key in settings.update_buttons
    )
    return (
        f"**Paid chapters** • {_enabled(settings.paid_chapter_notifs)}\n"
        f"**Group chapter releases** • {_enabled(settings.group_chapter_notifications)}\n"
        f"**Chapter update buttons** • {buttons or 'Off'}\n"
        f"**NSFW cover spoilers** • {NSFW_MODES[settings.nsfw_spoiler_mode][0]}"
    )


def _closed_view(bot: Any) -> discord.ui.LayoutView:
    view = BaseLayoutView(timeout=None)
    view.add_item(
        discord.ui.Container(
            discord.ui.TextDisplay("## Settings closed"),
            small_separator(),
            footer_section(bot),
        )
    )
    return view


class SettingsLayoutView(BaseLayoutView):
    """Render current guild settings and launch their forms."""

    def __init__(
        self,
        bot: Any,
        guild_id: int,
        settings: GuildSettings | None,
        scanlator_overrides: list[dict],
        *,
        save_lock: asyncio.Lock | None = None,
    ) -> None:
        super().__init__(invoker_id=None, lock=False, timeout=2 * 24 * 60 * 60)
        self._bot = bot
        self._guild_id = guild_id
        self._store = GuildSettingsStore(bot.db)
        self._save_lock = save_lock if save_lock is not None else asyncio.Lock()
        self._settings = settings
        self._scanlator_overrides = scanlator_overrides
        self._warnings: list[str] = []
        self._confirming_delete = False
        self._rebuild()

    def set_warnings(self, warnings: list[str]) -> None:
        self._warnings = warnings
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.guild_id != self._guild_id:
            return False
        member = resolve_member(interaction)
        if can_manage_guild(member):
            return True
        if can_edit_settings(member, await self._store.get(self._guild_id)):
            return True
        await interaction.response.send_message(_MANAGE_SETTINGS, ephemeral=True)
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        settings = self._settings or _guild_defaults(self._guild_id)
        accent = discord.Colour.blurple()
        if self._confirming_delete or any(w.startswith(emojis.ERROR) for w in self._warnings):
            accent = discord.Colour.red()
        elif self._warnings:
            accent = discord.Colour.gold()
        container = discord.ui.Container(
            discord.ui.TextDisplay("## ⚙️ Server Settings"),
            small_separator(),
            discord.ui.TextDisplay(
                "### 🛠️ Channels & Roles\n"
                f"**Chapter updates channel** • {_channel(settings.notifications_channel_id)}\n"
                f"**System alerts channel** • {_channel(settings.system_alerts_channel_id)}\n"
                f"**Default ping role** • {_role(settings.default_ping_role_id)}\n"
                f"**Bot manager role** • {_role(settings.bot_manager_role_id)}\n"
                f"**Auto-create ping roles** • {_enabled(settings.auto_create_role)}"
            ),
            small_separator(),
            discord.ui.TextDisplay(f"### 🔔 Notifications\n{_notifications_summary(settings)}"),
            small_separator(),
            discord.ui.TextDisplay(
                f"**📡 Scanlator channel overrides** • {len(self._scanlator_overrides)}"
            ),
            accent_colour=accent,
        )
        if self._warnings:
            container.add_item(small_separator())
            container.add_item(
                discord.ui.TextDisplay(
                    f"**{emojis.WARNING} Warnings**\n" + "\n".join(self._warnings)
                )
            )
        container.add_item(small_separator())
        if self._confirming_delete:
            container.add_item(
                discord.ui.TextDisplay(
                    "**Delete server config?**\nThis resets server settings and removes scanlator channel overrides."
                )
            )
            container.add_item(
                discord.ui.ActionRow(
                    _settings_button(
                        "Delete Config",
                        self._delete_config,
                        emoji="🗑️",
                        style=discord.ButtonStyle.danger,
                    ),
                    _settings_button("Cancel", self._cancel_delete, emoji="↩️"),
                )
            )
        else:
            container.add_item(
                discord.ui.ActionRow(
                    _settings_button(
                        "Channels & Roles",
                        self._open_channels_roles,
                        emoji="🛠️",
                        style=discord.ButtonStyle.primary,
                    ),
                    _settings_button(
                        "Notifications",
                        self._open_notifications,
                        emoji="🔔",
                        style=discord.ButtonStyle.primary,
                    ),
                    _settings_button(
                        "Scanlator Channels", self._open_scanlator_channels, emoji="📡"
                    ),
                )
            )
            container.add_item(
                discord.ui.ActionRow(
                    _settings_button("Close", self._close, emoji="✖️"),
                    _settings_button(
                        "Delete Config",
                        self._confirm_delete,
                        emoji="🗑️",
                        style=discord.ButtonStyle.danger,
                    ),
                )
            )
        container.add_item(footer_section(self._bot))
        self.add_item(container)

    async def _refresh(self, interaction: discord.Interaction) -> None:
        if not interaction.response.is_done():
            await interaction.response.defer()
        await self._load_and_rebuild(interaction.guild)
        await interaction.edit_original_response(view=self)

    async def _load_and_rebuild(self, guild: discord.Guild | None) -> None:
        self._settings = await self._store.get(self._guild_id)
        self._scanlator_overrides = await self._store.list_scanlator_channels(self._guild_id)
        me = guild.me if guild else None
        self._warnings = collect_warnings(self._settings, guild, me) if guild and me else []
        self._rebuild()

    async def _open_channels_roles(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.send_modal(
            ChannelsRolesForm(
                interaction.user.id,
                self._settings or _guild_defaults(self._guild_id),
                guild,
                partial(self._save_settings, had_settings=self._settings is not None),
            )
        )

    async def _open_notifications(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            NotificationSettingsForm(
                interaction.user.id,
                self._settings or _guild_defaults(self._guild_id),
                partial(self._save_settings, had_settings=self._settings is not None),
            )
        )

    async def _save_settings(
        self, interaction: discord.Interaction, changes: dict[str, Any], *, had_settings: bool
    ) -> None:
        await interaction.response.defer()
        async with self._save_lock:
            current = await self._store.get(self._guild_id)
            if interaction.guild_id != self._guild_id or not can_edit_settings(
                resolve_member(interaction), current
            ):
                await interaction.followup.send(_MANAGE_SETTINGS, ephemeral=True)
                return
            saved = not had_settings or current is not None
            if changes:
                saved = await self._store.patch(
                    self._guild_id, changes, allow_create=not had_settings and current is None
                )
            if not saved:
                await interaction.followup.send(
                    "The server config was deleted. Reopen /settings to start again.",
                    ephemeral=True,
                )
                return
            await self._load_and_rebuild(interaction.guild)
            await interaction.edit_original_response(view=self)

    async def _open_scanlator_channels(self, interaction: discord.Interaction) -> None:
        can_edit = can_manage_guild(resolve_member(interaction))
        await interaction.response.defer()
        overrides = await self._store.list_scanlator_channels(self._guild_id)
        view = ScanlatorChannelsLayoutView(
            self._bot, self._guild_id, overrides, parent=self, can_edit=can_edit
        )
        await interaction.edit_original_response(view=view)

    async def _close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=_closed_view(self._bot))

    async def _confirm_delete(self, interaction: discord.Interaction) -> None:
        self._confirming_delete = True
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def _cancel_delete(self, interaction: discord.Interaction) -> None:
        self._confirming_delete = False
        await self._refresh(interaction)

    async def _delete_config(self, interaction: discord.Interaction) -> None:
        if not self._confirming_delete:
            await interaction.response.defer()
            return
        await interaction.response.defer()
        async with self._save_lock:
            current = await self._store.get(self._guild_id)
            if not self._confirming_delete:
                return
            if not can_edit_settings(resolve_member(interaction), current):
                await interaction.followup.send(_MANAGE_SETTINGS, ephemeral=True)
                return
            # The scanlator rows are removed by the guild settings foreign key.
            await self._bot.db.execute(
                "DELETE FROM guild_settings WHERE guild_id = ?", (self._guild_id,)
            )
            self._confirming_delete = False
            await interaction.edit_original_response(
                view=build_success_view(
                    title="Config deleted",
                    description="The server config has been deleted.",
                    bot=self._bot,
                )
            )


def _website_token(value: str) -> str:
    return " ".join(value.casefold().split())


def _website_name_letters(value: str) -> str:
    return "".join(character for character in value if character.isalnum())


def _website_host(value: str) -> str | None:
    if not value or any(character.isspace() for character in value):
        return None
    try:
        url = urlsplit(value if "://" in value else f"//{value}")
        if url.scheme not in ("", "http", "https") or url.username is not None:
            return None
        host = (url.hostname or "").rstrip(".").removeprefix("www.").casefold()
    except ValueError:
        return None
    return host or None


def _match_website(website: str, catalog: list[dict]) -> str:
    names: dict[str, set[str]] = defaultdict(set)
    hosts: dict[str, set[str]] = defaultdict(set)
    for item in catalog:
        key = str(item.get("key") or item.get("website_key") or "").strip()
        if not key:
            continue
        names[_website_token(key)].add(key)
        for field in ("name", "display_name"):
            name = _website_token(str(item.get(field) or ""))
            if name:
                names[name].add(key)
        for field in ("base_url", "domain", "hostname", "format_url"):
            host = _website_host(str(item.get(field) or "").strip())
            if host:
                hosts[host].add(key)

    token = _website_token(website)
    host = _website_host(website) or token
    matches = names.get(token, set()) | hosts.get(host, set())
    if not matches and (spelling := _website_name_letters(token)):
        matches = {
            key
            for name, keys in names.items()
            if _website_name_letters(name) == spelling
            for key in keys
        }
    if len(matches) == 1:
        return next(iter(matches))
    if matches:
        choices = ", ".join(sorted(matches)[:5])
        raise ValueError(
            f"That matches multiple websites ({choices}). Enter a unique website key or domain."
        )

    near_matches = get_close_matches(host, names.keys() | hosts.keys(), n=5, cutoff=0.65)
    suggestions = sorted(
        {key for match in near_matches for key in names.get(match, set()) | hosts.get(match, set())}
    )[:3]
    if suggestions:
        choices = ", ".join(suggestions)
        raise ValueError(f"That website isn't supported. Did you mean {choices}?")
    raise ValueError(
        "That website isn't supported. Use /supported_websites to find its name or key."
    )


class ScanlatorChannelsLayoutView(BaseLayoutView):
    def __init__(
        self,
        bot: Any,
        guild_id: int,
        overrides: list[dict],
        *,
        parent: SettingsLayoutView,
        can_edit: bool = True,
    ) -> None:
        super().__init__(invoker_id=None, lock=False, timeout=2 * 24 * 60 * 60)
        self._bot = bot
        self._guild_id = guild_id
        self._overrides = overrides
        self._parent = parent
        self._can_edit = can_edit
        self._config_exists = parent._settings is not None or bool(overrides)
        self._store = GuildSettingsStore(bot.db)
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        keys = sorted(self._overrides, key=lambda row: row["website_key"].casefold())
        routes = "\n".join(
            f"• **{row['website_key']}** → {_channel(row['channel_id'])}" for row in keys
        )
        container = discord.ui.Container(
            discord.ui.TextDisplay("## 📡 Scanlator Channels"),
            small_separator(),
            discord.ui.TextDisplay(
                safe_truncate(routes, LIST_MAX) or "No scanlator channel overrides are configured."
            ),
            accent_colour=discord.Colour.teal(),
        )
        if not self._can_edit:
            container.add_item(
                discord.ui.TextDisplay(
                    "-# Editing overrides requires the Manage Server permission."
                )
            )
        container.add_item(small_separator())
        row = discord.ui.ActionRow()
        if self._can_edit:
            row.add_item(
                _settings_button(
                    "Set Override",
                    self._open_set_form,
                    emoji="➕",
                    style=discord.ButtonStyle.primary,
                )
            )
            if self._overrides:
                row.add_item(
                    _settings_button(
                        "Remove Override",
                        self._open_remove_form,
                        emoji="🗑️",
                        style=discord.ButtonStyle.danger,
                    )
                )
        row.add_item(_settings_button("Back", self._on_back, emoji="↩️"))
        container.add_item(row)
        container.add_item(footer_section(self._bot))
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not self._can_edit:
            return await self._parent.interaction_check(interaction)
        if interaction.guild_id != self._guild_id:
            return False
        if can_manage_guild(resolve_member(interaction)):
            return True
        await interaction.response.send_message(_MANAGE_OVERRIDES, ephemeral=True)
        return False

    async def _open_set_form(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ScanlatorOverrideForm(interaction.user.id, self._apply_override)
        )

    async def _open_remove_form(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            ScanlatorOverrideForm(interaction.user.id, self._apply_override, remove=True)
        )

    async def _website_catalog(self) -> list[dict]:
        async def load() -> list[dict]:
            data = await self._bot.crawler.request("supported_websites")
            return data.get("websites") or []

        ttl = self._bot.config.supported_websites_cache.ttl_seconds
        return await self._bot.websites_cache.get_or_set("websites_full", load, ttl)

    async def _apply_override(
        self, interaction: discord.Interaction, website: str, channel_id: int | None
    ) -> None:
        await interaction.response.defer()
        if (
            not self._can_edit
            or interaction.guild_id != self._guild_id
            or not can_manage_guild(resolve_member(interaction))
        ):
            await interaction.followup.send(_MANAGE_OVERRIDES, ephemeral=True)
            return

        key = None
        if channel_id is not None:
            try:
                catalog = await self._website_catalog()
            except Exception:
                _log.exception("Failed to load supported websites for a scanlator override")
                catalog = []
            if not catalog:
                await interaction.followup.send(
                    "Could not load supported websites. Try again later.", ephemeral=True
                )
                return
            try:
                key = _match_website(website, catalog)
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return

        async with self._parent._save_lock:
            if channel_id is None:
                overrides = await self._store.list_scanlator_channels(self._guild_id)
                matches = [
                    row["website_key"]
                    for row in overrides
                    if _website_token(row["website_key"]) == _website_token(website)
                ]
                if len(matches) != 1:
                    if website in matches:
                        matches = [website]
                    else:
                        await interaction.followup.send(
                            "Use an exact website key from Scanlator Channels to remove its override.",
                            ephemeral=True,
                        )
                        return
                await self._store.clear_scanlator_channel(self._guild_id, matches[0])
            elif key is not None:
                if self._config_exists and await self._store.get(self._guild_id) is None:
                    await interaction.followup.send(
                        "The server config was deleted. Reopen /settings to start again.",
                        ephemeral=True,
                    )
                    return
                await self._store.set_scanlator_channel(self._guild_id, key, channel_id)
                self._config_exists = True
            self._overrides = await self._store.list_scanlator_channels(self._guild_id)
            self._rebuild()
            await interaction.edit_original_response(view=self)

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._parent._refresh(interaction)


class DmSettingsLayoutView(BaseLayoutView):
    def __init__(self, bot: Any, user_id: int, *, save_lock: asyncio.Lock | None = None) -> None:
        super().__init__(invoker_id=user_id, timeout=2 * 24 * 60 * 60)
        self._bot = bot
        self._user_id = user_id
        self._store = DmSettingsStore(bot.db)
        self._save_lock = save_lock if save_lock is not None else asyncio.Lock()
        self._settings = _dm_defaults(user_id)

    async def initialize(self) -> None:
        self._settings = await self._store.get(self._user_id) or _dm_defaults(self._user_id)
        self._rebuild()

    def _rebuild(self) -> None:
        self.clear_items()
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay("## 💬 DM Settings"),
                small_separator(),
                discord.ui.TextDisplay(
                    f"**DM notifications** • {_enabled(self._settings.notifications_enabled)}\n"
                    f"{_notifications_summary(self._settings)}"
                ),
                small_separator(),
                discord.ui.ActionRow(
                    _settings_button(
                        "Edit DM Settings",
                        self._open_form,
                        emoji="✏️",
                        style=discord.ButtonStyle.primary,
                    ),
                    _settings_button("Close", self._close, emoji="✖️"),
                ),
                footer_section(self._bot),
                accent_colour=discord.Colour.purple(),
            )
        )

    async def _open_form(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            NotificationSettingsForm(interaction.user.id, self._settings, self._save_settings)
        )

    async def _close(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=_closed_view(self._bot))

    async def _save_settings(
        self, interaction: discord.Interaction, changes: dict[str, Any]
    ) -> None:
        await interaction.response.defer()
        if interaction.user.id != self._user_id or interaction.guild_id is not None:
            await interaction.followup.send(
                "Open /settings in a DM to edit your DM settings.", ephemeral=True
            )
            return
        ok, _ = await self._bot.premium.is_premium(
            user_id=self._user_id, guild_id=None, interaction=interaction, dm_only=True
        )
        if not ok:
            await interaction.followup.send(
                "DM settings require premium. Use /patreon for details.", ephemeral=True
            )
            return
        async with self._save_lock:
            if changes:
                await self._store.patch(self._user_id, changes)
            await self.initialize()
            await interaction.edit_original_response(view=self)
