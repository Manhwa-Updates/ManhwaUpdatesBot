"""Store for servers the bot has left, whose data is kept for a while and then deleted."""

from __future__ import annotations

from collections.abc import Collection

from .pool import DbPool

KEEP_MONTHS = 6

# guild_id 0 stands for DMs in subscriptions, which belong to a reader and not to a server.
_STORED_GUILDS = """
    SELECT guild_id FROM guild_settings
    UNION SELECT guild_id FROM tracked_in_guild
    UNION SELECT guild_id FROM bot_created_roles
    UNION SELECT guild_id FROM subscriptions WHERE guild_id > 0
"""


class DepartedGuildStore:
    def __init__(self, pool: DbPool) -> None:
        self._pool = pool

    async def mark_left(self, guild_id: int) -> None:
        """Record a departure. One that is already recorded keeps its date."""
        await self._pool.execute(
            "INSERT OR IGNORE INTO departed_guilds (guild_id) VALUES (?)", (guild_id,)
        )

    async def clear(self, guild_id: int) -> None:
        await self._pool.execute("DELETE FROM departed_guilds WHERE guild_id = ?", (guild_id,))

    async def sync(self, present: Collection[int]) -> None:
        """Catch joins and departures that happened while the bot was offline."""
        stored = {row["guild_id"] for row in await self._pool.fetchall(_STORED_GUILDS)}
        departed = {
            row["guild_id"]
            for row in await self._pool.fetchall("SELECT guild_id FROM departed_guilds")
        }
        for guild_id in departed.intersection(present):
            await self.clear(guild_id)
        for guild_id in stored.difference(present, departed):
            await self.mark_left(guild_id)

    async def list_expired(self) -> list[int]:
        rows = await self._pool.fetchall(
            "SELECT guild_id FROM departed_guilds WHERE left_at <= datetime('now', ?)",
            (f"-{KEEP_MONTHS} months",),
        )
        return [row["guild_id"] for row in rows]

    async def list_series_only_here(self, guild_id: int) -> list[tuple[str, str]]:
        """Series that no other server, and nobody in DMs, tracks."""
        rows = await self._pool.fetchall(
            """
            SELECT website_key, url_name FROM tracked_in_guild AS t
            WHERE guild_id = ?1
              AND NOT EXISTS (
                SELECT 1 FROM tracked_in_guild AS o
                WHERE o.website_key = t.website_key AND o.url_name = t.url_name
                  AND o.guild_id <> ?1)
              AND NOT EXISTS (
                SELECT 1 FROM subscriptions AS s
                WHERE s.website_key = t.website_key AND s.url_name = t.url_name
                  AND s.guild_id = 0)
            """,
            (guild_id,),
        )
        return [(row["website_key"], row["url_name"]) for row in rows]

    async def delete_data(self, guild_id: int) -> None:
        """Delete everything saved for a server. The departure goes last, so a failure is retried."""
        for table in (
            "tracked_in_guild",
            "subscriptions",
            "bot_created_roles",
            "guild_scanlator_channels",
            "guild_settings",
        ):
            await self._pool.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,))
        await self._pool.execute(
            "DELETE FROM migration_resolutions WHERE scope = 'guild_tracking' AND owner_id = ?",
            (guild_id,),
        )
        await self.clear(guild_id)
