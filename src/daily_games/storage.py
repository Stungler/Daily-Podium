"""Small, indexed SQLite operations for a single bot process."""

import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .models import Game, ServerConfig, Submission
from .queries import config_from_row, frozen_boards, results_for
from .rotation import Rotation, validate_lineup
from .wiki_daily import route_key


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve() if str(path) != ":memory:" else None
        if self.path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
            INSERT OR IGNORE INTO schema_version VALUES (1);
            CREATE TABLE IF NOT EXISTS servers (
                guild_id INTEGER PRIMARY KEY,
                input_channel_id INTEGER NOT NULL,
                output_channel_id INTEGER NOT NULL,
                timezone TEXT NOT NULL,
                cutoff TEXT NOT NULL,
                scoring TEXT NOT NULL,
                started_day TEXT NOT NULL,
                cursor INTEGER,
                language TEXT NOT NULL DEFAULT 'en',
                announcement_style TEXT NOT NULL DEFAULT 'standard'
            );
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                user_id INTEGER NOT NULL,
                display_name TEXT NOT NULL,
                game TEXT NOT NULL,
                puzzle TEXT NOT NULL,
                day TEXT NOT NULL,
                score INTEGER,
                solved INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                channel_id INTEGER NOT NULL,
                submitted_at TEXT NOT NULL,
                elapsed_seconds INTEGER,
                voided INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS submission_puzzle
                ON submissions(guild_id, user_id, game, puzzle) WHERE voided=0;
            CREATE UNIQUE INDEX IF NOT EXISTS submission_day
                ON submissions(guild_id, user_id, game, day) WHERE voided=0;
            CREATE INDEX IF NOT EXISTS submissions_board ON submissions(guild_id, day);
            CREATE TABLE IF NOT EXISTS boards (
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                day TEXT NOT NULL,
                output_channel_id INTEGER NOT NULL,
                snapshot TEXT NOT NULL,
                attempted_at TEXT,
                message_id INTEGER,
                PRIMARY KEY(guild_id, day)
            );
            CREATE TABLE IF NOT EXISTS board_details (
                guild_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                payload TEXT NOT NULL,
                thread_id INTEGER,
                attempted_at TEXT,
                retry_at TEXT,
                complete INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(guild_id, day),
                FOREIGN KEY(guild_id, day) REFERENCES boards(guild_id, day)
            );
            INSERT OR IGNORE INTO schema_version VALUES (2);
            CREATE TABLE IF NOT EXISTS weekly_announcements (
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                day TEXT NOT NULL,
                output_channel_id INTEGER NOT NULL,
                attempted_at TEXT NOT NULL,
                message_id INTEGER,
                PRIMARY KEY(guild_id, day)
            );
            CREATE TABLE IF NOT EXISTS daily_prompts (
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                day TEXT NOT NULL,
                output_channel_id INTEGER NOT NULL,
                attempted_at TEXT,
                retry_at TEXT,
                message_id INTEGER,
                announcement_style TEXT NOT NULL DEFAULT 'standard',
                PRIMARY KEY(guild_id, day)
            );
            INSERT OR IGNORE INTO schema_version VALUES (3);
            CREATE TABLE IF NOT EXISTS puzzle_dates (
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                game TEXT NOT NULL,
                puzzle TEXT NOT NULL,
                day TEXT NOT NULL,
                PRIMARY KEY(guild_id, game, puzzle),
                UNIQUE(guild_id, game, day)
            );
            CREATE TABLE IF NOT EXISTS result_modes (
                guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                effective_day TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('channel', 'thread', 'panel')),
                PRIMARY KEY(guild_id, effective_day)
            );
            CREATE TABLE IF NOT EXISTS game_rotations (
                guild_id INTEGER NOT NULL,
                effective_day TEXT NOT NULL,
                games TEXT,
                PRIMARY KEY (guild_id, effective_day)
            );
            CREATE TABLE IF NOT EXISTS wiki_routes (
                day TEXT PRIMARY KEY,
                route TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bot_availability (
                id INTEGER PRIMARY KEY CHECK(id = 1),
                last_online TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS streak_outages (
                offline_at TEXT PRIMARY KEY,
                online_at TEXT NOT NULL CHECK(online_at > offline_at)
            );
            CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                detail TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
        """)
        # Upgrade installs that created daily_prompts before retry scheduling existed.
        prompt_columns = {row[1] for row in self.db.execute("PRAGMA table_info(daily_prompts)")}
        server_columns = {row[1] for row in self.db.execute("PRAGMA table_info(servers)")}
        if "weekly_ping" not in server_columns:
            self.db.execute("ALTER TABLE servers ADD COLUMN weekly_ping INTEGER NOT NULL DEFAULT 1")
        if "language" not in server_columns:
            self.db.execute("ALTER TABLE servers ADD COLUMN language TEXT NOT NULL DEFAULT 'en'")
        if "announcement_style" not in server_columns:
            self.db.execute(
                "ALTER TABLE servers ADD COLUMN announcement_style TEXT NOT NULL DEFAULT 'standard'"
            )
        if "retry_at" not in prompt_columns:
            self.db.execute("ALTER TABLE daily_prompts ADD COLUMN retry_at TEXT")
        for column, definition in (
            ("thread_id", "INTEGER"),
            ("thread_cursor", "INTEGER"),
            ("linked", "INTEGER NOT NULL DEFAULT 0"),
            ("morning_updated", "INTEGER NOT NULL DEFAULT 0"),
            ("header_updated", "INTEGER NOT NULL DEFAULT 0"),
            ("guide_message_id", "INTEGER"),
            ("guide_pinned", "INTEGER NOT NULL DEFAULT 0"),
            ("announcement_style", "TEXT NOT NULL DEFAULT 'standard'"),
            ("pinned", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in prompt_columns:
                self.db.execute(f"ALTER TABLE daily_prompts ADD COLUMN {column} {definition}")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (4)")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (5)")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (6)")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(submissions)")}
        if "elapsed_seconds" not in columns:
            self.db.execute("ALTER TABLE submissions ADD COLUMN elapsed_seconds INTEGER")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (7)")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (8)")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (9)")
        if not self.db.execute("SELECT 1 FROM schema_version WHERE version=10").fetchone():
            with self.db:
                self.db.execute("ALTER TABLE result_modes RENAME TO previous_result_modes")
                self.db.execute("""
                    CREATE TABLE result_modes (
                        guild_id INTEGER NOT NULL REFERENCES servers(guild_id),
                        effective_day TEXT NOT NULL,
                        mode TEXT NOT NULL CHECK(mode IN ('channel', 'thread', 'panel')),
                        PRIMARY KEY(guild_id, effective_day)
                    )
                """)
                self.db.execute("INSERT INTO result_modes SELECT * FROM previous_result_modes")
                self.db.execute("DROP TABLE previous_result_modes")
                self.db.execute("INSERT INTO schema_version VALUES (10)")
        self.db.execute("INSERT OR IGNORE INTO schema_version VALUES (11)")
        self.db.commit()

    def close(self):
        self.db.close()

    def record_bot_online(self, now: datetime) -> None:
        """Save the last connected time and persist any long outage on reconnection."""
        now = now.astimezone(UTC)
        with self.db:
            row = self.db.execute("SELECT last_online FROM bot_availability WHERE id=1").fetchone()
            if row is not None:
                last_online = datetime.fromisoformat(row[0])
                if now <= last_online:
                    return
                if now - last_online >= timedelta(days=1):
                    self.db.execute(
                        "INSERT OR IGNORE INTO streak_outages(offline_at,online_at) VALUES (?,?)",
                        (row[0], now.isoformat()),
                    )
            self.db.execute(
                "INSERT INTO bot_availability VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET last_online=excluded.last_online",
                (now.isoformat(),),
            )

    def config(self, guild_id: int) -> ServerConfig | None:
        row = self.db.execute("SELECT * FROM servers WHERE guild_id=?", (guild_id,)).fetchone()
        return config_from_row(row) if row else None

    def configs(self) -> list[ServerConfig]:
        return [config_from_row(row) for row in self.db.execute("SELECT * FROM servers")]

    def configure(self, config: ServerConfig, actor_id: int):
        old = self.config(config.guild_id)
        if old:
            timing_changed = (old.timezone, old.cutoff, old.scoring) != (
                config.timezone,
                config.cutoff,
                config.scoring,
            )
            used = self.db.execute(
                "SELECT 1 FROM submissions WHERE guild_id=? LIMIT 1", (config.guild_id,)
            ).fetchone()
            if timing_changed and (used or self.has_boards(config.guild_id)):
                raise ValueError(
                    "Timezone, cutoff and scoring are locked after competition data exists. "
                    "This protects existing standings; channel settings can still change."
                )
        with self.db:
            self.db.execute(
                """
                INSERT INTO servers (
                    guild_id, input_channel_id, output_channel_id, timezone, cutoff, scoring,
                    started_day, language, announcement_style
                ) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    cursor=CASE WHEN input_channel_id!=excluded.input_channel_id
                        THEN NULL ELSE cursor END,
                    input_channel_id=excluded.input_channel_id,
                    output_channel_id=excluded.output_channel_id,
                    timezone=excluded.timezone, cutoff=excluded.cutoff, scoring=excluded.scoring,
                    started_day=excluded.started_day,
                    language=excluded.language,
                    announcement_style=excluded.announcement_style
            """,
                (
                    config.guild_id,
                    config.input_channel_id,
                    config.output_channel_id,
                    config.timezone,
                    config.cutoff,
                    config.scoring,
                    (old.started_day if old else config.started_day).isoformat(),
                    config.language,
                    config.announcement_style,
                ),
            )
            self._audit(config.guild_id, actor_id, "configure", str(config))

    def set_presentation(self, guild_id: int, actor_id: int, *, language=None, style=None):
        if language is not None and language not in {"en", "de"}:
            raise ValueError("Choose en or de.")
        if style is not None and style not in {"standard", "compact"}:
            raise ValueError("Choose standard or compact.")
        if self.config(guild_id) is None:
            raise ValueError("Configure this server first.")
        with self.db:
            if language is not None:
                self.db.execute(
                    "UPDATE servers SET language=? WHERE guild_id=?", (language, guild_id)
                )
            if style is not None:
                self.db.execute(
                    "UPDATE servers SET announcement_style=? WHERE guild_id=?", (style, guild_id)
                )
            self._audit(guild_id, actor_id, "presentation", f"language={language} style={style}")

    def has_boards(self, guild_id: int) -> bool:
        return (
            self.db.execute("SELECT 1 FROM boards WHERE guild_id=? LIMIT 1", (guild_id,)).fetchone()
            is not None
        )

    def mode_for_day(self, guild_id: int, day: date) -> str:
        row = self.db.execute(
            "SELECT mode FROM result_modes WHERE guild_id=? AND effective_day<=? "
            "ORDER BY effective_day DESC LIMIT 1",
            (guild_id, day.isoformat()),
        ).fetchone()
        return row[0] if row else "channel"

    def set_result_mode(self, guild_id: int, day: date, mode: str, actor_id: int):
        if mode not in ("channel", "thread", "panel"):
            raise ValueError("Choose panel, channel, or thread mode.")
        with self.db:
            self.db.execute(
                "INSERT INTO result_modes(guild_id,effective_day,mode) VALUES (?,?,?) "
                "ON CONFLICT(guild_id,effective_day) DO UPDATE SET mode=excluded.mode",
                (guild_id, day.isoformat(), mode),
            )
            self._audit(guild_id, actor_id, "result_mode", f"{mode} from {day}")

    def rotation(self, guild_id: int = 0) -> Rotation:
        return Rotation(self.db, guild_id)

    def set_rotation(self, guild_id: int, day: date, games, actor_id: int):
        if guild_id == 0 and games is None:
            raise ValueError("The global lineup cannot inherit.")
        payload = json.dumps(validate_lineup(games)) if games is not None else None
        with self.db:
            self.db.execute(
                "INSERT INTO game_rotations VALUES (?,?,?) "
                "ON CONFLICT(guild_id,effective_day) DO UPDATE SET games=excluded.games",
                (guild_id, day.isoformat(), payload),
            )
            self._audit(guild_id, actor_id, "game_rotation", f"{day}: {payload or 'inherit'}")

    def wiki_route(self, day: date) -> str | None:
        row = self.db.execute("SELECT route FROM wiki_routes WHERE day=?", (day.isoformat(),))
        item = row.fetchone()
        return item[0] if item else None

    def register_wiki_route(self, day: date, start: str, target: str, actor_id: int | None = None):
        if not all(part.strip() and len(part) <= 300 for part in (start, target)):
            raise ValueError("Provide two article titles of at most 300 characters each.")
        key = route_key(start, target)
        with self.db:
            existing = self.wiki_route(day)
            if existing is not None and existing != key:
                raise ValueError("A different Wiki Game route is already registered for that day.")
            self.db.execute(
                "INSERT OR IGNORE INTO wiki_routes VALUES (?,?)", (day.isoformat(), key)
            )
            if actor_id is not None and existing is None:
                self._audit(0, actor_id, "wiki_route", day.isoformat())

    def submission_for_message(
        self, guild_id: int, user_id: int, game: Game, message_id: int
    ) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT day, solved, voided FROM submissions "
            "WHERE guild_id=? AND user_id=? AND game=? AND message_id=?",
            (guild_id, user_id, game.value, message_id),
        ).fetchone()

    def insert(self, result: Submission) -> bool:
        # A voided message must not resurrect when history is replayed.
        if self.submission_for_message(
            result.guild_id, result.user_id, result.game, result.message_id
        ):
            return False
        with self.db:
            cursor = self.db.execute(
                """
                INSERT OR IGNORE INTO submissions (
                    guild_id,user_id,display_name,game,puzzle,day,score,solved,message_id,
                    channel_id,submitted_at,elapsed_seconds
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
                (
                    result.guild_id,
                    result.user_id,
                    result.display_name,
                    result.game.value,
                    result.puzzle,
                    result.day.isoformat(),
                    result.score,
                    int(result.solved),
                    result.message_id,
                    result.channel_id,
                    result.submitted_at.isoformat(),
                    result.elapsed_seconds,
                ),
            )
        return cursor.rowcount == 1

    def results(self, guild_id: int, day: date) -> list[Submission]:
        return results_for(self.db, guild_id, day)

    def player_days(self, guild_id: int, users: list[int], through: date) -> dict[int, set[date]]:
        """Read participation for the visible players in one query."""
        days = {user: set() for user in users}
        if users:
            placeholders = ",".join("?" for _ in users)
            for user, day in self.db.execute(
                "SELECT DISTINCT user_id, day FROM submissions WHERE guild_id=? "
                f"AND day<=? AND voided=0 AND user_id IN ({placeholders})",
                (guild_id, through.isoformat(), *users),
            ):
                days[user].add(date.fromisoformat(day))
        return days

    def days_by_game(self, guild_id: int, user_id: int, through: date) -> dict[Game, set[date]]:
        days = {game: set() for game in Game}
        for game, day in self.db.execute(
            "SELECT game, day FROM submissions WHERE guild_id=? AND user_id=? "
            "AND day<=? AND voided=0",
            (guild_id, user_id, through.isoformat()),
        ):
            days[Game(game)].add(date.fromisoformat(day))
        return days

    def board(self, guild_id: int, day: date) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM boards WHERE guild_id=? AND day=?", (guild_id, day.isoformat())
        ).fetchone()

    def freeze(self, guild_id: int, day: date, channel_id: int, snapshot: dict):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO boards(guild_id,day,output_channel_id,snapshot) "
                "VALUES (?,?,?,?)",
                (guild_id, day.isoformat(), channel_id, json.dumps(snapshot)),
            )

    def mark_attempt(self, guild_id: int, day: date, now: datetime):
        with self.db:
            self.db.execute(
                "UPDATE boards SET attempted_at=? WHERE guild_id=? AND day=?",
                (now.isoformat(), guild_id, day.isoformat()),
            )

    def mark_posted(self, guild_id: int, day: date, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE boards SET message_id=? WHERE guild_id=? AND day=?",
                (message_id, guild_id, day.isoformat()),
            )

    def weekly_ping_enabled(self, guild_id: int) -> bool:
        return bool(
            self.db.execute(
                "SELECT weekly_ping FROM servers WHERE guild_id=?", (guild_id,)
            ).fetchone()[0]
        )

    def set_weekly_ping(self, guild_id: int, enabled: bool, actor_id: int):
        with self.db:
            self.db.execute(
                "UPDATE servers SET weekly_ping=? WHERE guild_id=?", (enabled, guild_id)
            )
            self._audit(guild_id, actor_id, "weekly_ping", str(enabled))

    def weekly_announcement(self, guild_id: int, day: date) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM weekly_announcements WHERE guild_id=? AND day=?",
            (guild_id, day.isoformat()),
        ).fetchone()

    def start_weekly_announcement(self, cfg: ServerConfig, day: date, now: datetime):
        with self.db:
            self.db.execute(
                "INSERT INTO weekly_announcements(guild_id, day, output_channel_id, attempted_at) "
                "VALUES (?, ?, ?, ?)",
                (cfg.guild_id, day.isoformat(), cfg.output_channel_id, now.isoformat()),
            )

    def finish_weekly_announcement(self, guild_id: int, day: date, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE weekly_announcements SET message_id=? WHERE guild_id=? AND day=?",
                (message_id, guild_id, day.isoformat()),
            )

    def prompt(self, guild_id: int, day: date) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM daily_prompts WHERE guild_id=? AND day=?",
            (guild_id, day.isoformat()),
        ).fetchone()

    def plan_prompt(
        self, guild_id: int, day: date, channel_id: int, announcement_style: str = "standard"
    ):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO daily_prompts"
                "(guild_id,day,output_channel_id,announcement_style) VALUES (?,?,?,?)",
                (guild_id, day.isoformat(), channel_id, announcement_style),
            )

    def mark_prompt_attempt(self, guild_id: int, day: date, now: datetime):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET attempted_at=? WHERE guild_id=? AND day=?",
                (now.isoformat(), guild_id, day.isoformat()),
            )

    def defer_prompt(self, guild_id: int, day: date, retry_at: datetime):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET retry_at=? WHERE guild_id=? AND day=?",
                (retry_at.isoformat(), guild_id, day.isoformat()),
            )

    def mark_prompt_posted(self, guild_id: int, day: date, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET message_id=? WHERE guild_id=? AND day=?",
                (message_id, guild_id, day.isoformat()),
            )

    def mark_prompt_thread(self, guild_id: int, day: date, thread_id: int):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET thread_id=? WHERE guild_id=? AND day=?",
                (thread_id, guild_id, day.isoformat()),
            )

    def mark_prompt_flag(self, guild_id: int, day: date, flag: str, value: bool = True):
        if flag not in ("linked", "morning_updated", "header_updated", "pinned", "guide_pinned"):
            raise ValueError("Invalid prompt flag.")
        with self.db:
            self.db.execute(
                f"UPDATE daily_prompts SET {flag}=? WHERE guild_id=? AND day=?",
                (int(value), guild_id, day.isoformat()),
            )

    def mark_prompt_guide(self, guild_id: int, day: date, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET guide_message_id=?, guide_pinned=0, morning_updated=0 "
                "WHERE guild_id=? AND day=?",
                (message_id, guild_id, day.isoformat()),
            )

    def pinned_prompts(self, guild_id: int, before: date) -> list[sqlite3.Row]:
        return list(
            self.db.execute(
                "SELECT * FROM daily_prompts WHERE guild_id=? AND day<? AND pinned=1",
                (guild_id, before.isoformat()),
            )
        )

    def prompt_for_thread(self, guild_id: int, thread_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM daily_prompts WHERE guild_id=? AND thread_id=?",
            (guild_id, thread_id),
        ).fetchone()

    def open_thread_prompts(self, guild_id: int) -> list[sqlite3.Row]:
        return list(
            self.db.execute(
                "SELECT p.* FROM daily_prompts p LEFT JOIN boards b "
                "ON b.guild_id=p.guild_id AND b.day=p.day "
                "WHERE p.guild_id=? AND p.thread_id IS NOT NULL AND b.day IS NULL "
                "ORDER BY p.day",
                (guild_id,),
            )
        )

    def advance_thread_cursor(self, guild_id: int, day: date, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE daily_prompts SET thread_cursor=MAX(COALESCE(thread_cursor,0),?) "
                "WHERE guild_id=? AND day=?",
                (message_id, guild_id, day.isoformat()),
            )

    def cursor(self, guild_id: int) -> int | None:
        row = self.db.execute("SELECT cursor FROM servers WHERE guild_id=?", (guild_id,)).fetchone()
        return row[0] if row else None

    def finalized_snapshots(self, guild_id: int, start: date, end: date) -> list[dict]:
        return frozen_boards(self.db, guild_id, end, start)

    def details(self, guild_id: int, day: date) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM board_details WHERE guild_id=? AND day=?",
            (guild_id, day.isoformat()),
        ).fetchone()

    def plan_details(self, guild_id: int, day: date, payload: dict):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO board_details(guild_id,day,payload) VALUES (?,?,?)",
                (guild_id, day.isoformat(), json.dumps(payload)),
            )

    def update_details(
        self,
        guild_id: int,
        day: date,
        *,
        thread_id=None,
        attempted_at=None,
        retry_at=None,
        complete=False,
    ):
        with self.db:
            self.db.execute(
                "UPDATE board_details SET thread_id=COALESCE(?,thread_id), "
                "attempted_at=COALESCE(attempted_at,?), retry_at=?, complete=? "
                "WHERE guild_id=? AND day=?",
                (
                    thread_id,
                    attempted_at.isoformat() if attempted_at else None,
                    retry_at.isoformat() if retry_at else None,
                    int(complete),
                    guild_id,
                    day.isoformat(),
                ),
            )

    def advance_cursor(self, guild_id: int, message_id: int):
        with self.db:
            self.db.execute(
                "UPDATE servers SET cursor=MAX(COALESCE(cursor,0),?) WHERE guild_id=?",
                (message_id, guild_id),
            )

    def override(self, guild_id: int, game: Game, puzzle: str) -> date | None:
        row = self.db.execute(
            "SELECT day FROM puzzle_dates WHERE guild_id=? AND game=? AND puzzle=?",
            (guild_id, game.value, puzzle),
        ).fetchone()
        return date.fromisoformat(row[0]) if row else None

    def puzzle_for_day(self, guild_id: int, game: Game, day: date) -> str | None:
        row = self.db.execute(
            "SELECT puzzle FROM puzzle_dates WHERE guild_id=? AND game=? AND day=?",
            (guild_id, game.value, day.isoformat()),
        ).fetchone()
        return row[0] if row else None

    def set_override(self, guild_id: int, game: Game, puzzle: str, day: date, actor_id: int):
        existing = self.override(guild_id, game, puzzle)
        if existing == day:
            return
        if self.board(guild_id, day) or (existing and self.board(guild_id, existing)):
            raise ValueError("A finalized day's puzzle mapping cannot change.")
        used = self.db.execute(
            "SELECT 1 FROM submissions WHERE guild_id=? AND game=? AND (puzzle=? OR day=?) LIMIT 1",
            (guild_id, game.value, puzzle, day.isoformat()),
        ).fetchone()
        if used:
            raise ValueError("Cannot remap a puzzle or day with recorded submissions.")
        try:
            with self.db:
                self.db.execute(
                    "INSERT INTO puzzle_dates VALUES (?,?,?,?) "
                    "ON CONFLICT(guild_id,game,puzzle) DO UPDATE SET day=excluded.day",
                    (guild_id, game.value, puzzle, day.isoformat()),
                )
                self._audit(guild_id, actor_id, "puzzle_date", f"{game}:{puzzle} -> {day}")
        except sqlite3.IntegrityError as exc:
            raise ValueError("Another puzzle is already explicitly assigned to that day.") from exc

    def void(self, guild_id: int, user_id: int, game: Game, day: date, actor_id: int) -> bool:
        if self.board(guild_id, day):
            raise ValueError("A finalized day cannot be changed.")
        with self.db:
            cursor = self.db.execute(
                "UPDATE submissions SET voided=1 WHERE guild_id=? AND user_id=? "
                "AND game=? AND day=? AND voided=0",
                (guild_id, user_id, game.value, day.isoformat()),
            )
            if cursor.rowcount:
                self._audit(guild_id, actor_id, "void", f"user={user_id} game={game} day={day}")
        return cursor.rowcount > 0

    def _audit(self, guild_id: int, actor_id: int, action: str, detail: str):
        self.db.execute(
            "INSERT INTO audit(guild_id,actor_id,action,detail,created_at) VALUES (?,?,?,?,?)",
            (guild_id, actor_id, action, detail, datetime.now(UTC).isoformat()),
        )
