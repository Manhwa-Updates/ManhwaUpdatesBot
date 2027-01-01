"""Reports the bot's server count to its top.gg listing."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import aiohttp
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from ..bot import ManhwaBot

_log = logging.getLogger(__name__)

METRICS_URL = "https://top.gg/api/v1/projects/@me/metrics"
_TIMEOUT = aiohttp.ClientTimeout(total=15)


class TopggCog(commands.Cog, name="Top.gg"):
    def __init__(self, bot: ManhwaBot) -> None:
        self.bot = bot
        self._token = bot.config.topgg_token

    async def cog_load(self) -> None:
        if self._token:
            self._report.start()
        else:
            _log.info("TOPGG_TOKEN is not set, so the server count is not sent to top.gg")

    async def cog_unload(self) -> None:
        self._report.cancel()

    @tasks.loop(minutes=30)
    async def _report(self) -> None:
        try:
            await self.report()
        except Exception:
            # An error that escapes would stop the loop until the next restart.
            _log.exception("sending the server count to top.gg failed")

    @_report.before_loop
    async def _wait_until_ready(self) -> None:
        await self.bot.wait_until_ready()

    async def report(self) -> None:
        count = len(self.bot.guilds)
        if not count:
            _log.warning("no servers are loaded, so top.gg was not updated")
            return
        async with (
            aiohttp.ClientSession(timeout=_TIMEOUT) as session,
            session.patch(
                METRICS_URL,
                json={"server_count": count},
                headers={"Authorization": f"Bearer {self._token}"},
            ) as response,
        ):
            if response.status >= 400:
                _log.warning("top.gg refused the server count (HTTP %s)", response.status)
                return
        _log.info("sent the server count to top.gg: %s", count)


async def setup(bot: ManhwaBot) -> None:
    await bot.add_cog(TopggCog(bot))
