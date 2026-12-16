import logging
import os
from pathlib import Path

import discord
from dotenv import load_dotenv
from filelock import FileLock, Timeout

from .bot import CommandSyncError, DailyGamesBot
from .storage import Store


def optional_guild_id(key: str) -> int | None:
    value = os.getenv(key, "").strip()
    if not value:
        return None
    if not value.isdecimal() or int(value) <= 0:
        raise SystemExit(f"{key} must be a numeric Discord server ID or empty.")
    return int(value)


def main():
    load_dotenv()
    level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_BOT_TOKEN in your local .env file before starting the bot.")
    database = Path(os.getenv("DATABASE_PATH", "data/daily-games.sqlite3")).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    guild_id = optional_guild_id("DEV_GUILD_ID")
    lpwg_id = optional_guild_id("LPWG_GUILD_ID")
    try:
        with FileLock(str(database) + ".lock", timeout=0):
            store = Store(database)
            try:
                bot = DailyGamesBot(store, guild_id, lpwg_guild_id=lpwg_id)
                bot.run(token, log_handler=None)
            finally:
                store.close()
    except CommandSyncError as exc:
        raise SystemExit(str(exc)) from None
    except Timeout:
        raise SystemExit("Another bot process is already using this database.") from None
    except discord.LoginFailure:
        raise SystemExit(
            "Discord rejected the bot token. Check or regenerate it in the portal."
        ) from None
    except discord.PrivilegedIntentsRequired:
        raise SystemExit("Enable Message Content Intent under Developer Portal > Bot.") from None


if __name__ == "__main__":
    main()
