"""Loads every cog through discord.py, the way the bot does at startup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, PropertyMock, patch

from manhwa_bot.bot import ManhwaBot
from manhwa_bot.cogs import COGS
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool

from .test_bot_skeleton import _make_bot


def test_every_cog_loads_and_the_departure_check_runs(tmp_path) -> None:
    async def run() -> None:
        pool = await DbPool.open(str(tmp_path / "bot.db"))
        try:
            await apply_pending(pool)
            await GuildSettingsStore(pool).set_notifications_channel(111, 1)
            bot = _make_bot()
            bot.db = pool
            bot.crawler.request = AsyncMock(return_value={})  # type: ignore[method-assign]
            bot.wait_until_ready = AsyncMock()  # type: ignore[method-assign]
            servers = PropertyMock(return_value=[SimpleNamespace(id=222)])
            with patch.object(ManhwaBot, "guilds", servers):
                for path in COGS:
                    await bot.load_extension(path)
                assert set(bot.extensions) == set(COGS)
                for _ in range(100):
                    rows = await pool.fetchall("SELECT guild_id FROM departed_guilds")
                    if rows:
                        break
                    await asyncio.sleep(0.02)
                assert [row["guild_id"] for row in rows] == [111]
                for path in COGS:
                    await bot.unload_extension(path)
        finally:
            await pool.close()

    asyncio.run(run())
