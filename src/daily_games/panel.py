"""Shared live standings and server-specific Discord panel views."""

from datetime import date, timedelta

import discord

from .calendar import closes_at
from .discord_views import MAUVE, player_name, weekly_snapshot
from .i18n import phrase
from .models import GAME_TITLES, GAME_URLS, Game, ServerConfig
from .periods import period_start
from .presentation import score_label
from .queries import snapshot_for
from .rotation import Rotation
from .storage import Store
from .streaks import streak_lengths, streak_pause_days

GOLD = 0xF0B232
LPWG_ORDER = (Game.WIKI, Game.SIZE_IT_UP, Game.KRILLION)


def panel_title(day: date, language: str) -> str:
    weekdays = phrase(
        language,
        "Monday Tuesday Wednesday Thursday Friday Saturday Sunday",
        "Montag Dienstag Mittwoch Donnerstag Freitag Samstag Sonntag",
    )
    return f"Daily Games · {weekdays.split()[day.weekday()]}, {day:%d.%m.%Y}"


def standard_title(day: date, language: str) -> str:
    return f"{phrase(language, 'Daily challenges', 'Tagesrätsel')} · {day}"


def matches_panel(embed: discord.Embed, day: date) -> bool:
    """Recover interrupted sends across theme/language changes."""
    return any(
        embed.title == title(day, language)
        for language in ("en", "de")
        for title in (standard_title, panel_title)
    )


def panel_embed(cfg: ServerConfig, day: date, rows: list[dict], *, lpwg: bool) -> discord.Embed:
    lang = cfg.language
    timestamp = int(closes_at(day, cfg).timestamp())
    intro = phrase(
        lang,
        "Copy the Share text and paste it into **Submit result**.",
        "Teilen-Text kopieren und in **Ergebnis einreichen** einfügen.",
    )
    deadline = phrase(lang, "Deadline", "Abgabefrist")
    clock = phrase(lang, cfg.cutoff, f"{cfg.cutoff} Uhr")
    streak = phrase(lang, "Weekly streak", "Wochenserie")
    rule = phrase(
        lang, "One result a week keeps your streak going", "1 Ergebnis pro Woche hält deine Serie"
    )
    heading = phrase(lang, "Top 5 this week", "Top 5 der Woche")
    points = phrase(lang, "pts", "Pkt.")
    lines = []
    for row in rows[:5]:
        rank = row["rank"]
        prefix = f"` {rank}. `" if lpwg else f"**{rank}.**"
        fire = f" 🔥 {row['streak']}" if row["streak"] > 0 else ""
        lines.append(
            f"{prefix} **{player_name(row['name'])}** · **{row['points']} {points}**{fire}"
        )
    standings = "\n".join(lines) or phrase(
        lang, "No entries this week.", "Noch keine Einträge diese Woche."
    )
    if lpwg:
        return discord.Embed(
            title=panel_title(day, lang),
            color=GOLD,
            description=(
                f"{intro}\n\n`{deadline:<12}` <t:{timestamp}:R> *({clock})*\n"
                f"`{streak:<12}` {rule}\n\n**{heading}**\n{standings}"
            ),
        )
    embed = discord.Embed(title=standard_title(day, lang), color=MAUVE, description=intro)
    embed.add_field(name=deadline, value=f"<t:{timestamp}:f> · <t:{timestamp}:R>")
    embed.add_field(name=streak, value=rule)
    embed.add_field(name=heading, value=standings, inline=False)
    return embed


def live_week(
    store: Store, cfg: ServerConfig, day: date, rotation: Rotation
) -> tuple[dict, list[dict]]:
    """Return today's board and Monday-to-date ranks, including days awaiting finalization."""
    start = max(period_start(day, "week"), cfg.started_day)
    snapshots = [
        snapshot_for(store.db, cfg, day - timedelta(days=i), rotation)[0]
        for i in range(max(1, (day - start).days + 1))
    ]
    return snapshots[0], weekly_snapshot(snapshots, day, cfg.started_day)["rows"]


def weekly_leaders(store: Store, cfg: ServerConfig, day: date, rotation: Rotation) -> list[dict]:
    _, standings = live_week(store, cfg, day, rotation)
    leaders = standings[:5]
    paused = streak_pause_days(store.db, cfg, day)
    days = store.player_days(cfg.guild_id, [row["user_id"] for row in leaders], day)
    for row in leaders:
        row["streak"] = streak_lengths(days[row["user_id"]], day, paused_days=paused)["current"]
    return leaders


def personal_week(
    rows: list[dict], user_id: int, current: int, language: str, *, lpwg: bool
) -> str:
    player = next((row for row in rows if row["user_id"] == user_id), None)
    points = player["points"] if player else 0
    rank = f"#{player['rank']}" if player else "—"

    def label(en, de):
        text = phrase(language, en, de)
        return f"`{text:<12}`" if lpwg else f"**{text}**"

    streak = label("Your streak", "Deine Serie")
    week = label("This week", "Diese Woche")
    if language == "de":
        status = "✅ Aktiv" if player else "⏳ Noch offen"
        unit = "Woche" if current == 1 else "Wochen"
        return (
            f"{streak} 🔥 **{current} {unit}** *(Status diese Woche: {status})*\n"
            f"{week} **{points} Pkt.** *(Platz {rank})*"
        )
    status = "✅ Active" if player else "⏳ Pending"
    unit = "week" if current == 1 else "weeks"
    return (
        f"{streak} 🔥 **{current} {unit}** *(This week: {status})*\n"
        f"{week} **{points} pts** *(Rank {rank})*"
    )


def dashboard_embed(
    store: Store, cfg: ServerConfig, today: date, user_id: int, *, lpwg: bool
) -> discord.Embed:
    language = cfg.language
    rotation = store.rotation(cfg.guild_id)
    lineup = rotation.games_on(today)
    snapshot, rows = live_week(store, cfg, today, rotation)
    player = next((row for row in snapshot["rows"] if row["user_id"] == user_id), None)
    results = player["games"] if player else {}
    game_days = store.days_by_game(cfg.guild_id, user_id, today)
    paused_days = streak_pause_days(store.db, cfg, today)
    played_days = set().union(*game_days.values())
    overall = streak_lengths(played_days, today, paused_days=paused_days)
    summary = personal_week(rows, user_id, overall["current"], language, lpwg=lpwg)
    deadline = int(closes_at(today, cfg).timestamp())
    details = phrase(
        language,
        f"**{len(results)}/{len(lineup)} accepted** · deadline <t:{deadline}:R>\n"
        f"Best streak: **{overall['best']}**",
        f"**{len(results)}/{len(lineup)} angenommen** · Frist <t:{deadline}:R>\n"
        f"Serienrekord: **{overall['best']}**",
    )
    embed = discord.Embed(
        title=f"{phrase(language, 'My dashboard', 'Meine Übersicht')} · {today}",
        description=f"{summary}\n\n{details}",
        color=GOLD if lpwg else MAUVE,
    )
    if player:
        embed.set_footer(
            text=phrase(
                language,
                f"Today's provisional rank #{player['rank']} · {player['total']} points",
                f"Heute vorläufig Platz {player['rank']} · {player['total']} Punkte",
            )
        )
    for game in lineup:
        result = results.get(game.value)
        status = (
            phrase(language, "✅ Recorded", "✅ Gespeichert")
            + f" · {score_label(game, result, language)}"
            if result
            else phrase(language, "— Missing", "— Fehlt")
            + f" · [{phrase(language, 'Play daily', 'Tagesrätsel spielen')}]({GAME_URLS[game]})"
        )
        streak = streak_lengths(game_days[game], today, rotation, game, paused_days=paused_days)
        embed.add_field(
            name=GAME_TITLES[game],
            value=phrase(
                language,
                f"{status}\n🔥 Current: {streak['current']} · Best: {streak['best']}",
                f"{status}\n🔥 Aktuell: {streak['current']} · Rekord: {streak['best']}",
            ),
            inline=False,
        )
    return embed


def submission_summary(
    store: Store, cfg: ServerConfig, day: date, user_id: int, *, lpwg: bool
) -> str:
    _, rows = live_week(store, cfg, day, store.rotation(cfg.guild_id))
    days = store.player_days(cfg.guild_id, [user_id], day)
    paused = streak_pause_days(store.db, cfg, day)
    current = streak_lengths(days[user_id], day, paused_days=paused)["current"]
    return personal_week(rows, user_id, current, cfg.language, lpwg=lpwg)
