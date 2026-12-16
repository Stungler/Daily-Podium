"""Read-only competition queries shared by Discord and both dashboards."""

import json
import sqlite3
from datetime import date, datetime

from .models import Game, ServerConfig, Submission
from .presentation import make_snapshot
from .rotation import Rotation


def config_from_row(row: sqlite3.Row) -> ServerConfig:
    columns = row.keys()
    return ServerConfig(
        row["guild_id"],
        row["input_channel_id"],
        row["output_channel_id"],
        row["timezone"],
        row["cutoff"],
        row["scoring"],
        date.fromisoformat(row["started_day"]),
        row["language"] if "language" in columns else "en",
        row["announcement_style"] if "announcement_style" in columns else "standard",
    )


def submission_from_row(row: sqlite3.Row) -> Submission:
    return Submission(
        row["guild_id"],
        row["user_id"],
        row["display_name"],
        Game(row["game"]),
        row["puzzle"],
        date.fromisoformat(row["day"]),
        row["score"],
        bool(row["solved"]),
        row["message_id"],
        row["channel_id"],
        datetime.fromisoformat(row["submitted_at"]),
        row["elapsed_seconds"] if "elapsed_seconds" in row.keys() else None,
    )


def snapshot_for(
    db: sqlite3.Connection, cfg: ServerConfig, day: date, rotation: Rotation | None = None
) -> tuple[dict, sqlite3.Row | None]:
    """Return frozen points when available, plus the posting record for the caller."""
    lineup = (rotation or Rotation(db, cfg.guild_id)).games_on(day)
    saved = db.execute(
        "SELECT * FROM boards WHERE guild_id=? AND day=?", (cfg.guild_id, day.isoformat())
    ).fetchone()
    if saved:
        try:
            snapshot = json.loads(saved["snapshot"])
            snapshot.setdefault("lineup", list(lineup))
            return snapshot, saved
        except json.JSONDecodeError as exc:
            raise sqlite3.DatabaseError("Invalid saved board.") from exc
    return make_snapshot(results_for(db, cfg.guild_id, day), day, cfg, lineup), None


def results_for(db: sqlite3.Connection, guild_id: int, day: date) -> list[Submission]:
    rows = db.execute(
        "SELECT * FROM submissions WHERE guild_id=? AND day=? AND voided=0 "
        "ORDER BY submitted_at, message_id",
        (guild_id, day.isoformat()),
    )
    return [submission_from_row(row) for row in rows]


def frozen_boards(
    db: sqlite3.Connection, guild_id: int, through: date, start: date = date.min
) -> list[dict]:
    rows = db.execute(
        "SELECT snapshot FROM boards WHERE guild_id=? AND day BETWEEN ? AND ? ORDER BY day",
        (guild_id, start.isoformat(), through.isoformat()),
    )
    try:
        return [json.loads(row[0]) for row in rows]
    except json.JSONDecodeError as exc:
        raise sqlite3.DatabaseError("Invalid frozen board.") from exc
