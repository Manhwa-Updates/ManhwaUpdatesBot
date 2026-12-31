"""What happens to a server's data after the bot leaves it."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from manhwa_bot.cogs.departures import DeparturesCog
from manhwa_bot.crawler.errors import Disconnected
from manhwa_bot.db.guild_settings import GuildSettingsStore
from manhwa_bot.db.migrate import apply_pending
from manhwa_bot.db.pool import DbPool
from manhwa_bot.db.subscriptions import SubscriptionStore
from manhwa_bot.db.tracked import TrackedStore

GONE, HERE, USER = 111, 222, 7
SERVER_TABLES = (
    "guild_settings",
    "guild_scanlator_channels",
    "tracked_in_guild",
    "subscriptions",
    "bot_created_roles",
)


def _http_error(cls, status):
    return cls(SimpleNamespace(status=status, reason="x"), {"code": 0, "message": "x"})


def _run(tmp_path, scenario):
    async def go():
        pool = await DbPool.open(str(tmp_path / "bot.db"))
        try:
            await apply_pending(pool)
            await _seed(pool)
            bot = MagicMock()
            bot.db = pool
            bot.guilds = [SimpleNamespace(id=HERE)]
            bot.crawler.request = AsyncMock(return_value={})
            bot.fetch_guild = AsyncMock(side_effect=_http_error(discord.Forbidden, 403))
            await scenario(pool, bot, DeparturesCog(bot))
        finally:
            await pool.close()

    asyncio.run(go())


async def _seed(pool):
    tracked, subs = TrackedStore(pool), SubscriptionStore(pool)
    settings = GuildSettingsStore(pool)
    for name in ("shared", "only-gone", "dm-too"):
        await tracked.upsert_series("asura", name, f"https://x/{name}", name)
    for guild in (GONE, HERE):
        await settings.set_notifications_channel(guild, guild * 10)
        await pool.execute(
            "INSERT INTO guild_scanlator_channels VALUES (?, 'asura', ?)", (guild, guild * 10)
        )
        await pool.execute(
            "INSERT INTO bot_created_roles (guild_id, role_id) VALUES (?, 5)", (guild,)
        )
        await tracked.add_to_guild(guild, "asura", "shared")
        await subs.subscribe(USER, guild, "asura", "shared")
    await tracked.add_to_guild(GONE, "asura", "only-gone")
    await tracked.add_to_guild(GONE, "asura", "dm-too")
    await tracked.add_to_dm(USER, "asura", "dm-too")
    await pool.execute(
        "INSERT INTO bookmarks (user_id, website_key, url_name, folder)"
        " VALUES (?, 'asura', 'only-gone', 'Reading')",
        (USER,),
    )


async def _rows(pool, guild_id):
    return {
        table: (
            await pool.fetchone(
                f"SELECT COUNT(*) AS n FROM {table} WHERE guild_id = ?", (guild_id,)
            )
        )["n"]
        for table in SERVER_TABLES
    }


async def _departed(pool):
    return {row["guild_id"] for row in await pool.fetchall("SELECT guild_id FROM departed_guilds")}


async def _left(pool, age):
    await pool.execute(
        "INSERT OR REPLACE INTO departed_guilds VALUES (?, datetime('now', ?))", (GONE, age)
    )


def test_leaving_keeps_data_and_rejoining_forgets_the_departure(tmp_path):
    async def scenario(pool, bot, cog):
        before = await _rows(pool, GONE)
        assert all(before.values())
        listeners = dict(cog.get_listeners())
        await listeners["on_guild_remove"](SimpleNamespace(id=GONE))
        assert await _departed(pool) == {GONE}
        await cog.clean_up()
        assert await _rows(pool, GONE) == before

        await listeners["on_guild_join"](SimpleNamespace(id=GONE))
        assert await _departed(pool) == set()
        assert await _rows(pool, GONE) == before

    _run(tmp_path, scenario)


def test_departures_missed_while_offline_are_found_and_start_counting_now(tmp_path):
    async def scenario(pool, bot, cog):
        await cog.clean_up()
        assert await _departed(pool) == {GONE}
        row = await pool.fetchone(
            "SELECT left_at > datetime('now', '-1 minute') AS recent FROM departed_guilds"
        )
        assert row["recent"]
        assert (await _rows(pool, GONE))["guild_settings"] == 1

        # A later check must not restart the six months.
        await _left(pool, "-5 months")
        await cog.clean_up()
        row = await pool.fetchone(
            "SELECT left_at < datetime('now', '-4 months') AS old FROM departed_guilds"
        )
        assert row["old"]

        # Rejoined while the bot was offline.
        bot.guilds.append(SimpleNamespace(id=GONE))
        await cog.clean_up()
        assert await _departed(pool) == set()

    _run(tmp_path, scenario)


def test_only_the_departed_servers_data_is_deleted_after_six_months(tmp_path):
    async def scenario(pool, bot, cog):
        kept = await _rows(pool, HERE)
        await _left(pool, "-7 months")
        await cog.clean_up()

        assert not any((await _rows(pool, GONE)).values())
        assert await _departed(pool) == set()
        assert await _rows(pool, HERE) == kept
        # Personal data stays: DM tracking and bookmarks.
        assert (await _rows(pool, 0))["subscriptions"] == 1
        assert (await pool.fetchone("SELECT COUNT(*) AS n FROM bookmarks"))["n"] == 1
        # Only the series nobody else tracks is dropped.
        bot.crawler.request.assert_awaited_once_with(
            "untrack_series", website_key="asura", url_name="only-gone"
        )
        names = {r["url_name"] for r in await pool.fetchall("SELECT url_name FROM tracked_series")}
        assert names == {"shared", "dm-too"}

    _run(tmp_path, scenario)


@pytest.mark.parametrize("age", ["-3 months", "-5 months"])
def test_nothing_is_deleted_before_six_months(tmp_path, age):
    async def scenario(pool, bot, cog):
        before = await _rows(pool, GONE)
        await _left(pool, age)
        await cog.clean_up()
        assert await _rows(pool, GONE) == before
        bot.fetch_guild.assert_not_awaited()

    _run(tmp_path, scenario)


@pytest.mark.parametrize(
    ("answer", "still_departed"),
    [
        (SimpleNamespace(id=GONE), False),
        (_http_error(discord.HTTPException, 500), True),
        (TimeoutError(), True),
    ],
)
def test_nothing_is_deleted_unless_discord_confirms(tmp_path, answer, still_departed):
    async def scenario(pool, bot, cog):
        before = await _rows(pool, GONE)
        await _left(pool, "-7 months")
        bot.fetch_guild = AsyncMock(side_effect=[answer])
        await cog.clean_up()
        assert await _rows(pool, GONE) == before
        assert (GONE in await _departed(pool)) is still_departed

    _run(tmp_path, scenario)


def test_an_empty_server_list_marks_nobody(tmp_path):
    async def scenario(pool, bot, cog):
        bot.guilds = []
        await _left(pool, "-7 months")
        before = await _rows(pool, GONE)
        await cog.clean_up()
        assert await _departed(pool) == {GONE}
        assert await _rows(pool, GONE) == before

    _run(tmp_path, scenario)


def test_an_unreachable_crawler_postpones_the_deletion(tmp_path):
    async def scenario(pool, bot, cog):
        await _left(pool, "-7 months")
        bot.crawler.request = AsyncMock(side_effect=Disconnected())
        await cog.clean_up()
        assert await _departed(pool) == {GONE}
        assert (await _rows(pool, GONE))["guild_settings"] == 1

        bot.crawler.request = AsyncMock(return_value={})
        await cog.clean_up()
        assert not any((await _rows(pool, GONE)).values())
        bot.crawler.request.assert_awaited_once()

    _run(tmp_path, scenario)


def test_departed_servers_are_left_out_of_announcements_and_counts(tmp_path):
    async def scenario(pool, bot, cog):
        tracked = TrackedStore(pool)
        assert await tracked.count_tracked_in_servers() == 3
        await cog.clean_up()
        targets = await GuildSettingsStore(pool).list_with_system_alerts()
        assert [target.guild_id for target in targets] == [HERE]
        assert await tracked.count_tracked_in_servers() == 1

    _run(tmp_path, scenario)
