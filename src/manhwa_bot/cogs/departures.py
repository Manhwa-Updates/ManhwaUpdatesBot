"""Keeps a server's data for six months after the bot leaves it, then deletes it."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord.ext import commands, tasks

from ..crawler.errors import CrawlerError, Disconnected, RequestTimeout
from ..db.departed_guilds import DepartedGuildStore
from ..db.tracked import TrackedStore

if TYPE_CHECKING:
    from ..bot import ManhwaBot

_log = logging.getLogger(__name__)


class DeparturesCog(commands.Cog, name="Departures"):
    def __init__(self, bot: ManhwaBot) -> None:
        self.bot = bot
        self._departed = DepartedGuildStore(bot.db)
        self._tracked = TrackedStore(bot.db)

    async def cog_load(self) -> None:
        self._daily.start()

    async def cog_unload(self) -> None:
        self._daily.cancel()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self._departed.mark_left(guild.id)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._departed.clear(guild.id)

    @tasks.loop(hours=24)
    async def _daily(self) -> None:
        try:
            await self.clean_up()
        except Exception:
            # An error that escapes would stop the loop until the next restart.
            _log.exception("cleaning up departed servers failed")

    @_daily.before_loop
    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def clean_up(self) -> None:
        present = {guild.id for guild in self.bot.guilds}
        if not present:
            _log.warning("no servers are loaded, so departed servers were not checked")
            return
        await self._departed.sync(present)
        for guild_id in await self._departed.list_expired():
            if not await self._confirmed_gone(guild_id):
                continue
            try:
                await self._delete(guild_id)
            except Disconnected, RequestTimeout:
                _log.warning("crawler unavailable, departed servers will be deleted tomorrow")
                return

    async def _confirmed_gone(self, guild_id: int) -> bool:
        """Ask Discord directly, because deleting can't be undone."""
        try:
            await self.bot.fetch_guild(guild_id, with_counts=False)
        except discord.Forbidden, discord.NotFound:
            return True
        except discord.HTTPException, aiohttp.ClientError, TimeoutError:
            _log.warning("could not check departed server %s, trying again tomorrow", guild_id)
            return False
        await self._departed.clear(guild_id)
        return False

    async def _delete(self, guild_id: int) -> None:
        for website_key, url_name in await self._departed.list_series_only_here(guild_id):
            try:
                await self.bot.crawler.request(
                    "untrack_series", website_key=website_key, url_name=url_name
                )
            except Disconnected, RequestTimeout:
                raise
            except CrawlerError:
                _log.exception("untrack_series failed for %s:%s", website_key, url_name)
            await self._tracked.delete_series(website_key, url_name)
        await self._departed.delete_data(guild_id)
        _log.info("deleted the data of departed server %s", guild_id)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(DeparturesCog(bot))  # type: ignore[arg-type]
