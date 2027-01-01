"""The server count sent to top.gg."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from aiohttp import web

from manhwa_bot.cogs import topgg
from manhwa_bot.cogs.topgg import TopggCog


def _report(monkeypatch, *, servers, status=204):
    received = []

    async def handler(request):
        received.append((request.headers["Authorization"], await request.json()))
        return web.Response(status=status)

    async def go():
        app = web.Application()
        app.router.add_patch("/metrics", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            port = runner.addresses[0][1]
            monkeypatch.setattr(topgg, "METRICS_URL", f"http://127.0.0.1:{port}/metrics")
            await TopggCog(_bot("secret", servers)).report()
        finally:
            await runner.cleanup()

    asyncio.run(go())
    return received


def _bot(token, servers=0):
    return SimpleNamespace(config=SimpleNamespace(topgg_token=token), guilds=[object()] * servers)


def test_sends_the_server_count(monkeypatch):
    assert _report(monkeypatch, servers=3) == [("Bearer secret", {"server_count": 3})]


def test_never_reports_zero_servers(monkeypatch):
    assert _report(monkeypatch, servers=0) == []


def test_refusal_is_logged_without_the_token(monkeypatch, caplog):
    _report(monkeypatch, servers=3, status=401)
    assert "HTTP 401" in caplog.text
    assert "secret" not in caplog.text


def test_does_nothing_without_a_token():
    async def go():
        cog = TopggCog(_bot(""))
        await cog.cog_load()
        return cog._report.is_running()

    assert asyncio.run(go()) is False
