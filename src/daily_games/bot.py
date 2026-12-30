import asyncio
import json
import logging
import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from time import monotonic

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from .calendar import (
    ANCHOR_DAY,
    ANCHORS,
    active_day,
    boundary,
    post_due_at,
)
from .competition import CompetitionCommands
from .discord_views import (
    MAUVE,
    DailyPanel,
    ResultForm,
    compact_boards,
    daily_highlights,
    weekly_embed,
    weekly_snapshot,
)
from .embeds import (
    add_board_links,
    board_embeds,
    board_marker,
    closed_panel_message,
    compact_announcement_embed,
    links_marker,
    prompt_marker,
    status_embed,
    thread_guide_embed,
    thread_guide_title,
    thread_prompt_embed,
)
from .health import HealthReporter
from .i18n import command_error, parser_error, phrase
from .models import GAME_TITLES, Game, ParsedResult, ServerConfig
from .panel import (
    LPWG_ORDER,
    dashboard_embed,
    matches_panel,
    panel_embed,
    submission_summary,
    weekly_leaders,
)
from .parsers import parse_message
from .periods import period_snapshot
from .presentation import make_snapshot
from .public_links import leaderboard_links
from .service import accept_result
from .storage import Store
from .streaks import streak_lengths, streak_pause_days, streak_reactions
from .timeguessr import current_daily_puzzle, next_reset
from .wiki_daily import fetch_route

log = logging.getLogger(__name__)
DISCORD_FEEDBACK_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)


class CommandSyncError(RuntimeError):
    """Discord denied access while registering commands during startup."""


class DailyGamesBot(commands.Bot):
    def __init__(
        self, store: Store, dev_guild_id: int | None = None, *, lpwg_guild_id: int | None = None
    ):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(
            command_prefix="!",
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.store = store
        self.lpwg_guild_id = lpwg_guild_id
        self.checked_thread_guides: dict[int, int] = {}
        self.wiki_route_lock = asyncio.Lock()
        self.wiki_retry: dict[date, float] = {}
        self.dev_guild_id = dev_guild_id
        self.guild_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.needs_recovery = {cfg.guild_id for cfg in store.configs()}
        self.gateway_connected = False
        self.panel_content: dict[int, tuple] = {}
        self.tree.on_error = self.on_app_command_error
        self.health = HealthReporter(store.path) if store.path else None

    def board_links(self, guild_id: int, guild, day: date, game: str = "all"):
        if self.store.path:
            return leaderboard_links(
                self.store.path,
                guild_id,
                getattr(guild, "name", "Daily Games"),
                day.isoformat(),
                game,
            )
        return None

    async def ensure_wiki_route(self, day: date):
        if self.store.wiki_route(day) is not None:
            return
        async with self.wiki_route_lock:
            now = monotonic()
            self.wiki_retry = {key: due for key, due in self.wiki_retry.items() if due > now}
            if self.store.wiki_route(day) is not None or day in self.wiki_retry:
                return
            route = await fetch_route(day)
            if route is None:
                self.wiki_retry[day] = monotonic() + 60
                log.warning("Wiki Game route unavailable for %s", day)
                return
            if self.store.wiki_route(day) is None:
                self.store.register_wiki_route(day, *route)

    async def daily_reset(self, cfg: ServerConfig, day: date, now: datetime):
        lineup = self.store.rotation(cfg.guild_id).games_on(day)
        if Game.WIKI in lineup:
            await self.ensure_wiki_route(day)
        return await next_reset(now) if Game.TIMEGUESSR in lineup else None

    def report_health(self, **changes):
        if self.health is None:
            return
        try:
            self.health.record(**changes)
        except OSError:
            log.warning("Could not update local bot health record", exc_info=True)

    async def setup_hook(self):
        self.add_view(DailyPanel(self))
        await self.add_cog(CompetitionCommands(self))
        try:
            if self.dev_guild_id:
                guild = discord.Object(id=self.dev_guild_id)
                self.tree.copy_global_to(guild=guild)
                await self.tree.sync(guild=guild)
                log.info("Slash commands synced to development server %s", self.dev_guild_id)
            else:
                await self.tree.sync()
                log.info("Slash commands synced globally")
        except discord.Forbidden as exc:
            if self.dev_guild_id:
                detail = (
                    f"Could not register slash commands in development server {self.dev_guild_id}. "
                    "Check DEV_GUILD_ID in .env: right-click the server and Copy Server ID "
                    "(not a channel or application ID). Install this same bot application "
                    "to that server using Guild Install with bot and applications.commands scopes."
                )
            else:
                detail = (
                    "Could not register global slash commands. Check the application's "
                    "installation settings and reinstall it with bot and "
                    "applications.commands scopes."
                )
            raise CommandSyncError(f"{detail} Discord error: {exc.code} ({exc.text}).") from exc
        self.daily_tick.start()

    async def close(self):
        self.daily_tick.cancel()
        self.report_health(gateway="stopped")
        await super().close()

    async def on_ready(self):
        self.record_gateway_connection()
        log.info(
            "Connected as %s (%s); %s configured servers",
            self.user,
            self.user.id,
            len(self.store.configs()),
        )
        if self.store.path:
            for cfg in self.store.configs():
                guild = self.get_guild(cfg.guild_id)
                if guild:
                    leaderboard_links(self.store.path, guild.id, guild.name, "today", "all")
        await self.recover_all()

    async def on_disconnect(self):
        self.gateway_connected = False
        self.report_health(gateway="disconnected")
        self.needs_recovery.update(cfg.guild_id for cfg in self.store.configs())

    async def on_resumed(self):
        self.record_gateway_connection()
        await self.recover_all()

    def record_gateway_connection(self):
        now = datetime.now(UTC)
        self.gateway_connected = True
        self.record_bot_online(now)
        self.report_health(gateway="connected", gateway_at=now.isoformat())

    def record_bot_online(self, now: datetime):
        try:
            self.store.record_bot_online(now)
        except sqlite3.Error:
            log.warning("Could not save bot availability", exc_info=True)

    async def recover_all(self):
        for cfg in self.store.configs():
            if self.get_guild(cfg.guild_id):
                try:
                    async with self.guild_locks[cfg.guild_id]:
                        await self.recover_locked(cfg)
                except Exception:
                    log.exception("Recovery failed for server %s", cfg.guild_id)

    async def recover_locked(self, cfg: ServerConfig, before: discord.abc.Snowflake | None = None):
        """Call while holding the server lock. Advance only after processing each message."""
        channel = self.get_channel(cfg.input_channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Configured results channel is unavailable.")
        cursor = self.store.cursor(cfg.guild_id)
        after = (
            discord.Object(id=cursor)
            if cursor
            else boundary(cfg.started_day, cfg.timezone, cfg.cutoff).astimezone(UTC)
        )
        # Original Discord creation times, not recovery time, determine eligibility.
        options = {"limit": None, "after": after, "oldest_first": True}
        if before is not None:
            options["before"] = before
        async for message in channel.history(**options):
            await self.ingest(message, cfg, feedback=False)
            self.store.advance_cursor(cfg.guild_id, message.id)
        for prompt in self.store.open_thread_prompts(cfg.guild_id):
            thread = self.get_channel(prompt["thread_id"])
            if thread is None:
                thread = await self.fetch_channel(prompt["thread_id"])
            if (
                not isinstance(thread, discord.Thread)
                or thread.guild.id != cfg.guild_id
                or thread.parent_id != prompt["output_channel_id"]
            ):
                raise ValueError("Configured results thread is unavailable.")
            day = date.fromisoformat(prompt["day"])
            after = (
                discord.Object(id=prompt["thread_cursor"])
                if prompt["thread_cursor"]
                else boundary(day, cfg.timezone, cfg.cutoff).astimezone(UTC)
            )
            options = {"limit": None, "after": after, "oldest_first": True}
            if before is not None:
                options["before"] = before
            async for message in thread.history(**options):
                await self.ingest(message, cfg, feedback=False)
                self.store.advance_thread_cursor(cfg.guild_id, day, message.id)
        self.needs_recovery.discard(cfg.guild_id)

    async def ingest(self, message: discord.Message, cfg: ServerConfig, *, feedback: bool):
        if message.author.bot or message.webhook_id:
            return
        parsed, errors = parse_message(message.content)
        errors = [parser_error(cfg.language, error) for error in errors]
        if not parsed and not errors:
            return
        source_day = active_day(message.created_at, cfg)
        if message.channel.id == cfg.input_channel_id:
            if self.store.mode_for_day(cfg.guild_id, source_day) == "thread":
                prompt = self.store.prompt(cfg.guild_id, source_day)
                if (
                    prompt is not None
                    and prompt["thread_id"] is not None
                    and message.created_at >= discord.utils.snowflake_time(prompt["message_id"])
                ):
                    if feedback:
                        await self.suppress_result_preview(message, cfg)
                        try:
                            await message.reply(
                                phrase(
                                    cfg.language,
                                    f"Post today's Share results in <#{prompt['thread_id']}>.",
                                    "Poste deine heutigen Spielergebnisse in "
                                    f"<#{prompt['thread_id']}>.",
                                ),
                                mention_author=False,
                                allowed_mentions=discord.AllowedMentions.none(),
                            )
                        except DISCORD_FEEDBACK_ERRORS:
                            log.warning("Could not redirect result in server %s", cfg.guild_id)
                    return
        else:
            prompt = self.store.prompt_for_thread(cfg.guild_id, message.channel.id)
            if prompt is None:
                return
            if source_day != date.fromisoformat(prompt["day"]):
                if feedback:
                    await self.suppress_result_preview(message, cfg)
                    current = self.store.prompt(cfg.guild_id, source_day)
                    destination = (
                        f"<#{current['thread_id']}>"
                        if current is not None and current["thread_id"]
                        else "today's results thread"
                    )
                    try:
                        await message.reply(
                            phrase(
                                cfg.language,
                                f"This thread is for {prompt['day']}. "
                                f"Post today's results in {destination}.",
                                f"Dieser Thread gehört zum {prompt['day']}. "
                                f"Poste heutige Ergebnisse in {destination}.",
                            ),
                            mention_author=False,
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except DISCORD_FEEDBACK_ERRORS:
                        log.warning("Could not redirect result in server %s", cfg.guild_id)
                return
        if message.edited_at is not None:
            # History exposes only the edited content, so we cannot reconstruct the
            # original submission or establish whether its score changed after cutoff.
            if feedback:
                try:
                    await message.reply(
                        phrase(
                            cfg.language,
                            "Edited results are not imported. Paste a fresh Share result instead.",
                            "Bearbeitete Ergebnisse werden nicht importiert. "
                            "Poste einen neuen Teilen-Text.",
                        ),
                        mention_author=False,
                    )
                except DISCORD_FEEDBACK_ERRORS:
                    log.warning("Could not reply to edited result in server %s", cfg.guild_id)
            return
        accepted, rejected = await self.record_share_results(
            cfg, parsed, message.author, message.id, message.channel.id, message.created_at
        )
        if not feedback:
            return
        acknowledged = False
        try:
            await message.add_reaction("✅" if accepted else "⚠️")
            acknowledged = True
        except DISCORD_FEEDBACK_ERRORS as exc:
            log.warning("Could not acknowledge result in server %s: %s", cfg.guild_id, exc)
        if accepted and acknowledged:
            if len(accepted) == 1:
                day = active_day(message.created_at, cfg)
                (game,) = accepted
                days = self.store.days_by_game(cfg.guild_id, message.author.id, day)[game]
                streak = streak_lengths(
                    days,
                    day,
                    self.store.rotation(cfg.guild_id),
                    game,
                    paused_days=streak_pause_days(self.store.db, cfg, day),
                )
                markers = streak_reactions(streak["current"])
            else:
                # Several games can share a message. One set of reaction icons cannot
                # associate separate numbers with each game, so show the fire only.
                markers = ["🔥"]
            for emoji in markers:
                try:
                    await message.add_reaction(emoji)
                except DISCORD_FEEDBACK_ERRORS:
                    log.warning("Could not add streak reaction in server %s", cfg.guild_id)
                    break
        # A Share message can contain a game URL. Suppress its preview without
        # changing the player's text, and leave ordinary chat links alone.
        await self.suppress_result_preview(message, cfg)
        if errors or rejected:
            try:
                await message.reply(
                    "\n".join([*accepted.values(), *rejected, *errors])[:1800],
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except DISCORD_FEEDBACK_ERRORS:
                log.warning("Could not send result feedback in server %s", cfg.guild_id)

    async def record_share_results(
        self,
        cfg: ServerConfig,
        parsed: list[ParsedResult],
        player: discord.Member | discord.User,
        source_id: int,
        channel_id: int,
        submitted_at: datetime,
    ) -> tuple[dict[Game, str], list[str]]:
        day = active_day(submitted_at, cfg)
        lineup = self.store.rotation(cfg.guild_id).games_on(day)
        if Game.WIKI in lineup and any(result.game == Game.WIKI for result in parsed):
            if not self.store.board(cfg.guild_id, day):
                await self.ensure_wiki_route(day)
        accepted, rejected = {}, []
        for result in parsed:
            outcome = accept_result(
                self.store,
                cfg,
                result,
                user_id=player.id,
                display_name=player.display_name,
                message_id=source_id,
                channel_id=channel_id,
                submitted_at=submitted_at,
                allowed_channel_id=channel_id,
                language=cfg.language,
            )
            detail = f"{GAME_TITLES[result.game]}: {outcome.detail}"
            if outcome.status in ("accepted", "recorded"):
                accepted.setdefault(result.game, detail)
            elif outcome.status != "ignored":
                rejected.append(detail)
        return accepted, rejected

    def is_current_panel(
        self, cfg: ServerConfig, interaction: discord.Interaction, panel_id: int | None
    ) -> bool:
        day = active_day(interaction.created_at, cfg)
        prompt = self.store.prompt(cfg.guild_id, day)
        return bool(
            panel_id
            and prompt
            and prompt["message_id"] == panel_id
            and prompt["output_channel_id"] == interaction.channel_id
            and self.store.mode_for_day(cfg.guild_id, day) == "panel"
        )

    async def open_result_form(self, interaction: discord.Interaction):
        cfg = self.store.config(interaction.guild_id) if interaction.guild_id else None
        panel_id = interaction.message.id if interaction.message else None
        if cfg and panel_id and self.is_current_panel(cfg, interaction, panel_id):
            await interaction.response.send_modal(ResultForm(self, panel_id, cfg.language))
            return
        await interaction.response.send_message(
            closed_panel_message(cfg),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def save_form_locked(
        self, cfg: ServerConfig, interaction: discord.Interaction, share: str
    ) -> tuple[str, bool]:
        if cfg.guild_id in self.needs_recovery:
            await self.recover_locked(cfg, before=discord.Object(id=interaction.id))
        parsed, errors = parse_message(share)
        accepted, rejected = await self.record_share_results(
            cfg,
            parsed,
            interaction.user,
            interaction.id,
            interaction.channel_id,
            interaction.created_at,
        )
        lines = [
            *(f"✅ {detail}" for detail in accepted.values()),
            *rejected,
            *(parser_error(cfg.language, error) for error in errors),
        ]
        feedback = "\n".join(lines) or phrase(
            cfg.language,
            "Paste the full result copied with the game's Share button.",
            "Füge das vollständige Ergebnis über die Teilen-Funktion des Spiels ein.",
        )
        if accepted:
            day = active_day(interaction.created_at, cfg)
            try:
                summary = submission_summary(
                    self.store,
                    cfg,
                    day,
                    interaction.user.id,
                    lpwg=cfg.guild_id == self.lpwg_guild_id,
                )
                feedback = f"{summary}\n\n{feedback}"
            except Exception:
                log.exception("Weekly summary unavailable for server %s", cfg.guild_id)
        return feedback, bool(accepted)

    async def submit_result_form(self, interaction: discord.Interaction, panel_id: int, share: str):
        guild_id = interaction.guild_id
        if guild_id is None:
            await interaction.response.send_message(closed_panel_message(None), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        refresh = False
        async with self.guild_locks[guild_id]:
            cfg = self.store.config(guild_id)
            if not cfg or not self.is_current_panel(cfg, interaction, panel_id):
                feedback = closed_panel_message(cfg)
            else:
                try:
                    feedback, refresh = await self.save_form_locked(cfg, interaction, share)
                except Exception:
                    log.exception("Result form processing failed for server %s", cfg.guild_id)
                    feedback = phrase(
                        cfg.language,
                        "Could not finish saving. Check **My dashboard** before trying again.",
                        "Speichern fehlgeschlagen. Prüfe **Meine Übersicht** vor einem "
                        "neuen Versuch.",
                    )
        await interaction.edit_original_response(
            content=feedback[:1800], allowed_mentions=discord.AllowedMentions.none()
        )

        if refresh:
            async with self.guild_locks[guild_id]:
                now = datetime.now(UTC)
                day = active_day(interaction.created_at, cfg)
                if active_day(now, cfg) == day:
                    try:
                        await self.publish_panel_locked(cfg, day, now)
                    except Exception:
                        log.exception("Panel refresh failed for server %s", guild_id)

    async def send_player_dashboard(self, interaction: discord.Interaction):
        cfg = self.store.config(interaction.guild_id) if interaction.guild_id else None
        if cfg is None:
            await interaction.response.send_message(
                "An admin must run `/setup` before results can be recorded here.", ephemeral=True
            )
            return
        embed = dashboard_embed(
            self.store,
            cfg,
            active_day(interaction.created_at, cfg),
            interaction.user.id,
            lpwg=cfg.guild_id == self.lpwg_guild_id,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def suppress_result_preview(self, message: discord.Message, cfg: ServerConfig):
        if (
            not message.flags.suppress_embeds
            and message.channel.permissions_for(message.guild.me).manage_messages
        ):
            try:
                await message.edit(suppress=True)
            except DISCORD_FEEDBACK_ERRORS:
                log.warning("Could not suppress result link preview in server %s", cfg.guild_id)

    async def on_message(self, message: discord.Message):
        if message.author.bot or message.webhook_id or message.guild is None:
            return
        cfg = self.store.config(message.guild.id)
        is_results_source = cfg and (
            message.channel.id == cfg.input_channel_id
            or self.store.prompt_for_thread(cfg.guild_id, message.channel.id) is not None
        )
        if is_results_source:
            async with self.guild_locks[cfg.guild_id]:
                try:
                    if cfg.guild_id in self.needs_recovery:
                        # Leave this live event out of history so it still gets feedback.
                        await self.recover_locked_before(cfg, message)
                    await self.ingest(message, cfg, feedback=True)
                    if message.channel.id == cfg.input_channel_id:
                        self.store.advance_cursor(cfg.guild_id, message.id)
                    else:
                        prompt = self.store.prompt_for_thread(cfg.guild_id, message.channel.id)
                        self.store.advance_thread_cursor(
                            cfg.guild_id, date.fromisoformat(prompt["day"]), message.id
                        )
                except Exception:
                    self.needs_recovery.add(cfg.guild_id)
                    log.exception("Submission processing failed for server %s", cfg.guild_id)
                    try:
                        await message.reply(
                            phrase(
                                cfg.language,
                                "Could not save this result. Please try again shortly.",
                                "Ergebnis konnte nicht gespeichert werden. "
                                "Versuche es gleich noch einmal.",
                            ),
                            mention_author=False,
                        )
                    except DISCORD_FEEDBACK_ERRORS:
                        log.warning("Could not send save error in server %s", cfg.guild_id)
        await self.process_commands(message)

    async def recover_locked_before(self, cfg: ServerConfig, current: discord.Message):
        await self.recover_locked(cfg, before=current)

    @tasks.loop(seconds=30, reconnect=True)
    async def daily_tick(self):
        now = datetime.now(UTC)
        if self.gateway_connected and self.is_ready():
            self.record_bot_online(now)
        errors = 0
        for cfg in self.store.configs():
            if not self.get_guild(cfg.guild_id):
                continue
            try:
                async with self.guild_locks[cfg.guild_id]:
                    active = active_day(now, cfg)
                    mode = self.store.mode_for_day(cfg.guild_id, active)
                    if mode == "thread":
                        await self.publish_thread_prompt_safely(cfg, active, now)
                    elif mode == "panel":
                        try:
                            await self.publish_panel_locked(cfg, active, now)
                        except DISCORD_FEEDBACK_ERRORS:
                            log.warning("Could not publish daily panel in server %s", cfg.guild_id)
                    # Always recover before freezing to include pre-cutoff messages missed offline.
                    await self.recover_locked(cfg)
                    day = cfg.started_day
                    while post_due_at(day, cfg) <= now:
                        board = self.store.board(cfg.guild_id, day)
                        if board is None:
                            snapshot = make_snapshot(
                                self.store.results(cfg.guild_id, day),
                                day,
                                cfg,
                                self.store.rotation(cfg.guild_id).games_on(day),
                            )
                            self.store.freeze(cfg.guild_id, day, cfg.output_channel_id, snapshot)
                        await self.publish_locked(cfg, day, now)
                        next_day = day + timedelta(days=1)
                        if self.store.mode_for_day(cfg.guild_id, next_day) == "channel":
                            await self.publish_prompt_locked(cfg, next_day, now)
                        day += timedelta(days=1)
                    await self.publish_weekly_leaders_locked(cfg, active, now)
            except Exception:
                errors += 1
                log.exception("Daily scheduling failed for server %s; will retry", cfg.guild_id)
        self.report_health(scheduler_at=now.isoformat(), scheduler_errors=errors)

    @daily_tick.before_loop
    async def before_daily_tick(self):
        await self.wait_until_ready()

    async def publish_weekly_leaders_locked(self, cfg: ServerConfig, day: date, now: datetime):
        if day.weekday() != 6 or day < cfg.started_day:
            return
        due = boundary(day, cfg.timezone, "20:00")
        if now < due or now.astimezone(due.tzinfo).date() != day:
            return
        if not self.store.weekly_ping_enabled(cfg.guild_id):
            return
        record = self.store.weekly_announcement(cfg.guild_id, day)
        if record and record["message_id"] is not None:
            return
        channel_id = record["output_channel_id"] if record else cfg.output_channel_id
        channel = self.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Weekly announcement channel is unavailable.")
        marker = f"Daily Podium · {day} · 20:00"
        if record:
            after = datetime.fromisoformat(record["attempted_at"]) - timedelta(seconds=5)
            async for message in channel.history(limit=None, after=after):
                if message.author.id == self.user.id and message.content.endswith(marker):
                    self.store.finish_weekly_announcement(cfg.guild_id, day, message.id)
                    return

        # Recovery may run late. Recalculate Sunday using only results in by 20:00.
        snapshots = self.store.finalized_snapshots(
            cfg.guild_id, day - timedelta(days=6), day - timedelta(days=1)
        )
        sunday = [r for r in self.store.results(cfg.guild_id, day) if r.submitted_at <= due]
        lineup = self.store.rotation(cfg.guild_id).games_on(day)
        snapshots.append(make_snapshot(sunday, day, cfg, lineup))
        rows = weekly_snapshot(snapshots, day, cfg.started_day)["rows"]
        leaders = [discord.Object(id=r["user_id"]) for r in rows if r["rank"] == 1 and r["points"]]
        if not leaders:
            return
        points = rows[0]["points"]
        title = phrase(
            cfg.language,
            f"🏆 **Weekly leaders at 20:00** · {points} pts · provisional",
            f"🏆 **Wochenspitze um 20 Uhr** · {points} Pkt. · vorläufig",
        )
        mentions = " ".join(f"<@{user.id}>" for user in leaders)
        if not record:
            self.store.start_weekly_announcement(cfg, day, now)
        sent = await channel.send(
            content=f"{title}\n{mentions}\n-# {marker}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=leaders, replied_user=False
            ),
        )
        self.store.finish_weekly_announcement(cfg.guild_id, day, sent.id)

    async def publish_locked(self, cfg: ServerConfig, day: date, now: datetime):
        board = self.store.board(cfg.guild_id, day)
        if board is None:
            return
        details = self.store.details(cfg.guild_id, day)
        if board["message_id"] is not None:
            if details:
                await self.publish_details_safely(cfg, day, now)
            return
        prompt = self.store.prompt(cfg.guild_id, day)
        mode = self.store.mode_for_day(cfg.guild_id, day)
        compact_thread = (
            prompt is not None and prompt["announcement_style"] == "compact" and mode == "thread"
        )
        if compact_thread and prompt is not None and prompt["thread_id"] is not None:
            channel = self.get_channel(prompt["thread_id"])
            if channel is None:
                channel = await self.fetch_channel(prompt["thread_id"])
            if (
                not isinstance(channel, discord.Thread)
                or channel.guild.id != cfg.guild_id
                or channel.parent_id != prompt["output_channel_id"]
            ):
                raise ValueError("Daily results thread is unavailable for the final board.")
            if channel.archived:
                await channel.edit(archived=False)
        else:
            channel = self.get_channel(board["output_channel_id"])
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
                raise ValueError("Daily board channel is unavailable.")
            if compact_thread:
                log.warning(
                    "Daily results thread missing; final board falls back to board channel: "
                    "server=%s day=%s",
                    cfg.guild_id,
                    day,
                )
        snapshot = json.loads(board["snapshot"])
        if details is None and board["attempted_at"] is None:
            summary = compact_boards(
                snapshot, final=True, scheduled=True, limit=10, language=cfg.language
            )[0]
            links = self.board_links(cfg.guild_id, self.get_guild(cfg.guild_id), day)
            if links:
                summary.description = summary.description.replace(
                    phrase(
                        cfg.language,
                        "full standings: `!lb`",
                        "vollständige Rangliste: `!lb`",
                    ),
                    phrase(
                        cfg.language,
                        "full standings in the browser",
                        "vollständige Rangliste im Browser",
                    ),
                )
                add_board_links(summary, links, cfg.language)
            monday = day - timedelta(days=day.weekday())
            weekly = weekly_snapshot(
                self.store.finalized_snapshots(cfg.guild_id, monday, day),
                day,
                cfg.started_day,
            )
            extra_embeds = (
                [
                    daily_highlights(snapshot, cfg.language),
                    *(
                        board_embeds(
                            snapshot,
                            cfg.guild_id,
                            final=True,
                            language=cfg.language,
                        )
                        if mode != "panel"
                        else []
                    ),
                    weekly_embed(weekly, cfg.language),
                ]
                if snapshot["rows"]
                else []
            )
            for index, embed in enumerate(extra_embeds, start=1):
                embed.color = MAUVE
                # Keep the weekly coverage explanation when adding the reconciliation marker.
                prior_footer = embed.footer.text or ""
                embed.set_footer(
                    text=(
                        f"Daily Podium · {day} · Details {index}/{len(extra_embeds)}"
                        + (
                            f" · {prior_footer}"
                            if embed.title.startswith(("This week", "Diese Woche"))
                            else ""
                        )
                    )
                )
            self.store.plan_details(
                cfg.guild_id,
                day,
                {
                    "summary": summary.to_dict(),
                    "embeds": [embed.to_dict() for embed in extra_embeds],
                },
            )
            details = self.store.details(cfg.guild_id, day)
        # Already-attempted old boards retain their previous layout and page markers.
        delivery = json.loads(details["payload"]) if details else None
        embeds = (
            [discord.Embed.from_dict(delivery["summary"])]
            if delivery
            else (
                board_embeds(
                    snapshot, cfg.guild_id, final=True, scheduled=True, language=cfg.language
                )
            )
        )
        inline_details = mode == "panel" or compact_thread and isinstance(channel, discord.Thread)
        extra = (
            [discord.Embed.from_dict(item) for item in delivery["embeds"]]
            if delivery and inline_details
            else []
        )
        bundle = [*embeds, *extra]
        can_bundle = bool(extra) and len(bundle) <= 10 and sum(map(len, bundle)) <= 6000
        planned_footers = {embed.footer.text for embed in (bundle if can_bundle else embeds)}
        marker = board_marker(cfg.guild_id, day)
        # If a send timed out or we crashed after Discord accepted it, find the existing post.
        # Check each page separately: a crash partway through a large board resumes its pages.
        found = {}
        if board["attempted_at"]:
            attempt = datetime.fromisoformat(board["attempted_at"])
            async for message in channel.history(
                limit=None, after=attempt - timedelta(seconds=5), oldest_first=True
            ):
                if message.author.id != self.user.id:
                    continue
                for embed in message.embeds:
                    footer = embed.footer.text or ""
                    if footer.startswith(marker + " · page ") or footer in planned_footers:
                        found[footer] = message.id
        last_id = None
        # An edit can be retried safely. Reserve attempted_at for separate sends.
        if (
            mode == "panel"
            and prompt is not None
            and prompt["message_id"]
            and prompt["output_channel_id"] == channel.id
            and not board["attempted_at"]
        ):
            panel = channel.get_partial_message(prompt["message_id"])
            try:
                await panel.edit(
                    embeds=bundle if can_bundle else embeds,
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                last_id = panel.id
            except discord.NotFound:
                log.info("Panel deleted, sending final standings for %s", day)
        if last_id is None and not board["attempted_at"]:
            self.store.mark_attempt(cfg.guild_id, day, now)
        if last_id is None and can_bundle and embeds[0].footer.text not in found:
            message = await channel.send(
                embeds=bundle, allowed_mentions=discord.AllowedMentions.none(), silent=True
            )
            last_id = message.id
            found.update({embed.footer.text: message.id for embed in bundle})
        elif last_id is None:
            for embed in embeds:
                footer = embed.footer.text
                if footer in found:
                    last_id = found[footer]
                    continue
                message = await channel.send(
                    embed=embed, allowed_mentions=discord.AllowedMentions.none()
                )
                last_id = message.id
        if mode == "panel" and details:
            self.store.update_details(cfg.guild_id, day, complete=True)
        elif can_bundle and all(found.get(embed.footer.text) == last_id for embed in bundle):
            # Save this before the board ID so a crash can't repost the bundled details.
            self.store.update_details(cfg.guild_id, day, thread_id=channel.id, complete=True)
        self.store.mark_posted(cfg.guild_id, day, last_id)
        self.report_health(
            last_final_post_at=datetime.now(UTC).isoformat(),
            last_final_post_day=day.isoformat(),
            last_final_post_server_id=str(cfg.guild_id),
        )
        log.info("Daily board posted/reconciled: server=%s day=%s", cfg.guild_id, day)
        if details:
            await self.publish_details_safely(cfg, day, now)

    async def waiting_for_timeguessr(self, cfg: ServerConfig, day: date, now: datetime) -> bool:
        if now >= boundary(day, cfg.timezone, "12:00"):
            return False
        if Game.TIMEGUESSR not in self.store.rotation(cfg.guild_id).games_on(day):
            return False
        expected = self.store.puzzle_for_day(cfg.guild_id, Game.TIMEGUESSR, day)
        live = await current_daily_puzzle()
        puzzle = int(expected or ANCHORS[Game.TIMEGUESSR] + (day - ANCHOR_DAY).days)
        return live is not None and live < puzzle

    async def find_prompt(self, channel, prompt, cfg: ServerConfig, day: date, *, panel=False):
        """Recover a send that Discord accepted before its ID could be saved."""
        if not prompt["attempted_at"]:
            return None
        after = datetime.fromisoformat(prompt["attempted_at"]) - timedelta(seconds=5)
        marker = prompt_marker(cfg.guild_id, day)
        async for message in channel.history(limit=None, after=after, oldest_first=True):
            if message.author.id != self.user.id:
                continue
            for embed in message.embeds:
                if embed.footer.text == marker or (panel and matches_panel(embed, day)):
                    return message
        return None

    async def publish_prompt_locked(self, cfg: ServerConfig, day: date, now: datetime):
        """Post today's links after the previous board, reconciling ambiguous sends."""
        if self.store.mode_for_day(cfg.guild_id, day) != "channel":
            return
        if day != active_day(now, cfg):
            return
        if now < boundary(day, cfg.timezone, "08:05").astimezone(UTC):
            return
        board = self.store.board(cfg.guild_id, day - timedelta(days=1))
        if board is None or board["message_id"] is None:
            return
        self.store.plan_prompt(cfg.guild_id, day, board["output_channel_id"])
        prompt = self.store.prompt(cfg.guild_id, day)
        if prompt["message_id"] is not None:
            await self.unpin_previous_prompts_locked(cfg.guild_id, day)
            return
        if prompt["retry_at"] and datetime.fromisoformat(prompt["retry_at"]) > now:
            return
        channel = self.get_channel(prompt["output_channel_id"])
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Daily links channel is unavailable.")
        found = await self.find_prompt(channel, prompt, cfg, day)
        if found:
            self.store.mark_prompt_posted(cfg.guild_id, day, found.id)
            await self.unpin_previous_prompts_locked(cfg.guild_id, day)
            return
        if await self.waiting_for_timeguessr(cfg, day, now):
            self.store.defer_prompt(cfg.guild_id, day, now + timedelta(minutes=5))
            return
        embed = status_embed(
            self.store, cfg, day, await self.daily_reset(cfg, day, now), scheduled=True
        )
        if not prompt["attempted_at"]:
            self.store.mark_prompt_attempt(cfg.guild_id, day, now)
        message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        self.store.mark_prompt_posted(cfg.guild_id, day, message.id)
        await self.unpin_previous_prompts_locked(cfg.guild_id, day)
        log.info("Daily links posted/reconciled: server=%s day=%s", cfg.guild_id, day)

    async def publish_panel_locked(self, cfg: ServerConfig, day: date, now: datetime):
        self.store.plan_prompt(cfg.guild_id, day, cfg.input_channel_id)
        prompt = self.store.prompt(cfg.guild_id, day)
        channel = self.get_channel(prompt["output_channel_id"])
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Daily challenge channel is unavailable.")
        message_id = prompt["message_id"]
        rotation = self.store.rotation(cfg.guild_id)
        lineup = rotation.games_on(day)
        lpwg = cfg.guild_id == self.lpwg_guild_id
        if lpwg and set(lineup) == set(LPWG_ORDER):
            lineup = LPWG_ORDER
        embed = panel_embed(cfg, day, weekly_leaders(self.store, cfg, day, rotation), lpwg=lpwg)
        links = self.board_links(cfg.guild_id, channel.guild, day)
        url = links["server"] if links else None
        content = (embed.to_dict(), lineup, url)
        if self.panel_content.get(cfg.guild_id) != (message_id, content):
            view = DailyPanel(self, cfg.language, lineup, url)
            if message_id is None:
                message = await self.find_prompt(channel, prompt, cfg, day, panel=True)
            else:
                message = await channel.fetch_message(message_id)
            mentions = discord.AllowedMentions.none()
            if message is None:
                self.store.mark_prompt_attempt(cfg.guild_id, day, now)
                message = await channel.send(embed=embed, view=view, allowed_mentions=mentions)
            else:
                await message.edit(embed=embed, view=view, allowed_mentions=mentions)
            if message_id is None:
                self.store.mark_prompt_posted(cfg.guild_id, day, message.id)
            self.panel_content[cfg.guild_id] = (message.id, content)
        await self.unpin_previous_prompts_locked(cfg.guild_id, day)

    async def publish_thread_prompt_safely(self, cfg: ServerConfig, day: date, now: datetime):
        try:
            await self.publish_thread_prompt_locked(cfg, day, now)
        except Exception:
            log.exception("Daily results thread unavailable: server=%s day=%s", cfg.guild_id, day)

    async def publish_thread_prompt_locked(self, cfg: ServerConfig, day: date, now: datetime):
        """Create the day's pinned entry point, then enrich it at the morning hour."""
        if day != active_day(now, cfg) or self.store.mode_for_day(cfg.guild_id, day) != "thread":
            return
        self.store.plan_prompt(cfg.guild_id, day, cfg.input_channel_id, cfg.announcement_style)
        prompt = self.store.prompt(cfg.guild_id, day)
        style = prompt["announcement_style"]
        presentation_cfg = replace(cfg, announcement_style=style)
        channel = self.get_channel(prompt["output_channel_id"])
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Daily results parent channel is unavailable.")
        if prompt["message_id"] is None:
            found = await self.find_prompt(channel, prompt, cfg, day)
            if found is None:
                if not prompt["attempted_at"]:
                    self.store.mark_prompt_attempt(cfg.guild_id, day, now)
                found = await channel.send(
                    embed=thread_prompt_embed(presentation_cfg, day),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            self.store.mark_prompt_posted(cfg.guild_id, day, found.id)
            prompt = self.store.prompt(cfg.guild_id, day)
        thread = self.get_channel(prompt["thread_id"] or prompt["message_id"])
        if thread is None:
            try:
                thread = await self.fetch_channel(prompt["thread_id"] or prompt["message_id"])
            except discord.NotFound:
                thread = await channel.create_thread(
                    name=phrase(
                        cfg.language,
                        f"Daily Games · {day} · results",
                        f"Daily Games · {day} · Ergebnisse",
                    ),
                    message=discord.Object(id=prompt["message_id"]),
                    auto_archive_duration=1440,
                    reason="Daily game results",
                )
        if (
            not isinstance(thread, discord.Thread)
            or thread.guild.id != cfg.guild_id
            or thread.parent_id != channel.id
        ):
            raise ValueError("Daily results thread does not match its parent channel.")
        if thread.locked:
            raise ValueError("Daily results thread is locked by a moderator.")
        if thread.archived:
            await thread.edit(archived=False)
        if prompt["thread_id"] is None:
            self.store.mark_prompt_thread(cfg.guild_id, day, thread.id)
            prompt = self.store.prompt(cfg.guild_id, day)
        parent_message = None
        morning_due = now >= boundary(day, cfg.timezone, "08:05").astimezone(UTC)
        # Also update a legacy opening post the first time its thread gets a guide.
        refresh_parent = not prompt["linked"] or prompt["guide_message_id"] is None
        update_header = (
            style == "compact" and morning_due and (not prompt["header_updated"] or refresh_parent)
        )
        if refresh_parent or not prompt["pinned"] or update_header:
            parent_message = await channel.fetch_message(prompt["message_id"])
        if refresh_parent and not update_header:
            await parent_message.edit(embed=thread_prompt_embed(presentation_cfg, day, thread.id))
            self.store.mark_prompt_flag(cfg.guild_id, day, "linked")
        if not prompt["pinned"]:
            try:
                if not parent_message.pinned:
                    await parent_message.pin(reason="Current Daily Games results thread")
                self.store.mark_prompt_flag(cfg.guild_id, day, "pinned")
            except discord.HTTPException:
                log.warning("Could not pin daily results prompt in server %s", cfg.guild_id)
        if self.store.prompt(cfg.guild_id, day)["pinned"]:
            await self.unpin_previous_prompts_locked(cfg.guild_id, day)
        if update_header:
            yesterday = self.store.board(cfg.guild_id, day - timedelta(days=1))
            monthly = period_snapshot(
                self.store.finalized_snapshots(
                    cfg.guild_id, day.replace(day=1), day - timedelta(days=1)
                ),
                day,
                cfg.started_day,
                "month",
            )
            await parent_message.edit(
                embed=compact_announcement_embed(
                    cfg,
                    day,
                    thread.id,
                    monthly,
                    json.loads(yesterday["snapshot"]) if yesterday else None,
                )
            )
            self.store.mark_prompt_flag(cfg.guild_id, day, "linked")
            self.store.mark_prompt_flag(cfg.guild_id, day, "header_updated")

        await self.publish_thread_guide(thread, presentation_cfg, day, now, morning_due)

    async def publish_thread_guide(
        self, thread: discord.Thread, cfg: ServerConfig, day: date, now: datetime, morning_due: bool
    ):
        prompt = self.store.prompt(cfg.guild_id, day)
        guide_id = prompt["guide_message_id"]
        guide = None
        if guide_id is None:
            # Recover an uncertain send or a guide posted by the previous version.
            async for message in thread.history(
                limit=None, after=boundary(day, cfg.timezone, cfg.cutoff), oldest_first=True
            ):
                if message.author.id == self.user.id and any(
                    item.title == thread_guide_title(day)
                    or item.footer.text == links_marker(cfg.guild_id, day)
                    for item in message.embeds
                ):
                    guide = message
                    break
            if guide is None:
                guide = await thread.send(
                    embed=thread_guide_embed(self.store, cfg, day, now),
                    allowed_mentions=discord.AllowedMentions.none(),
                    silent=True,
                )
            guide_id = guide.id
            self.store.mark_prompt_guide(cfg.guild_id, day, guide_id)
            prompt = self.store.prompt(cfg.guild_id, day)
        if not prompt["guide_pinned"]:
            try:
                if guide is None:
                    guide = await thread.fetch_message(guide_id)
                if not guide.pinned:
                    await guide.pin(reason="Today's game links and submission instructions")
                self.store.mark_prompt_flag(cfg.guild_id, day, "guide_pinned")
            except discord.HTTPException:
                log.warning("Could not pin daily game guide in server %s", cfg.guild_id)
        if self.checked_thread_guides.get(cfg.guild_id) != guide_id:
            try:
                if guide is None:
                    guide = await thread.fetch_message(guide_id)
            except discord.NotFound:
                pass
            else:
                if any(
                    item.footer.text == links_marker(cfg.guild_id, day) for item in guide.embeds
                ):
                    await guide.edit(embed=thread_guide_embed(self.store, cfg, day, now))
            self.checked_thread_guides[cfg.guild_id] = guide_id
        if not morning_due or prompt["morning_updated"]:
            return
        if await self.waiting_for_timeguessr(cfg, day, now):
            return
        if guide is None:
            guide = await thread.fetch_message(guide_id)
        await guide.edit(
            embed=thread_guide_embed(
                self.store, cfg, day, now, await self.daily_reset(cfg, day, now)
            )
        )
        self.store.mark_prompt_flag(cfg.guild_id, day, "morning_updated")

    async def unpin_previous_prompts_locked(self, guild_id: int, day: date):
        for old in self.store.pinned_prompts(guild_id, day):
            channel = self.get_channel(old["output_channel_id"])
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                message = await channel.fetch_message(old["message_id"])
                if message.author.id == self.user.id and message.pinned:
                    await message.unpin(reason="Replaced by today's Daily Podium challenges")
            except discord.NotFound:
                pass
            except discord.HTTPException:
                log.warning("Could not unpin prior prompt in server %s", guild_id)
                continue
            self.store.mark_prompt_flag(guild_id, date.fromisoformat(old["day"]), "pinned", False)

    async def publish_details_safely(self, cfg: ServerConfig, day: date, now: datetime):
        details = self.store.details(cfg.guild_id, day)
        if details is None or details["complete"]:
            return
        if details["retry_at"] and datetime.fromisoformat(details["retry_at"]) > now:
            return
        try:
            await self.publish_details_locked(cfg, day, now)
        except Exception:
            # Optional thread delivery must not prevent subsequent daily boards being posted.
            self.store.update_details(cfg.guild_id, day, retry_at=now + timedelta(minutes=15))
            log.exception(
                "Daily detail thread unavailable for server=%s day=%s; retry in 15m",
                cfg.guild_id,
                day,
            )

    async def publish_details_locked(self, cfg: ServerConfig, day: date, now: datetime):
        board = self.store.board(cfg.guild_id, day)
        details = self.store.details(cfg.guild_id, day)
        payload = json.loads(details["payload"])
        if not payload["embeds"]:
            self.store.update_details(cfg.guild_id, day, complete=True)
            return
        result_prompt = (
            self.store.prompt(cfg.guild_id, day)
            if self.store.mode_for_day(cfg.guild_id, day) == "thread"
            else None
        )
        use_results_thread = result_prompt is not None and result_prompt["thread_id"] is not None
        parent_id = (
            result_prompt["output_channel_id"] if use_results_thread else board["output_channel_id"]
        )
        channel = self.get_channel(parent_id)
        if not isinstance(channel, discord.TextChannel) or channel.guild.id != cfg.guild_id:
            raise ValueError("Daily board channel is unavailable.")
        permissions = channel.permissions_for(channel.guild.me)
        required = ["send_messages_in_threads", "read_message_history", "embed_links"]
        if not use_results_thread:
            required.append("create_public_threads")
        if any(not getattr(permissions, name) for name in required):
            raise ValueError(
                "Daily details need Create Public Threads, Send Messages in Threads, "
                "Read Message History, and Embed Links in the board channel."
            )
        # A message-started thread has the parent's message ID, even after an ambiguous timeout.
        thread_id = (
            result_prompt["thread_id"]
            if use_results_thread
            else details["thread_id"] or board["message_id"]
        )
        thread = self.get_channel(thread_id)
        if thread is None:
            try:
                thread = await self.fetch_channel(thread_id)
            except discord.NotFound:
                if use_results_thread:
                    raise ValueError("Daily results thread was deleted.") from None
                thread = await channel.create_thread(
                    name=phrase(
                        cfg.language,
                        f"Daily Podium · {day} · results & weekly stats",
                        f"Daily Podium · {day} · Ergebnisse & Wochenstats",
                    ),
                    message=discord.Object(id=board["message_id"]),
                    auto_archive_duration=1440,
                    reason="Daily standings details",
                )
        if (
            not isinstance(thread, discord.Thread)
            or thread.guild.id != cfg.guild_id
            or thread.parent_id != channel.id
        ):
            raise ValueError("Daily details thread does not match its parent channel.")
        if thread.locked:
            raise ValueError("Daily details thread is locked by a moderator.")
        if thread.archived:
            await thread.edit(archived=False)
        self.store.update_details(cfg.guild_id, day, thread_id=thread.id, attempted_at=now)
        found = set()
        if details["attempted_at"]:
            attempt = datetime.fromisoformat(details["attempted_at"])
            async for message in thread.history(
                limit=None, after=attempt - timedelta(seconds=5), oldest_first=True
            ):
                if message.author.id == self.user.id:
                    found.update(embed.footer.text for embed in message.embeds)
        for item in payload["embeds"]:
            embed = discord.Embed.from_dict(item)
            if embed.footer.text not in found:
                await thread.send(
                    embed=embed, allowed_mentions=discord.AllowedMentions.none(), silent=True
                )
        self.store.update_details(cfg.guild_id, day, complete=True)

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.CommandNotFound):
            return
        while isinstance(error, (commands.HybridCommandError, commands.CommandInvokeError)):
            error = error.original
        cfg = self.store.config(ctx.guild.id) if ctx.guild else None
        language = cfg.language if cfg else "en"
        if isinstance(
            error,
            (
                commands.UserInputError,
                commands.CheckFailure,
                commands.CommandOnCooldown,
                ValueError,
            ),
        ):
            await ctx.send(
                f"{command_error(language, str(error))}\n"
                + phrase(
                    language,
                    "Use `/help` or `!help` for command usage.",
                    "Mit `/help` oder `!help` findest du die Befehle.",
                ),
                ephemeral=True,
            )
        else:
            log.error("Command failed: %s", ctx.command, exc_info=error)
            await ctx.send(
                phrase(
                    language,
                    "The command failed. Check the bot logs and try again.",
                    "Der Befehl ist fehlgeschlagen. Prüfe die Bot-Logs und versuche es erneut.",
                ),
                ephemeral=True,
            )

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        cfg = self.store.config(interaction.guild_id) if interaction.guild_id else None
        language = cfg.language if cfg else "en"
        message = phrase(
            language,
            "You cannot use that command here, or an argument was invalid.",
            "Du kannst diesen Befehl hier nicht verwenden oder ein Argument ist ungültig.",
        )
        if not isinstance(error, app_commands.CheckFailure):
            log.error("Slash command failed", exc_info=error)
            message = phrase(
                language,
                "The command failed. Check the bot logs and try again.",
                "Der Befehl ist fehlgeschlagen. Prüfe die Bot-Logs und versuche es erneut.",
            )
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
