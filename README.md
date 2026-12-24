# Robinhood Agent

A value-investing agent that runs once a day after the US close and manages a Robinhood
account. **It places real orders** when run with `--execute --yes-live`; without those flags
every run is a dry run.

It was built on and runs on [Omarchy](https://omarchy.org) (Arch Linux). Nothing in it is
Omarchy-specific, so it should run on any Linux distro with systemd.

## How it works

**Strategy.** Each day it screens the Finviz universe and ranks the top 100 by the Magic
Formula (return on capital and earnings yield).

- **Fair value:** the lower of trailing and forward EPS × 12.5. It buys only 25% or more
  below that.
- **Exits:** a sell order at fair value. It is raised at once when fair value rises, and
  lowered only after fair value has stayed 3%+ lower for 3 snapshots.
- **Sizing:** equal weight across 25 slots, at most 4 per sector and 1 per industry, with
  limits on emerging markets.
- **Holds and exits:** it holds off buying a name that just reported until Finviz posts
  the report, and flags a 10%+ cut to forward estimates or a broken quality gate. A cash
  deal in `deals.json` triggers an exit.

**The daily run** (`agent_daily.py`) is a chain. Each step must succeed before the next
one runs:

| Step | File | What it does |
|---|---|---|
| capture | `agent_capture.py` | Saves today's Finviz screen to `~/stock_agent_snapshots` |
| fetch | `agent_fetch.py` | Reads positions, orders and quotes from Robinhood (read-only tools) |
| decide | `agent_value.py` | Builds the plan offline from those files: buys, exits, cancels |
| execute | `agent_execute.py` | Checks the plan and places its orders |
| reconcile | `portfolio_reconcile.py` | Refetches and updates `state_value.json` (cost basis, exits) |
| news, filings, insider | `agent_news.py`, `agent_filings.py`, `agent_insider.py` | Report-only flags; they never block a trade |
| options | `agent_options.py` | Report-only: for each new buy, the cash-secured put about 35 days out at or below the buy price (bid, open interest, premium, collateral in slots), plus a paper ledger of put credit spreads (`~/stock_agent_runs/paper_spreads.json`) opened on usable lines and closed by fixed rules. Read-only tools; places nothing |
| earnings | `agent_earnings.py` | Report-only: Robinhood's earnings dates for the plan's names, a week back to about three weeks ahead, beside Finviz's; shown in the dashboard's Coming up card and the analyst's brief. No rule reads it |
| analyst | `agent_analyst.py` | Claude, run with **no tools**, reads the day's brief and writes a briefing with questions for the owner |
| lab | `agent_replay.py` | Runs any backtest replays waiting in the lab queue (read-only) |
| report, notify | `agent_web.py`, `agent_notify.py` | Builds the web pages and sends a Telegram summary |
| gap | `agent_gap.py` | Report-only: splits the book's return since the first saved plan by sector, country and name, with each part's share of the gap to SPY and IWN; written to `~/stock_agent_runs/gap.json` by the report step and shown on the Lab page |

Robinhood is reached through the Claude Code CLI's Robinhood connector (`claude -p`). Each
run's payloads, plan, results and log are kept in `~/stock_agent_runs/<date>/`.

**Backtest lab.** The web report's Lab page (`agent_lab.py`, served by `web_serve.py`)
replays the live planner over every saved snapshot with other settings or formulas (target
P/E, margin, slots, per-sector cap, estimate cut, trim, cash, rank limit; Graham fair value;
Magic Formula with or without sector trend, or EBITDA/EV; the estimate-cut block and REIT
track on new buys; a 200-day-average trend check and a 5-point quality score on new names). Each replay runs next to the live
settings over the same dates and is logged, winners and losers, in
`~/stock_agent_runs/lab/`. A difference of 1 point or less is reported as noise. Any day's
note may ask for replays, up to 2 a week (Monday to Sunday); requests for anything the owner
declined, or scheduled for a later retest in `rule_decisions.json`, are refused. The lab
never changes a live setting: those change only in a commit.

**Safety:**
- The run skips NYSE holidays (a hand-kept list in `agent_daily.py`; extend it each
  January).
- It refuses to plan on stale data.
- It does nothing while a `HALT` file exists in the repo.

## Install

Requirements:
- Linux with systemd (built on Omarchy; any distro should work).
- Python 3.12+ (standard library only, nothing to `pip install`).
- The Claude Code CLI, signed in, with the Robinhood connector enabled.

```bash
git clone https://github.com/fphxgallery/Omarchy_Robinhood_Agent.git ~/ClaudeProjects/stock_agent
cd ~/ClaudeProjects/stock_agent
mkdir -p ~/stock_agent_runs/web ~/stock_agent_runs/lab ~/stock_agent_snapshots
python3 -m unittest discover        # all tests should pass
```

Create `.env` in the repo (it is gitignored):

```
TELEGRAM_BOT_TOKEN=          # bot that sends the daily summary
TELEGRAM_CHAT_ID=
AGENT_ANALYST_OAUTH_TOKEN=   # from `claude setup-token`; used only by the analyst
SEC_USER_AGENT=              # "name contact" string that SEC EDGAR requires
RH_ACCOUNT=                  # Robinhood account number; the systemd units pass it as --account
AGENT_REPORT_URL=            # web page link in Telegram messages, e.g. http://<host>:8080
```

Try a dry run, then a live one:

```bash
set -a && . ./.env && set +a
python3 agent_daily.py --account <ACCOUNT>                       # plans, places nothing
python3 agent_daily.py --account <ACCOUNT> --execute --yes-live  # places real orders
```

**Scheduling** uses the systemd units in `systemd/system/`. Each runs as a normal user and
reads `.env` through `EnvironmentFile=`. They are written for user `marc` with the repo in
`~/ClaudeProjects/stock_agent`, so change `User=`, `Group=` and the `/home/marc` paths to
match your machine.

| Unit | Runs | Command |
|---|---|---|
| `stock-agent.timer` / `.service` | Mon–Fri 17:30 New York | `python3 agent_daily.py --account <ACCOUNT> --execute --yes-live` |
| `stock-agent-authcheck.timer` / `.service` | each morning | `python3 agent_authcheck.py --account <ACCOUNT> --notify` (sends Telegram if Robinhood can't be reached, or when the Claude sign-in ends within 3 days; it lasts about 29 days from `claude auth login`) |
| `stock-agent-web.service` | always | `python3 web_serve.py --dir ~/stock_agent_runs/web --port 8080 --lab-dir ~/stock_agent_runs/lab` (the lab directory is its only writable path) |

Install and enable them:

```bash
sudo cp systemd/system/stock-agent* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now stock-agent.timer stock-agent-authcheck.timer stock-agent-web.service
```

**Updating:** `cd ~/ClaudeProjects/stock_agent && git pull`. The next run uses the new code.
