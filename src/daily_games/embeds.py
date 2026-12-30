"""Discord announcements, game guides, and final standings."""

from datetime import date, datetime

import discord

from .calendar import (
    ANCHOR_DAY,
    ANCHORS,
    KRILLION_TIMEZONE,
    boundary,
    closes_at,
)
from .discord_views import (
    MAUVE,
    player_name,
)
from .i18n import phrase, scoring_label
from .models import DEFAULT_GAMES, GAME_TITLES, GAME_URLS, Game, ServerConfig
from .presentation import game_snapshot, score_label
from .storage import Store


def board_marker(guild_id: int, day: date) -> str:
    return f"daily-games:{guild_id}:{day.isoformat()}"


def prompt_marker(guild_id: int, day: date) -> str:
    return f"daily-games-prompt:{guild_id}:{day.isoformat()}"


def links_marker(guild_id: int, day: date) -> str:
    """Recognize guides posted before the compact layout."""
    return f"daily-games-links:{guild_id}:{day.isoformat()}"


def thread_guide_title(day: date) -> str:
    return f"Daily Games · {day}"


def panel_destination(cfg: ServerConfig, prompt) -> str:
    if prompt and prompt["message_id"]:
        channel_id = prompt["output_channel_id"]
        url = f"https://discord.com/channels/{cfg.guild_id}/{channel_id}/{prompt['message_id']}"
        label = phrase(cfg.language, "today’s challenge panel", "die heutige Spielübersicht")
        return f"[{label}]({url})"
    return f"<#{cfg.input_channel_id}>"


def closed_panel_message(cfg: ServerConfig | None) -> str:
    if cfg is None:
        return "An admin must run `/setup` before results can be recorded here."
    return phrase(
        cfg.language,
        f"This challenge has closed. Find today's panel in <#{cfg.input_channel_id}>.",
        "Dieser Spieltag ist vorbei. "
        f"Die heutige Übersicht findest du in <#{cfg.input_channel_id}>.",
    )


def status_embed(
    store: Store,
    cfg: ServerConfig,
    day: date,
    timeguessr_reset: datetime | None,
    *,
    scheduled: bool = False,
    thread_id: int | None = None,
) -> discord.Embed:
    language = cfg.language
    expected = []
    lineup = store.rotation(cfg.guild_id).games_on(day)
    for game in lineup:
        if game == Game.WIKI:
            expected.append(
                f"{GAME_TITLES[game]}: "
                f"[{phrase(language, 'Play daily', 'Tagesrätsel spielen')}](<{GAME_URLS[game]}>)"
            )
            continue
        override = store.puzzle_for_day(cfg.guild_id, game, day)
        puzzle = override or str(ANCHORS[game] + (day - ANCHOR_DAY).days)
        label = (
            phrase(language, "expected ", "erwartet ")
            if game in (Game.TIMEGUESSR, Game.SIZE_IT_UP)
            else ""
        )
        identity = (
            f"#{puzzle}"
            if game in (Game.SIZE_IT_UP, Game.KRILLION, Game.TRADLE, Game.TRAVLE)
            else puzzle
        )
        if game == Game.SIZE_IT_UP:
            identity += f" ({day.isoformat()})"
        expected.append(
            f"{GAME_TITLES[game]}: {label}`{identity}` · "
            f"[{phrase(language, 'Play daily', 'Tagesrätsel spielen')}](<{GAME_URLS[game]}>)"
        )
    deadline = int(closes_at(day, cfg).timestamp())
    if Game.TIMEGUESSR not in lineup:
        reset_note = ""
    elif timeguessr_reset:
        reset_note = phrase(
            language,
            f"TimeGuessr's [live timer](https://timeguessr.com/finalscoredaily) says its next "
            f"daily starts <t:{int(timeguessr_reset.timestamp())}:f>. "
            "If it still shows the previous puzzle, wait; that puzzle cannot count "
            "for this competition day.",
            "Laut [Live-Timer](https://timeguessr.com/finalscoredaily) beginnt das nächste "
            f"TimeGuessr-Tagesrätsel <t:{int(timeguessr_reset.timestamp())}:f>. "
            "Falls noch das alte Rätsel erscheint, warte bitte: Es zählt heute nicht mehr.",
        )
    else:
        reset_note = phrase(
            language,
            "TimeGuessr may reset later than this server's cutoff. "
            "Check its timer and wait for the new puzzle before sharing.",
            "TimeGuessr setzt möglicherweise später zurück als dieser Server. "
            "Prüfe den Timer und warte vor dem Teilen auf das neue Rätsel.",
        )
    if Game.KRILLION in lineup:
        opens = int(boundary(day, KRILLION_TIMEZONE, "00:00").timestamp())
        krillion_note = phrase(
            language,
            f"Krillion's daily dive opens <t:{opens}:f> (midnight New York time).",
            f"Krillions täglicher Tauchgang startet <t:{opens}:f> (Mitternacht in New York).",
        )
        reset_note = "\n".join(filter(None, (reset_note, krillion_note)))
    heading = (
        phrase(language, "Play today", "Heute spielen")
        if scheduled
        else phrase(language, "Competition", "Wettbewerb")
    )
    result_label = phrase(language, "Results", "Ergebnisse")
    board_label = phrase(language, "Boards", "Ranglisten")
    deadline_label = phrase(language, "Deadline", "Abgabe bis")
    board_destination = (
        thread_id if thread_id and cfg.announcement_style == "compact" else cfg.output_channel_id
    )
    embed = discord.Embed(
        title=f"{heading} · {day}",
        color=MAUVE,
        description=(
            f"**{result_label}:** <#{thread_id or cfg.input_channel_id}> · "
            f"**{board_label}:** <#{board_destination}>\n"
            f"**{deadline_label}:** <t:{deadline}:f> (<t:{deadline}:R>)\n"
            + "\n".join(expected)
            + (f"\n\n{reset_note}" if reset_note else "")
        ),
    )
    embed.set_footer(
        text=(
            prompt_marker(cfg.guild_id, day)
            if scheduled
            else phrase(
                language,
                f"{cfg.timezone} · {cfg.cutoff} · {scoring_label(language, cfg.scoring)} · "
                "!weekly for weekly stats",
                f"{cfg.timezone} · {cfg.cutoff} · {scoring_label(language, cfg.scoring)} · "
                "!weekly für die Wochenwertung",
            )
        )
    )
    return embed


def thread_prompt_embed(
    cfg: ServerConfig, day: date, thread_id: int | None = None
) -> discord.Embed:
    destination = (
        f"<#{thread_id}>"
        if thread_id
        else phrase(cfg.language, "the thread below this post", "den Thread unter diesem Beitrag")
    )
    if cfg.announcement_style == "compact":
        description = phrase(
            cfg.language,
            f"Open {destination}, pick a game from the pinned guide and paste "
            "your Share result straight into the thread.",
            f"Öffne {destination}, wähle ein Spiel aus der angepinnten Anleitung "
            "und poste deinen Teilen-Text direkt im Thread.",
        )
    else:
        description = phrase(
            cfg.language,
            f"Open {destination}, pick a game from the pinned guide and paste "
            f"your Share result into the thread. Final standings go to <#{cfg.output_channel_id}>.",
            f"Öffne {destination}, wähle ein Spiel aus der angepinnten Anleitung "
            "und poste deinen Teilen-Text im Thread. "
            f"Die Tageswertung erscheint in <#{cfg.output_channel_id}>.",
        )
    embed = discord.Embed(
        title=f"{phrase(cfg.language, 'Play today', 'Heute spielen')} · {day}",
        color=MAUVE,
        description=description,
    )
    embed.set_footer(text=prompt_marker(cfg.guild_id, day))
    return embed


def thread_guide_embed(
    store: Store, cfg: ServerConfig, day: date, now: datetime, reset: datetime | None = None
) -> discord.Embed:
    language = cfg.language
    deadline = closes_at(day, cfg)
    lineup = store.rotation(cfg.guild_id).games_on(day)
    games = []
    for game in lineup:
        link = f"• **[{GAME_TITLES[game]}]({GAME_URLS[game]})**"
        opens = None
        if game == Game.KRILLION:
            opens = boundary(day, KRILLION_TIMEZONE, "00:00")
        elif game == Game.TIMEGUESSR:
            opens = reset
        if opens is not None and now < opens < deadline:
            label = phrase(language, "opens", "ab")
            link += f" · {label} <t:{int(opens.timestamp())}:t>"
        elif game == Game.TIMEGUESSR and reset is None:
            label = phrase(language, "Reset timer", "Reset-Timer")
            link += f" · [{label}](https://timeguessr.com/finalscoredaily)"
        games.append(link)
    instructions = phrase(
        language,
        "Copy with **Share**, then paste here. ✅ = counted.",
        "Mit **Teilen** kopieren und hier posten. ✅ = gewertet.",
    )
    deadline_label = phrase(language, "Deadline", "Abgabe bis")
    return discord.Embed(
        title=thread_guide_title(day),
        color=MAUVE,
        description=(
            "\n".join(games) + f"\n\n{instructions}\n"
            f"**{deadline_label}** <t:{int(deadline.timestamp())}:t> · `!dailyhelp`"
        ),
    )


def compact_announcement_embed(
    cfg: ServerConfig, day: date, thread_id: int, monthly: dict, yesterday: dict | None
) -> discord.Embed:
    """One short, editable parent post; detailed results stay in its thread."""
    language = cfg.language
    winners = (
        [row for row in yesterday["rows"] if row["rank"] == 1 and row["total"] > 0]
        if yesterday
        else []
    )
    winner_names = ", ".join(player_name(row["name"]) for row in winners[:3])
    if len(winners) > 3:
        winner_names += f" +{len(winners) - 3}"
    winner_line = phrase(
        language,
        f"**Yesterday's winner:** {winner_names}" if winners else "**Yesterday:** No winner yet",
        f"**Gestern gewonnen:** {winner_names}" if winners else "**Gestern:** noch kein Sieger",
    )
    leaders = monthly["rows"][:3]
    monthly_lines = [
        f"{row['rank']}. {player_name(row['name'])} · {row['points']} "
        f"{phrase(language, 'pts', 'Pkt.')}"
        for row in leaders
    ]
    if leaders:
        hidden_ties = sum(
            row["rank"] == leaders[-1]["rank"] for row in monthly["rows"][len(leaders) :]
        )
        if hidden_ties:
            monthly_lines.append(
                phrase(
                    language,
                    f"+{hidden_ties} tied at rank {leaders[-1]['rank']}",
                    f"+{hidden_ties} gleichauf auf Platz {leaders[-1]['rank']}",
                )
            )
    if not monthly_lines:
        monthly_lines = [
            phrase(language, "No finalized days yet.", "Noch keine abgeschlossenen Spieltage.")
        ]
    heading = phrase(language, "Daily Games are back", "Die Daily Games gehen wieder los")
    embed = discord.Embed(
        title=f"{heading} · {day}",
        color=MAUVE,
        description=(
            f"{winner_line}\n"
            f"**{phrase(language, 'Monthly top 3', 'Monats-Top-3')}:**\n"
            + "\n".join(monthly_lines)
            + "\n\n"
            + phrase(
                language,
                f"Want to join? Open <#{thread_id}> for the pinned game links. "
                "Paste your Share result straight into that thread.",
                f"Mitmachen? Die Spiellinks sind in <#{thread_id}> angepinnt. "
                "Kopiere dein Ergebnis über „Teilen“ und poste den Text direkt im Thread.",
            )
        ),
    )
    embed.set_footer(text=prompt_marker(cfg.guild_id, day))
    return embed


def board_embeds(
    snapshot: dict,
    guild_id: int,
    *,
    final: bool,
    scheduled: bool = False,
    game: Game | None = None,
    language: str = "en",
) -> list[discord.Embed]:
    """Page embeds to respect Discord limits without silently truncating players."""
    day = date.fromisoformat(snapshot["day"])
    heading = (
        phrase(language, "Final standings", "Endstand")
        if final
        else phrase(language, "Current standings · provisional", "Aktueller Stand · vorläufig")
    )
    title = "Daily Games"
    short_names = {
        Game.TIMEGUESSR: "TG",
        Game.SIZE_IT_UP: "Size",
        Game.METAZOOA: "Zoo",
        Game.WIKI: "Wiki",
        Game.KRILLION: "Krillion",
        Game.TRADLE: "Tradle",
        Game.TRAVLE: "Travle",
    }
    games = [
        (Game(item), short_names[Game(item)]) for item in snapshot.get("lineup", DEFAULT_GAMES)
    ]
    if game is not None:
        snapshot = game_snapshot(snapshot, game)
        title = GAME_TITLES[game]
        games = [(game, title)]
    lines = []
    for row in snapshot["rows"]:
        name = discord.utils.escape_markdown(discord.utils.escape_mentions(row["name"]))[:80]
        scores = " · ".join(
            f"{label}: {score_label(game, row['games'].get(game.value), language)}"
            for game, label in games
        )
        points_unit = phrase(language, "pts", "Pkt.")
        lines.append(f"**{row['rank']}. {name} — {row['total']} {points_unit}**\n{scores}")
    pages, page = [], ""
    for line in lines or [
        phrase(
            language,
            "No results for this competition day.",
            "Keine Ergebnisse für diesen Spieltag.",
        )
    ]:
        if len(page) + len(line) + 2 > 3500:
            pages.append(page)
            page = ""
        page += ("\n\n" if page else "") + line
    pages.append(page)
    embeds = []
    for index, description in enumerate(pages, start=1):
        embed = discord.Embed(
            title=f"{title} · {day} · {heading}",
            description=description,
            color=discord.Color.gold() if final else discord.Color.teal(),
        )
        mode = scoring_label(language, snapshot["scoring"])
        cutoff_label = phrase(language, "cutoff", "Stichtag")
        embed.add_field(
            name=phrase(language, "Competition rules", "Wettbewerbsregeln"),
            value=(
                f"{snapshot['timezone']} · {cutoff_label} {snapshot['cutoff']} · {mode}\n"
                + " · ".join(f"{label} = {GAME_TITLES[item]}" for item, label in games)
                + "\n"
                + phrase(
                    language,
                    "Missing: — · Failed: 0 points · Ties share rank",
                    "Fehlt: — · Fehlversuch: 0 Punkte · Gleichstände teilen den Rang",
                )
            ),
            inline=False,
        )
        marker = (
            board_marker(guild_id, day)
            if scheduled
            else phrase(language, "Final view", "Endstand")
            if final
            else phrase(language, "Live view", "Live-Ansicht")
        )
        embed.set_footer(text=f"{marker} · page {index}/{len(pages)}")
        embeds.append(embed)
    return embeds


def add_board_links(embed: discord.Embed, links: dict, language: str) -> None:
    server_label = phrase(language, "This server", "Dieser Server")
    global_label = phrase(language, "Global leaderboard", "Globale Rangliste")
    embed.add_field(
        name=phrase(
            language,
            "Full leaderboard in your browser",
            "Vollständige Rangliste im Browser",
        ),
        value=(f"[{server_label}]({links['server']}) · [{global_label}]({links['global']})"),
        inline=False,
    )
