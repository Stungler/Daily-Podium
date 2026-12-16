from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from daily_games.bot import CompetitionCommands, DailyGamesBot
from daily_games.calendar import active_day
from daily_games.discord_views import DailyPanel
from daily_games.models import Game, Submission
from daily_games.presentation import make_snapshot


async def test_myday_is_private_and_reports_accepted_missing_and_streaks(store, config):
    now = datetime.now(UTC)
    today = active_day(now, config)
    last_week = today - timedelta(weeks=1)
    for message_id, day, game, score, solved in [
        (1, last_week, Game.TIMEGUESSR, 100, True),
        (2, today, Game.TIMEGUESSR, 200, True),
        (3, today, Game.METAZOOA, None, False),
    ]:
        assert store.insert(
            Submission(
                config.guild_id,
                7,
                "Player",
                game,
                day.isoformat(),
                day,
                score,
                solved,
                message_id,
                config.input_channel_id,
                now,
            )
        )
    bot = DailyGamesBot(store)
    cog = CompetitionCommands(bot)
    interaction = SimpleNamespace(
        created_at=now,
        guild_id=config.guild_id,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    try:
        await cog.myday.callback(cog, interaction)
        kwargs = interaction.response.send_message.await_args.kwargs
        assert kwargs["ephemeral"] is True
        embed = kwargs["embed"]
        assert "2/3 accepted" in embed.description
        assert embed.description.startswith(
            "**Your streak** 🔥 **2 weeks** *(This week: ✅ Active)*\n"
            "**This week** **1 pts** *(Rank #1)*"
        )
        assert "Recorded" in embed.fields[0].value
        assert "Current: 2 · Best: 2" in embed.fields[0].value
        assert "Missing" in embed.fields[1].value
        assert "Failed (+0)" in embed.fields[2].value
        assert "Current: 1 · Best: 1" in embed.fields[2].value
        interaction.response.send_message.reset_mock()
        await DailyPanel(bot).my_dashboard.callback(interaction)
        dashboard = interaction.response.send_message.await_args.kwargs
        assert dashboard["ephemeral"] is True
        assert dashboard["embed"].to_dict() == embed.to_dict()
    finally:
        await bot.close()


async def test_myday_unconfigured_server_is_private(store):
    bot = DailyGamesBot(store)
    cog = CompetitionCommands(bot)
    interaction = SimpleNamespace(
        guild_id=999,
        response=SimpleNamespace(send_message=AsyncMock()),
    )
    try:
        await cog.myday.callback(cog, interaction)
        assert interaction.response.send_message.await_args.kwargs["ephemeral"] is True
        assert "setup" in interaction.response.send_message.await_args.args[0]
    finally:
        await bot.close()


async def test_berlin_week_rollover_and_live_points(store, config):
    store.set_presentation(config.guild_id, actor_id=1, language="de")
    cfg = store.config(config.guild_id)
    bot = DailyGamesBot(store, lpwg_guild_id=cfg.guild_id)
    monday = datetime(2026, 11, 15, 23, tzinfo=UTC)
    interaction = SimpleNamespace(
        created_at=monday,
        guild_id=cfg.guild_id,
        user=SimpleNamespace(id=7),
        response=SimpleNamespace(send_message=AsyncMock()),
    )

    def play(when, game, message_id):
        day = active_day(when, cfg)
        assert store.insert(
            Submission(
                cfg.guild_id,
                7,
                "Player",
                game,
                day.isoformat(),
                day,
                100,
                True,
                message_id,
                cfg.input_channel_id,
                when,
            )
        )

    async def summary(when):
        interaction.created_at = when
        await DailyPanel(bot).my_dashboard.callback(interaction)
        response = interaction.response.send_message.await_args.kwargs
        assert response["ephemeral"]
        return response["embed"].description.splitlines()[:2]

    try:
        play(monday - timedelta(seconds=1), Game.TIMEGUESSR, 1)
        assert await summary(monday) == [
            "`Deine Serie ` 🔥 **1 Woche** *(Status diese Woche: ⏳ Noch offen)*",
            "`Diese Woche ` **0 Pkt.** *(Platz —)*",
        ]
        play(monday, Game.TIMEGUESSR, 2)
        play(monday, Game.SIZE_IT_UP, 3)
        tuesday = monday + timedelta(days=1)
        play(tuesday, Game.TIMEGUESSR, 4)
        expected = [
            "`Deine Serie ` 🔥 **2 Wochen** *(Status diese Woche: ✅ Aktiv)*",
            "`Diese Woche ` **3 Pkt.** *(Platz #1)*",
        ]
        assert await summary(tuesday) == expected
        day = active_day(monday, cfg)
        snapshot = make_snapshot(store.results(cfg.guild_id, day), day, cfg)
        store.freeze(cfg.guild_id, day, cfg.output_channel_id, snapshot)
        assert await summary(tuesday) == expected
    finally:
        await bot.close()
