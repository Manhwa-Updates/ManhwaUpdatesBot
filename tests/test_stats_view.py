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


def test_status_prioritizes_failed_checks_and_labels_homepage_evidence() -> None:
    view = build_status_view(
        [
            {"display_name": "Manga Reader", "state": "check_failed", "http_status": 522},
            {"display_name": "Manga Plus", "state": "reachable"},
            {"display_name": "Old Site", "state": "disabled"},
        ]
    )
    text = _collect_text(view)
    assert "1 failed check" in text
    assert "1 homepage reachable" in text
    assert "1 disabled" in text
    assert "Manga Reader" in text
    assert "HTTP 522" in text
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

    # All seven count metrics are present.
    for label in (
        "bookmarks",
        "tracked",
        "subscriptions",
        "series",
        "websites",
        "servers",
        "users",
    ):
        assert label in text, f"missing metric label: {label}"

    # Values render (thousands separators are fine).
    assert "1,234" in text
    assert "2,345" in text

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
                "state": "check_failed",
                "http_status": 403,
            },
            {
                "website_key": "asura",
                "state": "scrape_ok",
            },
        ],
    )
    text = _collect_text(view)
    assert "comix" in text
    assert "HTTP 403" in text
    assert "1 recent scrape successes" in text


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


def test_stats_shows_crawler_health_before_metrics() -> None:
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
    assert text.index("Website status") < text.index("Library")
