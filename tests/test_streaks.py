from datetime import UTC, date, datetime, timedelta

from daily_games.models import Game
from daily_games.storage import Store
from daily_games.streaks import (
    streak_lengths,
    streak_pause_days,
    streak_reactions,
    streak_summaries,
)


def test_streaks_count_once_per_day_and_survive_open_day():
    first = date(2026, 11, 13)
    days = {first, first + timedelta(days=1), first + timedelta(days=3)}
    assert streak_lengths(days, first + timedelta(days=1)) == {"current": 2, "best": 2}
    assert streak_lengths(days, first + timedelta(days=2)) == {"current": 2, "best": 2}
    assert streak_lengths(days, first + timedelta(days=3)) == {"current": 1, "best": 2}
    assert streak_lengths(days, first + timedelta(days=5)) == {"current": 0, "best": 2}


def test_game_streaks_include_failures_but_not_missing_games():
    first = date(2026, 11, 13)
    snapshots = [
        {
            "day": first.isoformat(),
            "rows": [{"user_id": 7, "games": {"timeguessr": {"solved": True}}}],
        },
        {
            "day": (first + timedelta(days=1)).isoformat(),
            "rows": [{"user_id": 7, "games": {"metazooa": {"solved": False}}}],
        },
    ]
    summary = streak_summaries(snapshots, first + timedelta(days=2))[7]
    assert summary["all"] == {"current": 2, "best": 2}
    assert summary["timeguessr"] == {"current": 0, "best": 1}
    assert summary["metazooa"] == {"current": 1, "best": 1}
    assert summary["sizeitup"] == {"current": 0, "best": 0}


def test_long_outage_survives_restart_and_short_restart_does_not_pause_dates(store, config):
    offline = datetime(2026, 11, 26, 19, tzinfo=UTC)
    store.record_bot_online(offline - timedelta(minutes=3))
    store.record_bot_online(offline)
    assert streak_pause_days(store.db, config, date.max) == set()
    path = store.db.execute("PRAGMA database_list").fetchone()[2]
    reopened = Store(path)
    try:
        # Midnight Berlin on the 29th. That date starts after the outage.
        resumed = datetime(2026, 11, 28, 23, tzinfo=UTC)
        reopened.record_bot_online(resumed)
        reopened.record_bot_online(resumed + timedelta(seconds=30))
        assert streak_pause_days(store.db, config, date.max) == {
            date(2026, 11, 26),
            date(2026, 11, 27),
            date(2026, 11, 28),
        }
    finally:
        reopened.close()


def test_outage_preserves_runs_and_counts_accepted_play(store, config):
    first = date(2026, 11, 19)
    days = {first, first + timedelta(days=2), first + timedelta(days=4)}
    pauses = {first + timedelta(days=offset) for offset in (1, 2, 3)}
    assert streak_lengths(days, first + timedelta(days=4), paused_days=pauses) == {
        "current": 3,
        "best": 3,
    }
    rotation = store.rotation(config.guild_id)
    assert streak_lengths(
        days, first + timedelta(days=6), rotation, Game.METAZOOA, paused_days=pauses
    ) == {"current": 0, "best": 3}


def test_streak_reaction_milestones():
    assert streak_reactions(0) == []
    assert streak_reactions(1) == ["🔥", "1️⃣"]
    assert streak_reactions(9) == ["🔥", "9️⃣"]
    assert streak_reactions(10) == streak_reactions(24) == ["🔥", "🔟"]
    assert streak_reactions(25) == streak_reactions(49) == ["🔥", "💎"]
    assert streak_reactions(50) == streak_reactions(99) == ["🔥", "🏆"]
    assert streak_reactions(100) == ["🔥", "💯"]
