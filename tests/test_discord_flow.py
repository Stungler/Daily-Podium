import errno
import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from daily_games.bot import (
    CommandSyncError,
    CompetitionCommands,
    DailyGamesBot,
)
from daily_games.discord_views import DailyPanel
from daily_games.embeds import board_embeds, status_embed
from daily_games.models import Game, ParsedResult
from daily_games.presentation import make_snapshot
from daily_games.service import accept_result

from .conftest import SIZEITUP, SIZEITUP_NUMBERED, TIMEGUESSR


async def messages(items):
    for item in items:
        yield item


def channel_mock(guild_id, history=()):
    channel = MagicMock(spec=discord.TextChannel)
    channel.guild = SimpleNamespace(id=guild_id)
    channel.history.side_effect = lambda **kwargs: messages(history)
    channel.send = AsyncMock(return_value=SimpleNamespace(id=9999))
    return channel


def incoming(config, message_time, content=TIMEGUESSR, message_id=777):
    guild = SimpleNamespace(id=config.guild_id, me=SimpleNamespace(id=123))
    channel = SimpleNamespace(
        id=config.input_channel_id,
        guild=guild,
        permissions_for=MagicMock(return_value=SimpleNamespace(manage_messages=True)),
    )
    return SimpleNamespace(
        content=content,
        author=SimpleNamespace(id=7, display_name="Player", bot=False),
        webhook_id=None,
        id=message_id,
        channel=channel,
        guild=guild,
        created_at=message_time,
        edited_at=None,
        flags=SimpleNamespace(suppress_embeds=False),
        add_reaction=AsyncMock(),
        edit=AsyncMock(),
        reply=AsyncMock(),
    )


@pytest.fixture
async def bot(store):
    instance = DailyGamesBot(store)
    yield instance
    await instance.close()


async def test_hybrid_commands_register_without_discord_connection(bot):
    await bot.add_cog(CompetitionCommands(bot))
    assert bot.get_command("lb") is bot.get_command("leaderboard")
    names = {command.name for command in bot.tree.get_commands()}
    assert {
        "leaderboard",
        "stats",
        "myday",
        "setup",
        "result_mode",
        "status",
        "puzzle_date",
        "void_result",
    } <= names
    # Serializing slash payloads catches unsupported parameter annotations/options.
    for command in bot.tree.get_commands():
        payload = command.to_dict(bot.tree)
        assert payload["name"] == command.name


@pytest.mark.parametrize("guild_id", [None, 100])
async def test_startup_syncs_only_the_configured_scope(bot, monkeypatch, guild_id):
    bot.dev_guild_id = guild_id
    sync = AsyncMock()
    start = MagicMock()
    monkeypatch.setattr(bot.tree, "sync", sync)
    monkeypatch.setattr(bot.daily_tick, "start", start)
    await bot.setup_hook()
    if guild_id:
        assert sync.await_args.kwargs["guild"].id == guild_id
        assert bot.tree.get_commands(guild=discord.Object(id=guild_id))
    else:
        sync.assert_awaited_once_with()
    assert sync.await_count == 1
    start.assert_called_once_with()
    assert {item.custom_id for item in bot.persistent_views[0].children} == {
        "daily-podium:submit-result",
        "daily-podium:my-dashboard",
    }


@pytest.mark.parametrize(
    "guild_id,code,expected",
    [
        (100, 50001, "Copy Server ID"),
        (100, 50013, "Guild Install"),
        (None, 50001, "installation settings"),
    ],
)
async def test_startup_explains_denied_sync_without_starting_scheduler(
    bot, monkeypatch, guild_id, code, expected
):
    bot.dev_guild_id = guild_id
    error = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),
        {"code": code, "message": "Missing Access"},
    )
    sync = AsyncMock(side_effect=error)
    start = MagicMock()
    monkeypatch.setattr(bot.tree, "sync", sync)
    monkeypatch.setattr(bot.daily_tick, "start", start)
    with pytest.raises(CommandSyncError, match=expected) as caught:
        await bot.setup_hook()
    assert str(code) in str(caught.value)
    assert "applications.commands" in str(caught.value)
    assert sync.await_count == 1
    start.assert_not_called()


async def test_ingestion_records_before_reacting(bot, store, config, message_time):
    message = incoming(config, message_time)
    await bot.ingest(message, config, feedback=True)
    assert store.results(config.guild_id, date(2026, 11, 13))[0].score == 18419
    assert [call.args[0] for call in message.add_reaction.await_args_list] == ["✅", "🔥", "1️⃣"]
    message.edit.assert_awaited_once_with(suppress=True)
    message.reply.assert_not_awaited()


@pytest.mark.parametrize("repost", [False, True], ids=["new-result", "duplicate-result"])
async def test_discord_connection_failure_does_not_report_save_error(
    bot, store, config, message_time, repost
):
    original = incoming(config, message_time)
    bot.process_commands = AsyncMock()
    message = original
    if repost:
        await bot.on_message(original)
        message = incoming(config, message_time, message_id=778)
    message.add_reaction.side_effect = aiohttp.ClientConnectorError(
        SimpleNamespace(host="discord.com", port=443, ssl=True),
        OSError(errno.EHOSTUNREACH, "No route to host"),
    )

    await bot.on_message(message)

    assert [row.message_id for row in store.results(config.guild_id, date(2026, 11, 13))] == [
        original.id
    ]
    assert store.cursor(config.guild_id) == message.id
    assert config.guild_id not in bot.needs_recovery
    if repost:
        assert "already submitted" in message.reply.await_args.args[0]
    else:
        message.reply.assert_not_awaited()


async def test_panel_form_validates_and_records_results_privately(
    bot, store, config, message_time, monkeypatch
):
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = message_time
    monkeypatch.setattr("daily_games.bot.datetime", clock)
    bot.publish_panel_locked = AsyncMock()
    bot.lpwg_guild_id = config.guild_id
    day = date(2026, 11, 13)
    panel_id = 777
    store.set_result_mode(config.guild_id, day, "panel", actor_id=1)
    store.plan_prompt(config.guild_id, day, config.input_channel_id)
    store.mark_prompt_posted(config.guild_id, day, panel_id)
    bot.get_channel = MagicMock(return_value=channel_mock(config.guild_id))
    button = SimpleNamespace(
        guild_id=config.guild_id,
        channel_id=config.input_channel_id,
        message=SimpleNamespace(id=panel_id),
        created_at=message_time,
        response=SimpleNamespace(send_modal=AsyncMock(), send_message=AsyncMock()),
    )
    await DailyPanel(bot).submit_result.callback(button)
    form = button.response.send_modal.await_args.args[0]
    assert form.to_dict()["components"][0]["label"] == "Share text"

    def submission(interaction_id, when=message_time):
        return SimpleNamespace(
            id=interaction_id,
            user=SimpleNamespace(id=7, display_name="Player"),
            guild_id=config.guild_id,
            channel_id=config.input_channel_id,
            created_at=when,
            response=SimpleNamespace(defer=AsyncMock()),
            edit_original_response=AsyncMock(),
        )

    store.set_presentation(config.guild_id, actor_id=1, language="de")
    first = submission(801)
    form.share._value = TIMEGUESSR
    await form.on_submit(first)
    first.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert first.edit_original_response.await_args.kwargs["content"].startswith(
        "`Deine Serie ` 🔥 **1 Woche** *(Status diese Woche: ✅ Aktiv)*\n"
        "`Diese Woche ` **1 Pkt.** *(Platz #1)*\n\n✅ TimeGuessr"
    )
    bot.publish_panel_locked.assert_awaited_once_with(
        store.config(config.guild_id), day, message_time
    )
    store.set_presentation(config.guild_id, actor_id=1, language="en")
    assert store.cursor(config.guild_id) is None

    duplicate = submission(802)
    await form.on_submit(duplicate)
    assert "already submitted" in duplicate.edit_original_response.await_args.kwargs["content"]

    late = submission(803, message_time + timedelta(days=1))
    form.share._value = TIMEGUESSR.replace("#1262", "#1263")
    await form.on_submit(late)
    assert "closed" in late.edit_original_response.await_args.kwargs["content"]
    assert [row.message_id for row in store.results(config.guild_id, day)] == [801]
    assert store.results(config.guild_id, day + timedelta(days=1)) == []


async def test_german_server_translates_invalid_share_feedback(bot, config, message_time):
    german = replace(config, language="de")
    message = incoming(german, message_time, TIMEGUESSR.replace("18,419", "50,001"))
    await bot.ingest(message, german, feedback=True)
    message.add_reaction.assert_awaited_with("⚠️")
    assert "außerhalb des gültigen Bereichs" in message.reply.await_args.args[0]


async def test_numbered_sizeitup_share_is_acknowledged_and_recorded(bot, store, config):
    when = datetime(2026, 11, 15, 18, tzinfo=UTC)
    message = incoming(config, when, SIZEITUP_NUMBERED)
    await bot.ingest(message, config, feedback=True)
    recorded = store.results(config.guild_id, date(2026, 11, 15))
    assert [(row.game, row.puzzle, row.score) for row in recorded] == [(Game.SIZE_IT_UP, "98", 108)]
    assert message.add_reaction.await_args_list[0].args == ("✅",)
    message.reply.assert_not_awaited()


def test_status_shows_expected_sizeitup_number_and_date(store, config):
    embed = status_embed(store, config, date(2026, 11, 15), None)
    assert "Size It Up: expected `#98 (2026-11-15)`" in embed.description


async def test_result_preview_suppression_is_optional(bot, store, config, message_time):
    message = incoming(config, message_time)
    message.channel.permissions_for.return_value.manage_messages = False
    await bot.ingest(message, config, feedback=True)
    assert store.results(config.guild_id, date(2026, 11, 13))
    message.add_reaction.assert_awaited()
    message.edit.assert_not_awaited()


async def test_preview_suppression_failure_does_not_lose_result(bot, store, config, message_time):
    message = incoming(config, message_time)
    message.edit.side_effect = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),
        {"code": 50013, "message": "Missing Permissions"},
    )
    await bot.ingest(message, config, feedback=True)
    assert store.results(config.guild_id, date(2026, 11, 13))
    message.add_reaction.assert_awaited()


async def test_ordinary_link_is_not_suppressed(bot, config, message_time):
    message = incoming(config, message_time, "See https://example.org/ for details")
    await bot.ingest(message, config, feedback=True)
    message.add_reaction.assert_not_awaited()
    message.edit.assert_not_awaited()


async def test_duplicate_warns_without_replacing(bot, store, config, message_time):
    original = incoming(config, message_time)
    repost = incoming(config, message_time, TIMEGUESSR.replace("18,419", "50,000"), 778)
    await bot.ingest(original, config, feedback=True)
    await bot.ingest(repost, config, feedback=True)
    repost.add_reaction.assert_awaited_once_with("⚠️")
    assert "already submitted" in repost.reply.call_args.args[0]
    assert store.results(config.guild_id, date(2026, 11, 13))[0].score == 18419


async def test_reactions_advance_only_when_playing_in_a_new_week(bot, config, message_time):
    first = incoming(config, message_time)
    second = incoming(
        config,
        message_time + timedelta(days=1),
        TIMEGUESSR.replace("#1262", "#1263"),
        778,
    )
    monday = incoming(
        config,
        message_time + timedelta(days=3),
        TIMEGUESSR.replace("#1262", "#1265"),
        779,
    )
    await bot.ingest(first, config, feedback=True)
    await bot.ingest(second, config, feedback=True)
    await bot.ingest(monday, config, feedback=True)
    assert [call.args[0] for call in second.add_reaction.await_args_list] == ["✅", "🔥", "1️⃣"]
    assert [call.args[0] for call in monday.add_reaction.await_args_list] == ["✅", "🔥", "2️⃣"]
    second.reply.assert_not_awaited()


async def test_failed_streak_reaction_keeps_rejection_feedback(bot, store, config, message_time):
    await bot.ingest(incoming(config, message_time), config, feedback=True)
    message = incoming(config, message_time, TIMEGUESSR + "\n" + SIZEITUP, 778)
    forbidden = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),
        {"code": 50013, "message": "Missing Permissions"},
    )
    message.add_reaction.side_effect = [None, forbidden]
    await bot.ingest(message, config, feedback=True)
    assert len(store.results(config.guild_id, date(2026, 11, 13))) == 2
    assert "already submitted" in message.reply.await_args.args[0]


async def test_restart_recovers_using_original_message_time(bot, store, config, message_time):
    history = [incoming(config, message_time), incoming(config, message_time, message_id=778)]
    channel = channel_mock(config.guild_id, history)
    bot.get_channel = MagicMock(return_value=channel)
    await bot.recover_locked(config)
    assert len(store.results(config.guild_id, date(2026, 11, 13))) == 1
    assert store.cursor(config.guild_id) == 778
    for message in history:
        message.add_reaction.assert_not_awaited()
        message.reply.assert_not_awaited()


async def test_webhook_and_bot_results_are_ignored(bot, store, config, message_time):
    message = incoming(config, message_time)
    message.webhook_id = 123
    await bot.ingest(message, config, feedback=True)
    assert store.results(config.guild_id, date(2026, 11, 13)) == []


async def test_edited_history_cannot_supply_a_retroactive_score(bot, store, config, message_time):
    message = incoming(config, message_time)
    message.edited_at = message_time + timedelta(hours=12)
    await bot.ingest(message, config, feedback=False)
    assert store.results(config.guild_id, date(2026, 11, 13)) == []


async def test_admin_setup_rejects_a_regular_member(bot):
    from discord.ext import commands

    await bot.add_cog(CompetitionCommands(bot))
    ctx = SimpleNamespace(
        guild=SimpleNamespace(id=100),
        author=SimpleNamespace(guild_permissions=discord.Permissions.none()),
        command=None,
        bot=bot,
        interaction=None,
    )
    with pytest.raises(commands.MissingPermissions):
        await bot.get_command("setup").can_run(ctx)


async def test_scheduled_post_reconciles_accepted_send_after_crash(
    bot, store, config, message_time
):
    day = date(2026, 11, 13)
    accept_result(
        store,
        config,
        ParsedResult(Game.TIMEGUESSR, "1262", 18419),
        user_id=7,
        display_name="Player",
        message_id=777,
        channel_id=config.input_channel_id,
        submitted_at=message_time,
    )
    snapshot = make_snapshot(store.results(config.guild_id, day), day, config)
    store.freeze(config.guild_id, day, config.output_channel_id, snapshot)
    now = datetime(2026, 11, 14, 0, 5, tzinfo=UTC)
    store.mark_attempt(config.guild_id, day, now)
    embed = board_embeds(snapshot, config.guild_id, final=True, scheduled=True)[0]
    sent = SimpleNamespace(id=8888, author=SimpleNamespace(id=123), embeds=[embed])
    channel = channel_mock(config.guild_id, [sent])
    bot.get_channel = MagicMock(return_value=channel)
    bot._connection.user = SimpleNamespace(id=123)
    await bot.publish_locked(config, day, now + timedelta(minutes=1))
    channel.send.assert_not_awaited()
    assert store.board(config.guild_id, day)["message_id"] == 8888


async def test_scheduled_post_once_after_success(bot, store, config):
    day = date(2026, 11, 13)
    snapshot = make_snapshot([], day, config)
    store.freeze(config.guild_id, day, config.output_channel_id, snapshot)
    channel = channel_mock(config.guild_id)
    bot.get_channel = MagicMock(return_value=channel)
    await bot.publish_locked(config, day, datetime(2026, 11, 14, 0, 5, tzinfo=UTC))
    await bot.publish_locked(config, day, datetime(2026, 11, 14, 0, 6, tzinfo=UTC))
    channel.send.assert_awaited_once()
    assert store.board(config.guild_id, day)["message_id"] == 9999


async def test_send_failure_keeps_frozen_board_pending_for_retry(bot, store, config):
    day = date(2026, 11, 13)
    store.freeze(config.guild_id, day, config.output_channel_id, make_snapshot([], day, config))
    channel = channel_mock(config.guild_id)
    channel.send.side_effect = TimeoutError("Simulated ambiguous network send")
    bot.get_channel = MagicMock(return_value=channel)
    with pytest.raises(TimeoutError):
        await bot.publish_locked(config, day, datetime(2026, 11, 14, 0, 5, tzinfo=UTC))
    board = store.board(config.guild_id, day)
    assert board["message_id"] is None
    assert board["attempted_at"] is not None
    assert json.loads(board["snapshot"])["rows"] == []


async def test_manually_pulled_final_view_does_not_replace_scheduled_post(bot, store, config):
    day = date(2026, 11, 13)
    snapshot = make_snapshot([], day, config)
    store.freeze(config.guild_id, day, config.output_channel_id, snapshot)
    now = datetime(2026, 11, 14, 0, 5, tzinfo=UTC)
    store.mark_attempt(config.guild_id, day, now)
    manual_view = board_embeds(snapshot, config.guild_id, final=True)[0]
    manual_message = SimpleNamespace(id=8888, author=SimpleNamespace(id=123), embeds=[manual_view])
    channel = channel_mock(config.guild_id, [manual_message])
    bot.get_channel = MagicMock(return_value=channel)
    bot._connection.user = SimpleNamespace(id=123)
    await bot.publish_locked(config, day, now + timedelta(minutes=1))
    channel.send.assert_awaited_once()
    assert store.board(config.guild_id, day)["message_id"] == 9999


def test_large_board_pages_and_neutralizes_mentions(config):
    snapshot = make_snapshot([], date(2026, 11, 13), config)
    snapshot["rows"] = [
        {
            "rank": index,
            "user_id": index,
            "name": "@everyone **a very long player name**" * 3,
            "total": 3,
            "games": {},
        }
        for index in range(1, 101)
    ]
    pages = board_embeds(snapshot, config.guild_id, final=True)
    assert len(pages) > 1
    assert all(len(embed) <= 6000 and len(embed.description) <= 4096 for embed in pages)
    assert all("@everyone" not in embed.description for embed in pages)
    assert sum(embed.description.count("pts**") for embed in pages) == 100


async def test_scheduler_waits_until_post_time_then_finalizes_once(bot, store, config, monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 11, 13, 23, 4, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr("daily_games.bot.datetime", Clock)
    monkeypatch.setattr("daily_games.bot.next_reset", AsyncMock(return_value=None))
    monkeypatch.setattr("daily_games.bot.current_daily_puzzle", AsyncMock(return_value=1263))
    bot.get_guild = MagicMock(return_value=SimpleNamespace(id=config.guild_id))
    input_channel = channel_mock(config.guild_id)
    output_channel = channel_mock(config.guild_id)
    output_channel.send.side_effect = [SimpleNamespace(id=9999), SimpleNamespace(id=10000)]
    bot.get_channel = MagicMock(
        side_effect=lambda channel_id: (
            input_channel if channel_id == config.input_channel_id else output_channel
        )
    )
    await bot.daily_tick.coro(bot)
    assert store.board(config.guild_id, date(2026, 11, 13)) is None
    Clock.current = datetime(2026, 11, 13, 23, 5, tzinfo=UTC)
    await bot.daily_tick.coro(bot)
    await bot.daily_tick.coro(bot)
    assert store.board(config.guild_id, date(2026, 11, 13))["message_id"] == 9999
    assert store.prompt(config.guild_id, date(2026, 11, 14)) is None
    assert output_channel.send.await_count == 1
    Clock.current = datetime(2026, 11, 14, 7, 6, tzinfo=UTC)
    await bot.daily_tick.coro(bot)
    await bot.daily_tick.coro(bot)
    assert store.prompt(config.guild_id, date(2026, 11, 14))["message_id"] == 10000
    assert output_channel.send.await_count == 2
    assert "Final" in output_channel.send.await_args_list[0].kwargs["embed"].title
    assert "Play today" in output_channel.send.await_args_list[1].kwargs["embed"].title


async def test_daily_links_reconcile_accepted_send_after_crash(bot, store, config):
    yesterday = date(2026, 11, 13)
    today = yesterday + timedelta(days=1)
    now = datetime(2026, 11, 14, 7, 5, tzinfo=UTC)
    store.freeze(
        config.guild_id, yesterday, config.output_channel_id, make_snapshot([], yesterday, config)
    )
    store.mark_posted(config.guild_id, yesterday, 8000)
    store.plan_prompt(config.guild_id, today, config.output_channel_id)
    store.mark_prompt_attempt(config.guild_id, today, now)
    embed = status_embed(store, config, today, None, scheduled=True)
    sent = SimpleNamespace(id=8889, author=SimpleNamespace(id=123), embeds=[embed])
    channel = channel_mock(config.guild_id, [sent])
    bot.get_channel = MagicMock(return_value=channel)
    bot._connection.user = SimpleNamespace(id=123)

    await bot.publish_prompt_locked(config, today, now + timedelta(minutes=1))

    channel.send.assert_not_awaited()
    assert store.prompt(config.guild_id, today)["message_id"] == 8889


async def test_daily_links_wait_for_timeguessr_puzzle(bot, store, config, monkeypatch):
    yesterday = date(2026, 11, 13)
    today = yesterday + timedelta(days=1)
    now = datetime(2026, 11, 14, 7, 5, tzinfo=UTC)
    store.freeze(
        config.guild_id, yesterday, config.output_channel_id, make_snapshot([], yesterday, config)
    )
    store.mark_posted(config.guild_id, yesterday, 8000)
    channel = channel_mock(config.guild_id)
    bot.get_channel = MagicMock(return_value=channel)
    puzzle = AsyncMock(side_effect=[1262, 1263])
    monkeypatch.setattr("daily_games.bot.current_daily_puzzle", puzzle)
    monkeypatch.setattr("daily_games.bot.next_reset", AsyncMock(return_value=None))

    await bot.publish_prompt_locked(config, today, now)
    channel.send.assert_not_awaited()
    assert store.prompt(config.guild_id, today)["retry_at"] is not None
    await bot.publish_prompt_locked(config, today, now + timedelta(minutes=3))
    assert puzzle.await_count == 1
    await bot.publish_prompt_locked(config, today, now + timedelta(minutes=6))
    channel.send.assert_awaited_once()
    assert store.prompt(config.guild_id, today)["message_id"] == 9999


async def test_daily_links_do_not_backfill_old_days(bot, store, config):
    yesterday = date(2026, 11, 13)
    store.freeze(
        config.guild_id, yesterday, config.output_channel_id, make_snapshot([], yesterday, config)
    )
    store.mark_posted(config.guild_id, yesterday, 8000)

    await bot.publish_prompt_locked(
        config, yesterday + timedelta(days=1), datetime(2026, 11, 20, 12, tzinfo=UTC)
    )

    assert store.prompt(config.guild_id, yesterday + timedelta(days=1)) is None


async def test_scheduler_does_not_freeze_when_history_recovery_fails(
    bot, store, config, monkeypatch
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 14, 8, tzinfo=UTC)

    monkeypatch.setattr("daily_games.bot.datetime", Clock)
    bot.get_guild = MagicMock(return_value=SimpleNamespace(id=config.guild_id))
    bot.recover_locked = AsyncMock(side_effect=RuntimeError("Missing history permission"))
    await bot.daily_tick.coro(bot)
    assert store.board(config.guild_id, date(2026, 11, 13)) is None


async def test_recovery_includes_pre_cutoff_message_before_scheduler_freezes(
    bot, store, config, message_time, monkeypatch
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 14, 8, tzinfo=UTC)

    monkeypatch.setattr("daily_games.bot.datetime", Clock)
    monkeypatch.setattr("daily_games.bot.next_reset", AsyncMock(return_value=None))
    monkeypatch.setattr("daily_games.bot.current_daily_puzzle", AsyncMock(return_value=1263))
    bot.get_guild = MagicMock(return_value=SimpleNamespace(id=config.guild_id))
    input_channel = channel_mock(config.guild_id, [incoming(config, message_time)])
    output_channel = channel_mock(config.guild_id)
    bot.get_channel = MagicMock(
        side_effect=lambda channel_id: (
            input_channel if channel_id == config.input_channel_id else output_channel
        )
    )
    await bot.daily_tick.coro(bot)
    snapshot = json.loads(store.board(config.guild_id, date(2026, 11, 13))["snapshot"])
    assert snapshot["rows"][0]["games"]["timeguessr"]["score"] == 18419
    assert snapshot["rows"][0]["total"] == 1
