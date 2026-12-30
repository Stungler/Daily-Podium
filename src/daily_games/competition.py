"""Player and administrator Discord commands."""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Literal

import discord
from discord import app_commands
from discord.ext import commands

from .calendar import (
    ANCHOR_DAY,
    active_day,
    parse_cutoff,
    validate_timezone,
)
from .discord_views import (
    MAUVE,
    compact_boards,
    period_embed,
    player_stats_embed,
    player_stats_snapshot,
)
from .embeds import add_board_links, panel_destination, status_embed
from .i18n import phrase, scoring_label
from .models import DEFAULT_GAMES, GAME_TITLES, GAME_URLS, Game, ServerConfig
from .periods import period_snapshot, period_start
from .queries import snapshot_for
from .rotation import validate_lineup
from .service import requested_day
from .streaks import streak_pause_days

if TYPE_CHECKING:
    from .bot import DailyGamesBot

ScoringMode = Literal["players_beaten", "placement"]
ResultMode = Literal["panel", "channel", "thread"]
Language = Literal["en", "de"]
AnnouncementStyle = Literal["standard", "compact"]
NumberedGame = Literal["timeguessr", "sizeitup", "metazooa", "krillion", "tradle", "travle"]
GameName = Literal["timeguessr", "sizeitup", "metazooa", "wikigame", "krillion", "tradle", "travle"]
RotationAction = Literal["show", "set", "inherit"]
GAME_CHOICES = [app_commands.Choice(name="All games", value="all")] + [
    app_commands.Choice(name=GAME_TITLES[item], value=item.value) for item in Game
]
GLOBAL_CALENDAR = ServerConfig(0, 0, 0, "Europe/Berlin", "00:00", "players_beaten", ANCHOR_DAY)


def lineup_label(games) -> str:
    return " · ".join(GAME_TITLES[game] for game in games)


class CompetitionCommands(commands.Cog):
    def __init__(self, bot: "DailyGamesBot"):
        self.bot = bot

    def config(self, ctx: commands.Context) -> ServerConfig:
        cfg = self.bot.store.config(ctx.guild.id)
        if cfg is None:
            raise commands.BadArgument("An admin must run /setup or !setup first.")
        return cfg

    def board_request(self, ctx: commands.Context, day: str, game: str):
        # Keep !lb yesterday / !lb DATE and also accept !lb GAME [DAY].
        day, game = day.casefold(), game.casefold()
        if day in {item.value for item in Game}:
            day, game = ("today" if game == "all" else game), day
        try:
            selected_game = None if game == "all" else Game(game)
        except ValueError as exc:
            raise commands.BadArgument(
                phrase(
                    self.language_for(ctx),
                    "Choose all, timeguessr, sizeitup, metazooa, wikigame, "
                    "krillion, tradle, or travle.",
                    "Wähle all, timeguessr, sizeitup, metazooa, wikigame, "
                    "krillion, tradle oder travle.",
                )
            ) from exc
        cfg = self.config(ctx)
        selected = requested_day(day, datetime.now(UTC), cfg)
        return cfg, selected, selected_game

    def language_for(self, ctx: commands.Context) -> str:
        cfg = self.bot.store.config(ctx.guild.id) if ctx and ctx.guild else None
        return cfg.language if cfg else "en"

    @staticmethod
    def check_thread_permissions(
        channel: discord.TextChannel, member: discord.Member, language: str = "en"
    ):
        permissions = channel.permissions_for(member)
        required = (
            "view_channel",
            "send_messages",
            "embed_links",
            "create_public_threads",
            "send_messages_in_threads",
            "read_message_history",
            "add_reactions",
            "manage_messages",
            "pin_messages",
        )
        missing = [name for name in required if not getattr(permissions, name)]
        if missing:
            raise commands.BadArgument(
                phrase(
                    language,
                    f"Missing thread-mode permissions in {channel.mention}: {', '.join(missing)}",
                    f"Für den Thread-Modus fehlen in {channel.mention} Berechtigungen: "
                    f"{', '.join(missing)}",
                )
            )

    @commands.hybrid_command(name="ping", description="Check whether the bot is online.")
    async def ping(self, ctx: commands.Context):
        await ctx.send(
            phrase(
                self.language_for(ctx),
                "Pong! Daily Games is online.",
                "Pong! Daily Games ist online.",
            )
        )

    @commands.hybrid_command(name="help", description="Show Daily Games commands and scoring.")
    async def help_command(self, ctx: commands.Context):
        language = self.language_for(ctx)
        embed = discord.Embed(
            title=phrase(language, "Daily Podium · quick guide", "Daily Podium · Kurzanleitung"),
            color=MAUVE,
            description=phrase(
                language,
                "`/dailyhelp` · where to play and submit a **Share** result\n"
                "`!lb` · standings and browser links\n"
                "`!lb <game>` · one game, e.g. `!lb krillion`\n"
                "`!lb yesterday` / `!lb sizeitup 2026-11-13` · another day\n"
                "`!weekly [day] [game]` · weekly points from finalized days\n"
                "`!monthly [day] [game]` · monthly points from finalized days\n"
                "`!stats [@player]` · personal stats and streaks from finalized days\n"
                "`/myday` · your private dashboard and weekly streaks\n"
                "`!games [day]` · play links · `!status [day]` · puzzles and deadline\n"
                "`!rotation` · active games and the next change\n"
                "`/result_mode` · choose panel, channel, or thread mode (admin)\n"
                "`/weekly_ping` · Sunday 20:00 leader mentions (admin)\n"
                "`!language de|en` · server language (admin)\n"
                "`!announcement_style compact|standard` · posting style (admin)\n"
                "`!ping` · connection check",
                "`/dailyhelp` · spielen und den **Teilen-Text** einreichen\n"
                "`!lb` · Rangliste und Browserlinks\n"
                "`!lb <spiel>` · einzelnes Spiel, z. B. `!lb krillion`\n"
                "`!lb yesterday` / `!lb sizeitup 2026-11-13` · anderer Tag\n"
                "`!weekly [day] [game]` · Wochenpunkte abgeschlossener Tage\n"
                "`!monthly [day] [game]` · Monatspunkte abgeschlossener Tage\n"
                "`!stats [@player]` · persönliche Statistik und Serien\n"
                "`/myday` · deine private Übersicht mit Wochenserien\n"
                "`!games [day]` · Spiellinks · `!status [day]` · Rätsel und Frist\n"
                "`!rotation` · aktive Spiele und nächste Änderung\n"
                "`/result_mode` · Übersicht, Kanal oder Thread wählen (Admin)\n"
                "`/weekly_ping` · Wochenspitze sonntags um 20 Uhr erwähnen (Admin)\n"
                "`!language de|en` · Sprache einstellen (Admin)\n"
                "`!announcement_style compact|standard` · Posting-Stil (Admin)\n"
                "`!ping` · Verbindung prüfen",
            ),
        )
        embed.add_field(
            name=phrase(language, "Competition", "Wettbewerb"),
            value=phrase(
                language,
                "First accepted result per player/game counts. "
                "Edits and reposts do not improve it. "
                "Failures and missing games score zero; ties share rank. "
                "One accepted result per week keeps your weekly streak going. "
                "Daily standings post five minutes after cutoff.",
                "Pro Spieler und Spiel zählt das erste angenommene Ergebnis. "
                "Bearbeiten oder erneut posten verbessert es nicht. "
                "Fehlversuche und fehlende Spiele geben null Punkte; Gleichstände teilen den Rang. "
                "Ein angenommenes Ergebnis pro Woche hält deine Wochenserie am Laufen. "
                "Die Tageswertung erscheint fünf Minuten nach der Frist.",
            ),
            inline=False,
        )
        embed.add_field(
            name=phrase(language, "Admins · Manage Server", "Admins · Server verwalten"),
            value=phrase(
                language,
                "`!setup #results` · `/puzzle_date` · `/void_result`\n"
                "Slash commands appear after global sync; `!` commands work in every server.",
                "`!setup #results` · `!puzzle_date` · `!void_result`\n"
                "Alle Befehle haben auch Slash-Versionen, wenn sie global synchronisiert sind.",
            ),
            inline=False,
        )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="dailyhelp", description="How to submit a daily game result.")
    @commands.guild_only()
    async def dailyhelp(self, ctx: commands.Context):
        cfg = self.config(ctx)
        day = active_day(datetime.now(UTC), cfg)
        prompt = self.bot.store.prompt(cfg.guild_id, day)
        mode = self.bot.store.mode_for_day(cfg.guild_id, day)
        if mode == "thread" and prompt and prompt["thread_id"]:
            destination = f"<#{prompt['thread_id']}>"
        elif mode == "thread":
            destination = phrase(
                cfg.language, "today's results thread", "dem heutigen Ergebnisthread"
            )
        elif mode == "panel":
            destination = panel_destination(cfg, prompt)
        else:
            destination = f"<#{cfg.input_channel_id}>"
        first_step = (
            phrase(
                cfg.language,
                "Pick a game from the pinned guide or use `!games`.",
                "Wähle ein Spiel aus der angepinnten Anleitung oder nutze `!games`.",
            )
            if mode == "thread"
            else phrase(
                cfg.language, "Use `!games` to pick a game.", "Wähle ein Spiel über `!games`."
            )
        )
        description = phrase(
            cfg.language,
            "2. Finish today's puzzle and copy the result with the game's **Share** button.\n"
            f"3. Paste the copied text in {destination} before the deadline. "
            "✅ means it counted.\n\n"
            "Your first accepted result per game counts. Use `!lb` for standings "
            "and `!status` for puzzle numbers and the deadline.",
            "2. Spiele das heutige Rätsel und kopiere das Ergebnis über **Teilen**.\n"
            f"3. Poste den kopierten Text vor Ablauf der Frist in {destination}. "
            "✅ heißt, dein Ergebnis zählt.\n\n"
            "Pro Spiel zählt dein erstes angenommenes Ergebnis. "
            "`!lb` zeigt die Rangliste, `!status` die Rätselnummern und die Abgabefrist.",
        )
        if mode == "panel":
            first_step = phrase(
                cfg.language,
                f"Pick a game from {destination}.",
                f"Öffne {destination} und wähle ein Spiel.",
            )
            description = phrase(
                cfg.language,
                "2. Copy the completed puzzle's **Share** text.\n"
                "3. Click **Submit result** and paste the text into the form before "
                "the deadline.\n\n"
                "**My dashboard** shows your accepted games, points, and weekly streak.",
                "2. Kopiere den **Teilen**-Text nach dem Spiel.\n"
                "3. Klicke auf **Ergebnis einreichen** und füge den Text vor Ablauf "
                "der Frist ein.\n\n"
                "**Meine Übersicht** zeigt deine Ergebnisse, Punkte und Wochenserie.",
            )
        await ctx.send(
            embed=discord.Embed(
                title=phrase(cfg.language, "How to join", "So machst du mit"),
                description=f"1. {first_step}\n{description}",
                color=MAUVE,
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(name="games", description="Links to the three daily games.")
    async def games(self, ctx: commands.Context, day: str = "today"):
        cfg = self.bot.store.config(ctx.guild.id) if ctx.guild else None
        language = self.language_for(ctx)
        lineup = DEFAULT_GAMES
        instructions = phrase(
            language,
            "\nPlay, then paste your **Share** result in the results channel.",
            "\nSpiele mit und poste danach deinen **Teilen-Text** im Ergebniskanal.",
        )
        if cfg:
            selected = requested_day(day, datetime.now(UTC), cfg)
            lineup = self.bot.store.rotation(cfg.guild_id).games_on(selected)
            if self.bot.store.mode_for_day(cfg.guild_id, selected) == "panel":
                instructions = phrase(
                    language,
                    "\nUse **Submit result** on today's challenge panel.",
                    "\nNutze **Ergebnis einreichen** in der heutigen Spielübersicht.",
                )
        await ctx.send(
            embed=discord.Embed(
                title=phrase(language, "Today's games", "Heutige Spiele"),
                color=MAUVE,
                description=" · ".join(
                    f"[{GAME_TITLES[game]}]({GAME_URLS[game]})" for game in lineup
                )
                + instructions,
            )
        )

    @app_commands.command(name="myday", description="Open your private daily dashboard.")
    @app_commands.guild_only()
    async def myday(self, interaction: discord.Interaction):
        await self.bot.send_player_dashboard(interaction)

    @commands.hybrid_command(name="setup", description="Configure this server's daily competition.")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def setup(
        self,
        ctx: commands.Context,
        results_channel: discord.TextChannel,
        board_channel: discord.TextChannel | None = None,
        timezone: str | None = None,
        cutoff: str | None = None,
        scoring: ScoringMode | None = None,
        mode: ResultMode | None = None,
    ):
        old = self.bot.store.config(ctx.guild.id)
        language = old.language if old else "en"
        timezone = validate_timezone(timezone or (old.timezone if old else "Europe/Berlin"))
        cutoff = cutoff or (old.cutoff if old else "00:00")
        parse_cutoff(cutoff)
        scoring = scoring or (old.scoring if old else "players_beaten")
        board_channel = board_channel or ctx.guild.get_channel(
            old.output_channel_id if old else results_channel.id
        )
        if not isinstance(board_channel, discord.TextChannel):
            raise commands.BadArgument(
                phrase(
                    language,
                    "Choose an accessible text channel for daily boards.",
                    "Wähle einen zugänglichen Textkanal für die Tageswertung.",
                )
            )
        now = datetime.now(UTC)
        effective_day = active_day(now, old) if old else None
        selected_mode = mode or (
            self.bot.store.mode_for_day(ctx.guild.id, effective_day + timedelta(days=1))
            if old
            else "panel"
        )
        for channel in (results_channel, board_channel):
            if channel.guild.id != ctx.guild.id:
                raise commands.BadArgument(
                    phrase(
                        language,
                        "Both channels must belong to this server.",
                        "Beide Kanäle müssen zu diesem Server gehören.",
                    )
                )
            permissions = channel.permissions_for(ctx.guild.me)
            required = ["view_channel", "send_messages", "read_message_history", "embed_links"]
            if channel.id == results_channel.id and selected_mode != "panel":
                required.append("add_reactions")
            missing = [name for name in required if not getattr(permissions, name)]
            if missing:
                raise commands.BadArgument(
                    phrase(
                        language,
                        f"Missing permissions in {channel.mention}: {', '.join(missing)}",
                        f"In {channel.mention} fehlen Berechtigungen: {', '.join(missing)}",
                    )
                )
        if selected_mode == "thread":
            self.check_thread_permissions(results_channel, ctx.guild.me, language)
        cfg = ServerConfig(
            ctx.guild.id,
            results_channel.id,
            board_channel.id,
            timezone,
            cutoff,
            scoring,
            old.started_day if old else now.date(),
            language,
            old.announcement_style if old else "standard",
        )
        if old is None:
            cfg = replace(cfg, started_day=active_day(now, cfg))
        mode_start = active_day(now, cfg)
        if old is not None and mode is not None:
            mode_start += timedelta(days=1)
        async with self.bot.guild_locks[cfg.guild_id]:
            self.bot.store.configure(cfg, ctx.author.id)
            if old is None or mode is not None:
                self.bot.store.set_result_mode(
                    cfg.guild_id, mode_start, selected_mode, ctx.author.id
                )
            self.bot.needs_recovery.add(cfg.guild_id)
        embed = discord.Embed(
            title=phrase(language, "Competition configured", "Wettbewerb eingerichtet"),
            color=MAUVE,
            description=phrase(
                language,
                f"**Results:** {results_channel.mention} · **Boards:** {board_channel.mention}\n"
                f"**Cutoff:** {cutoff} ({timezone}) · post five minutes later\n"
                f"**Scoring:** {scoring_label(language, scoring)} · `!lb` for standings · "
                "`!weekly` for weekly stats"
                f"\n**Results mode:** {selected_mode}"
                + (f" (from {mode_start})" if old is not None and mode is not None else ""),
                f"**Ergebnisse:** {results_channel.mention} · "
                f"**Ranglisten:** {board_channel.mention}\n"
                f"**Stichtag:** {cutoff} ({timezone}) · Posting fünf Minuten später\n"
                f"**Wertung:** {scoring_label(language, scoring)} · `!lb` für die Rangliste · "
                "`!weekly` für die Woche"
                f"\n**Ergebnismodus:** {selected_mode}"
                + (f" (ab {mode_start})" if old is not None and mode is not None else ""),
            ),
        )
        permissions = board_channel.permissions_for(ctx.guild.me)
        if selected_mode == "channel" and (
            not permissions.create_public_threads or not permissions.send_messages_in_threads
        ):
            embed.add_field(
                name=phrase(language, "Optional detail threads", "Optionale Detail-Threads"),
                value=phrase(
                    language,
                    "Allow **Create Public Threads** and **Send Messages in Threads** "
                    "in the board channel for full results and weekly summaries below daily posts.",
                    "Erlaube **Öffentliche Threads erstellen** und "
                    "**Nachrichten in Threads senden** "
                    "im Ranglistenkanal für vollständige Ergebnisse und Wochenstatistiken.",
                ),
                inline=False,
            )
        embed.set_footer(
            text=phrase(
                language,
                "Imports today's messages. Timezone, cutoff and scoring lock after "
                "competition data exists.",
                "Heutige Nachrichten werden importiert. Zeitzone, Stichtag und Wertung "
                "sind nach ersten Ergebnissen gesperrt.",
            )
        )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(
        name="result_mode", description="Choose a daily panel, channel, or thread for submissions."
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def result_mode(self, ctx: commands.Context, mode: ResultMode):
        cfg = self.config(ctx)
        channel = ctx.guild.get_channel(cfg.input_channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise commands.BadArgument(
                phrase(
                    cfg.language,
                    "Configured results channel is unavailable.",
                    "Der eingestellte Ergebniskanal ist nicht verfügbar.",
                )
            )
        if mode == "thread":
            self.check_thread_permissions(channel, ctx.guild.me, cfg.language)
        day = active_day(datetime.now(UTC), cfg) + timedelta(days=1)
        async with self.bot.guild_locks[cfg.guild_id]:
            self.bot.store.set_result_mode(cfg.guild_id, day, mode, ctx.author.id)
        await ctx.send(
            phrase(
                cfg.language,
                f"Results mode will be **{mode}** from {day}. "
                "Today's submissions stay in their current mode.",
                f"Der Ergebnismodus ist ab {day} **{mode}**. "
                "Heutige Einreichungen bleiben im bisherigen Modus.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(
        name="weekly_ping", description="Manage Sunday 20:00 mentions for the weekly leaders."
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def weekly_ping(self, ctx: commands.Context, enabled: bool | None = None):
        cfg = self.config(ctx)
        async with self.bot.guild_locks[cfg.guild_id]:
            if enabled is not None:
                self.bot.store.set_weekly_ping(cfg.guild_id, enabled, ctx.author.id)
            active = self.bot.store.weekly_ping_enabled(cfg.guild_id)
        channel = f"<#{cfg.output_channel_id}>"
        await ctx.send(
            phrase(
                cfg.language,
                f"Sunday at 20:00 ({cfg.timezone}): mention provisional weekly leaders in "
                f"{channel} · **{'on' if active else 'off'}**",
                f"Sonntags um 20 Uhr ({cfg.timezone}): vorläufige Wochenspitze in "
                f"{channel} erwähnen · **{'an' if active else 'aus'}**",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(
        name="rotation", description="View the game lineup or schedule a server override."
    )
    @commands.guild_only()
    async def rotation(
        self,
        ctx: commands.Context,
        action: RotationAction = "show",
        game1: GameName | None = None,
        game2: GameName | None = None,
        game3: GameName | None = None,
    ):
        cfg = self.config(ctx)
        language = cfg.language
        store = self.bot.store
        values = (game1, game2, game3)
        if action == "set":
            try:
                lineup = validate_lineup(value for value in values if value is not None)
            except ValueError as exc:
                raise commands.BadArgument(
                    phrase(
                        language,
                        "Choose exactly three distinct supported games.",
                        "Wähle genau drei unterschiedliche unterstützte Spiele.",
                    )
                ) from exc
        else:
            lineup = None
            if any(value is not None for value in values):
                raise commands.BadArgument(
                    phrase(
                        language,
                        "Only set takes game names.",
                        "Nur set erwartet Spielnamen.",
                    )
                )
        if action != "show":
            if not ctx.author.guild_permissions.manage_guild:
                raise commands.BadArgument(
                    phrase(
                        language,
                        "Changing the lineup requires Manage Server.",
                        "Zum Ändern der Rotation brauchst du „Server verwalten“.",
                    )
                )
            async with self.bot.guild_locks[cfg.guild_id]:
                effective = active_day(datetime.now(UTC), cfg) + timedelta(days=1)
                store.set_rotation(cfg.guild_id, effective, lineup, ctx.author.id)
            rotation = store.rotation(cfg.guild_id)
            games = lineup_label(rotation.games_on(effective))
            await ctx.send(
                phrase(
                    language,
                    f"Lineup from {effective}: {games}.",
                    f"Rotation ab {effective}: {games}.",
                ),
                ephemeral=True,
            )
            return

        today = active_day(datetime.now(UTC), cfg)
        rotation = store.rotation(cfg.guild_id)
        games = lineup_label(rotation.games_on(today))
        source = (
            phrase(language, "global default", "globale Vorgabe")
            if rotation.inherits_on(today)
            else phrase(language, "server override", "Server-Auswahl")
        )
        message = phrase(
            language,
            f"Current lineup ({source}): {games}",
            f"Aktuelle Rotation ({source}): {games}",
        )
        upcoming = rotation.next_change(today)
        if upcoming:
            games = lineup_label(rotation.games_on(upcoming))
            message += phrase(language, f"\nFrom {upcoming}: {games}", f"\nAb {upcoming}: {games}")
        else:
            message += phrase(language, "\nNo change scheduled.", "\nKeine Änderung geplant.")
        await ctx.send(message, ephemeral=True)

    @commands.hybrid_command(
        name="rotation_global", description="Schedule the global game lineup as bot owner."
    )
    @commands.guild_only()
    @commands.is_owner()
    async def rotation_global(
        self,
        ctx: commands.Context,
        action: Literal["set"],
        game1: GameName,
        game2: GameName,
        game3: GameName,
    ):
        language = self.language_for(ctx)
        try:
            lineup = validate_lineup((game1, game2, game3))
        except ValueError as exc:
            raise commands.BadArgument(
                phrase(
                    language,
                    "Choose exactly three distinct supported games.",
                    "Wähle genau drei unterschiedliche unterstützte Spiele.",
                )
            ) from exc
        store = self.bot.store
        now = datetime.now(UTC)
        calendars = [GLOBAL_CALENDAR, *store.configs()]
        effective = max(active_day(now, cfg) for cfg in calendars) + timedelta(days=1)
        store.set_rotation(0, effective, lineup, ctx.author.id)
        games = lineup_label(lineup)
        await ctx.send(
            phrase(
                language,
                f"Global lineup from {effective}: {games}.",
                f"Globale Rotation ab {effective}: {games}.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(name="wiki_route", description="Register a dated Wiki Game route.")
    @commands.guild_only()
    @commands.is_owner()
    async def wiki_route(self, ctx: commands.Context, day: str, start: str, target: str):
        language = self.language_for(ctx)
        try:
            selected = date.fromisoformat(day)
            self.bot.store.register_wiki_route(selected, start, target, ctx.author.id)
        except ValueError as exc:
            if language == "de":
                raise commands.BadArgument(
                    "Prüfe Datum und Artikelnamen. "
                    "Eine gespeicherte Route kann nicht ersetzt werden."
                ) from exc
            raise commands.BadArgument(str(exc)) from exc
        await ctx.send(
            phrase(
                language,
                f"Wiki Game route registered for {selected}.",
                f"Wiki-Route für den {selected} gespeichert.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(
        name="language", description="Choose English or German for this server."
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def language(self, ctx: commands.Context, language: Language):
        cfg = self.config(ctx)
        async with self.bot.guild_locks[cfg.guild_id]:
            self.bot.store.set_presentation(cfg.guild_id, ctx.author.id, language=language)
        await ctx.send(
            phrase(
                language,
                "This server now uses English bot messages.",
                "Der Bot schreibt auf diesem Server jetzt auf Deutsch.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(
        name="announcement_style", description="Choose standard or compact daily posting."
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def announcement_style(self, ctx: commands.Context, style: AnnouncementStyle):
        cfg = self.config(ctx)
        async with self.bot.guild_locks[cfg.guild_id]:
            self.bot.store.set_presentation(cfg.guild_id, ctx.author.id, style=style)
        await ctx.send(
            phrase(
                cfg.language,
                f"Daily posting style set to **{style}** for new daily posts. "
                "Compact posting takes effect in thread mode; existing posts stay where they are.",
                f"Täglicher Posting-Stil für neue Tagesbeiträge: **{style}**. "
                "Kompakte Posts gelten im Thread-Modus; bestehende Beiträge bleiben unverändert.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(
        name="leaderboard",
        aliases=["lb"],
        description="Combined or single-game standings for today or another date.",
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.member)
    @app_commands.choices(game=GAME_CHOICES)
    async def leaderboard_command(
        self, ctx: commands.Context, day: str = "today", game: str = "all"
    ):
        cfg, selected, selected_game = self.board_request(ctx, day, game)
        await ctx.defer()
        async with self.bot.guild_locks[cfg.guild_id]:
            await self.bot.recover_locked(cfg)
            snapshot, board = snapshot_for(self.bot.store.db, cfg, selected)
        final = board is not None
        if not final and selected < active_day(datetime.now(UTC), cfg):
            await ctx.send(
                phrase(
                    cfg.language,
                    "Submissions are closed for that day; its final board is pending.",
                    "Einreichungen für diesen Tag sind geschlossen; "
                    "die endgültige Rangliste folgt.",
                )
            )
        links = self.bot.board_links(
            cfg.guild_id, ctx.guild, selected, selected_game.value if selected_game else "all"
        )
        embeds = compact_boards(
            snapshot,
            final=final,
            game=selected_game,
            limit=10 if links else None,
            language=cfg.language,
        )
        if links:
            add_board_links(embeds[-1], links, cfg.language)
        for embed in embeds:
            await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="weekly", description="This server's weekly points from finalized days."
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.member)
    @app_commands.choices(game=GAME_CHOICES)
    async def weekly(self, ctx: commands.Context, day: str = "today", game: str = "all"):
        await self.send_period(ctx, day, game, "week")

    @commands.hybrid_command(
        name="monthly", description="This server's monthly points from finalized days."
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.member)
    @app_commands.choices(game=GAME_CHOICES)
    async def monthly(self, ctx: commands.Context, day: str = "today", game: str = "all"):
        await self.send_period(ctx, day, game, "month")

    async def send_period(self, ctx: commands.Context, day: str, game: str, period: str):
        cfg, selected, selected_game = self.board_request(ctx, day, game)
        summary = period_snapshot(
            self.bot.store.finalized_snapshots(
                cfg.guild_id, period_start(selected, period), selected
            ),
            selected,
            cfg.started_day,
            period,
            selected_game,
        )
        await ctx.send(embed=period_embed(summary, cfg.language))

    @commands.hybrid_command(
        name="stats", description="Personal stats from this server's finalized days."
    )
    @commands.guild_only()
    @commands.cooldown(1, 5, commands.BucketType.member)
    async def stats(self, ctx: commands.Context, member: discord.Member | None = None):
        cfg = self.config(ctx)
        target = member or ctx.author
        snapshots = self.bot.store.finalized_snapshots(cfg.guild_id, cfg.started_day, date.max)
        today = active_day(datetime.now(UTC), cfg)
        stats = player_stats_snapshot(
            snapshots,
            target.id,
            today,
            self.bot.store.rotation(cfg.guild_id),
            paused_days=streak_pause_days(self.bot.store.db, cfg, today),
        )
        await ctx.send(embed=player_stats_embed(stats, target.display_name, cfg.language))

    @commands.hybrid_command(
        name="status",
        description="Show this server's settings, daily challenge links and deadline.",
    )
    @commands.guild_only()
    async def status(self, ctx: commands.Context, day: str = "today"):
        cfg = self.config(ctx)
        now = datetime.now(UTC)
        today = active_day(now, cfg)
        selected = requested_day(day, now, cfg)
        prompt = self.bot.store.prompt(cfg.guild_id, selected)
        thread_id = (
            prompt["thread_id"]
            if self.bot.store.mode_for_day(cfg.guild_id, selected) == "thread" and prompt
            else None
        )
        presentation_cfg = (
            replace(cfg, announcement_style=prompt["announcement_style"])
            if thread_id and prompt
            else cfg
        )
        embed = status_embed(
            self.bot.store,
            presentation_cfg,
            selected,
            await self.bot.daily_reset(cfg, selected, now) if selected == today else None,
            thread_id=thread_id,
        )
        if selected == today and self.bot.store.mode_for_day(cfg.guild_id, selected) == "panel":
            embed.add_field(
                name=phrase(cfg.language, "Submit a result", "Ergebnis einreichen"),
                value=panel_destination(cfg, prompt),
                inline=False,
            )
        await ctx.send(embed=embed, ephemeral=True)

    @commands.hybrid_command(name="puzzle_date", description="Correct a numbered puzzle's date.")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def puzzle_date_command(
        self, ctx: commands.Context, game: NumberedGame, puzzle: int, day: str
    ):
        cfg = self.config(ctx)
        if not 1 <= puzzle <= 1000000:
            raise commands.BadArgument(
                phrase(
                    cfg.language,
                    "Puzzle number is outside the supported range.",
                    "Die Rätselnummer liegt außerhalb des gültigen Bereichs.",
                )
            )
        try:
            selected = date.fromisoformat(day)
        except ValueError as exc:
            raise commands.BadArgument(
                phrase(
                    cfg.language,
                    "Use an ISO date such as 2026-11-13.",
                    "Verwende ein Datum wie 2026-11-13.",
                )
            ) from exc
        async with self.bot.guild_locks[cfg.guild_id]:
            if selected < active_day(datetime.now(UTC), cfg):
                raise commands.BadArgument(
                    phrase(
                        cfg.language,
                        "Closed competition dates cannot be remapped.",
                        "Abgeschlossene Spieltage können nicht neu zugeordnet werden.",
                    )
                )
            self.bot.store.set_override(
                cfg.guild_id, Game(game), str(puzzle), selected, ctx.author.id
            )
        await ctx.send(
            phrase(
                cfg.language,
                f"For this server: {game} #{puzzle} belongs to {selected}.",
                f"Auf diesem Server gehört {game} #{puzzle} zum {selected}.",
            ),
            ephemeral=True,
        )

    @commands.hybrid_command(name="void_result", description="Void an erroneous current-day entry.")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.default_permissions(manage_guild=True)
    async def void_result(self, ctx: commands.Context, user: discord.User, game: GameName):
        cfg = self.config(ctx)
        async with self.bot.guild_locks[cfg.guild_id]:
            today = active_day(datetime.now(UTC), cfg)
            changed = self.bot.store.void(cfg.guild_id, user.id, Game(game), today, ctx.author.id)
        await ctx.send(
            phrase(
                cfg.language,
                "Result voided with an audit entry. The player may paste a fresh result today.",
                "Ergebnis mit Protokolleintrag entfernt. Der Spieler kann heute neu einreichen.",
            )
            if changed
            else phrase(
                cfg.language,
                "No accepted result found for that player/game today.",
                "Für diesen Spieler und dieses Spiel gibt es heute kein angenommenes Ergebnis.",
            ),
            ephemeral=True,
        )
