from __future__ import annotations

from manhwa_bot.ui.components.help import build_stats_view, build_status_view


def _collect_text(view) -> str:
    out: list[str] = []

    def walk(item) -> None:
        content = getattr(item, "content", None)
        if isinstance(content, str):
            out.append(content)
        for child in getattr(item, "children", None) or []:
            walk(child)

    for child in view.children:
        walk(child)
    return "\n".join(out)


def test_status_names_the_fault_of_each_broken_website() -> None:
    view = build_status_view(
        [
            {"display_name": "Manga Reader", "state": "schema"},
            {"display_name": "Manga Plus", "state": "partly"},
            {"display_name": "Old Site", "state": "disabled"},
        ]
    )
    text = _collect_text(view)
    assert "1 not working" in text
    assert "1 partly working" in text
    assert "1 disabled" in text
    assert "Manga Reader" in text
    assert "needs a fix on our side" in text
    assert "Old Site" not in text


def test_status_feed_failure_is_visible() -> None:
    assert "unavailable" in _collect_text(build_status_view(None)).lower()


def test_stats_view_renders_readable_metrics_and_timestamps() -> None:
    view = build_stats_view(
        bookmarks_count=1234,
        tracks_count=567,
        subs_count=89,
        manhwa_count=2345,
        websites_count=42,
        guilds_count=1011,
        users_count=890,
        start_unix=1000,
        bot_created_unix=2000,
        bot=None,
    )
    text = _collect_text(view)

    assert "```" not in text

    for metric in (
        "**1,234** bookmarks",
        "**567** series tracked in servers",
        "**89** subscriptions",
        "**2,345** series",
        "**42** supported websites",
        "**1,011** servers",
        "**890** users",
    ):
        assert metric in text

    # Uptime / Born stay as relative timestamps (cannot live inside a code block).
    assert "<t:1000:R>" in text
    assert "<t:2000:R>" in text


def test_stats_view_renders_website_health_when_provided() -> None:
    view = build_stats_view(
        bookmarks_count=1,
        tracks_count=1,
        subs_count=1,
        manhwa_count=1,
        websites_count=1,
        guilds_count=1,
        users_count=1,
        start_unix=1,
        bot_created_unix=2,
        bot=None,
        website_health=[
            {
                "website_key": "comix",
                "state": "blocked",
            },
            {
                "website_key": "asura",
                "state": "working",
            },
        ],
    )
    text = _collect_text(view)
    assert "comix" in text
    assert "blocking the bot" in text
    assert "1 working" in text


def test_stats_view_reports_website_health_when_unavailable() -> None:
    view = build_stats_view(
        bookmarks_count=1,
        tracks_count=1,
        subs_count=1,
        manhwa_count=1,
        websites_count=1,
        guilds_count=1,
        users_count=1,
        start_unix=1,
        bot_created_unix=2,
        bot=None,
    )
    text = _collect_text(view)
    assert "Website status is temporarily unavailable." in text


def test_stats_shows_top_counts_then_website_status_then_library() -> None:
    view = build_stats_view(
        bookmarks_count=1,
        tracks_count=22,
        subs_count=333,
        manhwa_count=4444,
        websites_count=5,
        guilds_count=66,
        users_count=777,
        start_unix=1,
        bot_created_unix=2,
        bot=None,
    )
    text = _collect_text(view)
    assert text.index("**66** servers") < text.index("Website status") < text.index("Library")
    assert text.index("**777** users") < text.index("Website status")
