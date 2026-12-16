# Daily Podium

Daily Podium runs daily three-game competitions on Discord. Players paste their
games’ **Share** text, and the bot tracks scores and posts final standings.
Each server has its own lineup, deadline, and leaderboard.

## Play

Open a game from the daily panel, copy your **Share** result, then paste it
into **Submit result**. You’ll get a private confirmation. If your server uses
a results channel or daily thread, paste the text there and look for ✅.

- Use `/status` to check the deadline, expected puzzles, and where to submit.
  Games reset at different times. Wait for the listed puzzle before sharing.
- Your first accepted result per game counts. Edits, deletions, and reposts
  won’t replace it. Submit separately in each server where you compete.
- **My dashboard** or `/myday` privately shows your missing games, provisional
  rank, points, and weekly streak progress.

| Command | Prefix example | Purpose |
| --- | --- | --- |
| `/help`, `/dailyhelp` | `!dailyhelp` | Commands and submission instructions |
| `/games [day]` | `!games` | Game links |
| `/leaderboard [day] [game]` | `!lb yesterday sizeitup` | Daily standings |
| `/weekly [day] [game]` | `!weekly metazooa` | Points since Monday |
| `/monthly [day] [game]` | `!monthly 2026-11-13` | Points since the first of the month |
| `/stats [member]` | `!stats @friend` | Server history, personal bests, and streaks |

Omit the day for today or the game for combined standings. Weekly and monthly
boards and stats use finalized days only. One accepted result, including a
failure, counts toward that week’s participation streak.

## Scoring

- **Players beaten** (default) awards one point per successful result plus
  one for each player strictly beaten in that game. A solve beats a failure.
- **Placement** gives each game’s winner one point per distinct player across
  all games that day. Each lower rank earns one point less.
- Failures and missing results earn zero. Daily totals combine all three
  games. Ties share rank and skip the next place (1, 2, 2, 4).

## Run the bot

### Discord application setup

In the [Discord Developer Portal](https://discord.com/developers/applications),
select your application and enable **Message Content Intent** under **Bot**.
Leave **Interactions Endpoint URL** empty.

Choose **Guild Install** with the `bot` and `applications.commands` scopes.
Use the install link for each server and check channel permissions.

- Grant **View Channels**, **Send Messages**, **Read Message History**, and **Embed Links**.
- Grant **Add Reactions** for confirmations and **Manage Messages** to hide link previews.
- For thread mode, grant **Pin Messages**, **Create Public Threads**,
  and **Send Messages in Threads**.

### Local setup

From the repository root on macOS, Linux, or WSL2, use Python 3.12 or newer.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install -e . --no-deps
cp -n .env.example .env
```

Set `DISCORD_BOT_TOKEN` in `.env` using the token from **Bot → Reset Token**.
Keep it secret and out of Git. Optionally set `DEV_GUILD_ID` to register slash
commands in one test server. Leave it empty for global registration.
Prefix commands work in every installed server.

Set `LPWG_GUILD_ID` in the bot's local `.env` to the Discord server ID that
should use the gold, compact LpWG panel. Restart the bot after changing it.
Leave it empty for the standard mauve design everywhere. Language, game
rotation and thread announcement style remain independent. Both designs show
live weekly standings, personal streaks and a footer-free daily panel.

```sh
python -m daily_games
```

Keep one process running per token. If command sync fails with **403 / 50001
Missing Access**, check the server ID, Guild Install, and scopes, then restart.

### Configure each server

With **Manage Server**, run `/ping`, then `/setup` and select a results channel.
Boards go there too unless you choose a separate channel. Check `/status`.

```text
!setup #results [#boards] [timezone] [cutoff] [scoring] [mode]
```

Defaults are `Europe/Berlin`, midnight, `players_beaten`, and `panel`.
**Timezone, cutoff, and scoring lock after the first result or final board.**
Use `/setup` to select individual options. Prefix arguments are positional.

## Game rotation

Each day uses three games. The first three below are the default lineup.

| Game | Command name | Best result |
| --- | --- | --- |
| TimeGuessr | `timeguessr` | Highest score |
| Magnitudle Size It Up (standard) | `sizeitup` | Highest score |
| Metazooa | `metazooa` | Fewest guesses |
| [The Wiki Game Daily](https://www.thewikigamedaily.com/) | `wikigame` | Fewest steps, then fastest time |
| [Krillion](https://krillion.io/) | `krillion` | Highest score |

Use `!rotation` to see the current lineup and scheduled changes. Server admins
can change the next competition day’s lineup with
`!rotation set timeguessr sizeitup wikigame` or restore the global lineup with
`!rotation inherit`.

The bot owner can use `!rotation_global set timeguessr sizeitup krillion`.
Changes start on the next date that hasn’t opened on any configured server.
Past scores stand. The [global board](PUBLIC_DASHBOARD.md) uses each player’s
earliest accepted result across servers per game in that day’s global lineup.

## Server administration

With **Manage Server**, use `!result_mode panel`, `!result_mode channel`, or
`!result_mode thread` to switch modes at the next cutoff.

- **Panel** (default) posts one unpinned form per day with game links, yesterday's
  podium once scoring finishes, and today's live top five. Players can also paste
  results in the channel. When the board and results channels are the same,
  the bot replaces the closed form with final standings in place. A deleted
  form or a separate board channel gets a separate standings post.
- **Channel** accepts Share messages directly. Game links appear at or after
  08:05 local time, with a possible delay if TimeGuessr hasn’t reset.

### Daily results thread mode

**Thread** opens a public results thread at cutoff and pins the parent post
and game guide. Players submit in the thread. Use `/status` to find it.

In `!announcement_style standard`, final boards go to the board channel.
With `!announcement_style compact`, final standings go in the previous day’s
thread and the bot updates the pinned parent at 08:05. Style changes apply
to new thread posts.

### Language and corrections

| Command | Effect |
| --- | --- |
| `!language de` or `!language en` | Switch server messages to German or English (default) |
| `!void_result @player metazooa` | Void today’s entry so the player can submit a new result |
| `!puzzle_date timeguessr 1262 2026-11-13` | Correct one puzzle date before results are recorded |
| `!wiki_route YYYY-MM-DD "Start article" "Target article"` | Register the published route if lookup fails (bot owner only) |

## Operations and development

Submissions close at cutoff. Final boards post five minutes later. After
downtime, the bot recovers unedited messages using their original timestamps
before freezing standings. Finalized boards never change.

Keep `data/` on persistent storage. Back up SQLite with its backup API or
stop the bot first. See [systemd and backups](SYSTEMD.md), the
[private dashboard](DASHBOARD.md), and [public leaderboards](PUBLIC_DASHBOARD.md).

Run checks in the activated virtual environment. Discord tests use mocks.
Verify a live installation with a real submission and `/leaderboard`.

```sh
python -m pytest -q
ruff check src tests
ruff format --check src tests
```

[Architecture](ARCHITECTURE.md) · [Roadmap](ROADMAP.md) ·
[Original plan](PLAN.md) · [Dashboard plan](DASHBOARD_PLAN.md) ·
[Architecture inspiration](https://github.com/floatyboat/daily-game-scorekeeper)
