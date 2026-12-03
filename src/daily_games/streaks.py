"""Participation streaks from accepted competition dates, independent of scoring."""

import json
import sqlite3
from collections.abc import Set
from datetime import date, datetime, timedelta

from .calendar import active_day
from .models import Game, ServerConfig
from .rotation import Rotation

STREAK_DIGITS = ("0️⃣", "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣")


def streak_reactions(length: int) -> list[str]:
    if length < 1:
        return []
    if length < 10:
        marker = STREAK_DIGITS[length]
    elif length < 25:
        marker = "🔟"
    elif length < 50:
        marker = "💎"
    elif length < 100:
        marker = "🏆"
    else:
        marker = "💯"
    return ["🔥", marker]


def streak_lengths(
    days: set[date],
    as_of: date,
    rotation: Rotation | None = None,
    game: Game | None = None,
    *,
    paused_days: Set[date] = frozenset(),
) -> dict[str, int]:
    """Keep yesterday's run current while today's competition is still open."""
    relevant = sorted(day for day in days if day <= as_of)
    pauses = sorted(paused_days)
    best = run = 0
    previous = None

    def scheduled(start: date, end: date) -> bool:
        return start <= end and (
            rotation is None or game is None or rotation.includes_between(game, start, end)
        )

    def missed(after: date, before: date) -> bool:
        if (before - after).days <= 1:
            return False
        start, end = after + timedelta(days=1), before - timedelta(days=1)
        for pause in pauses:
            if pause < start:
                continue
            if pause > end:
                break
            if scheduled(start, pause - timedelta(days=1)):
                return True
            start = pause + timedelta(days=1)
        return scheduled(start, end)

    for day in relevant:
        run = run + 1 if previous and not missed(previous, day) else 1
        best = max(best, run)
        previous = day
    current = run if previous and not missed(previous, as_of) else 0
    return {"current": current, "best": best}


def streak_summaries(
    snapshots: list[dict],
    as_of: date,
    rotation: Rotation | None = None,
    *,
    paused_days: Set[date] = frozenset(),
) -> dict[int, dict[str, dict[str, int]]]:
    """Summarize combined and per-game days from immutable or provisional boards."""
    days: dict[int, dict[str, set[date]]] = {}
    for snapshot in snapshots:
        day = date.fromisoformat(snapshot["day"])
        if day > as_of:
            continue
        for row in snapshot["rows"]:
            player = days.setdefault(row["user_id"], {"all": set()})
            player["all"].add(day)
            for game in Game:
                if game.value in row["games"]:
                    player.setdefault(game.value, set()).add(day)
    return {
        user_id: {
            key: streak_lengths(
                player.get(key, set()),
                as_of,
                rotation,
                None if key == "all" else Game(key),
                paused_days=paused_days,
            )
            for key in ("all", *(game.value for game in Game))
        }
        for user_id, player in days.items()
    }


def streak_pause_days(db: sqlite3.Connection, config: ServerConfig, through: date) -> set[date]:
    """Resolve stored outages into the competition's local dates."""
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='streak_outages'"
    ).fetchone():
        return set()
    pauses = set()
    for offline, online in db.execute("SELECT offline_at, online_at FROM streak_outages"):
        start = max(config.started_day, active_day(datetime.fromisoformat(offline), config))
        last_offline = datetime.fromisoformat(online) - timedelta(microseconds=1)
        end = min(through, active_day(last_offline, config))
        pauses.update(
            date.fromordinal(day) for day in range(start.toordinal(), end.toordinal() + 1)
        )
    return pauses


def completed_day_anchor(day: date) -> date:
    """The day after a final board, capped at the date type's upper bound."""
    return day + timedelta(days=1) if day < date.max else day


def server_streak_snapshots(db: sqlite3.Connection, guild_id: int, through: date) -> list[dict]:
    """Read all frozen boards for one server without changing stored snapshots."""
    snapshots = []
    for row in db.execute(
        "SELECT snapshot FROM boards WHERE guild_id=? AND day<=? ORDER BY day",
        (guild_id, through.isoformat()),
    ):
        try:
            snapshots.append(json.loads(row["snapshot"]))
        except json.JSONDecodeError as exc:
            raise sqlite3.DatabaseError("Invalid frozen board.") from exc
    return snapshots


def row_streak(summaries: dict, user_id: int, game: Game | None) -> dict[str, int]:
    key = game.value if game else "all"
    return summaries.get(user_id, {}).get(key, {"current": 0, "best": 0})
