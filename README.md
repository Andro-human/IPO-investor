# IPO auto-bidder

Applies to Indian main-board IPOs through the Upstox API when institutional (QIB) demand on the closing day
clears a bar, respects a fixed budget, and tells you on Telegram (plus a phone ring) when to approve the UPI
mandate. Optionally sells the allotment on listing day.

The only manual step in live mode is approving the UPI request on your phone.

## How a day goes

| Time (IST) | Job | What it does |
|---|---|---|
| 15:05 | `run` | First pass. Lists main-board IPOs from Upstox and reads their subscription figures (NSE, with chittorgarh as backup). For IPOs closing today whose QIB subscription is already at or above `qib_threshold`, applies 1 lot at cut-off, within the budget. Telegrams the summary and rings you if it applied. |
| 16:05 | `run --recheck` | Final pass, after institutional bidding has ended at 4 PM: applies to IPOs that crossed the bar in the last hour. Only reports if an IPO closing today was still undecided; stays silent unless it applied something or needs you. |
| every 10 min, 15:15–16:55 | `remind` | While one of today's applications still shows an unapproved mandate: Telegram reminder plus a phone ring. Confirms the approval once, then goes quiet. Calls Upstox only while something is waiting. |
| hourly 09:05–21:05 | `allotment` | Only while one of our applications awaits its result (Upstox typically updates around midday the day after the registrar publishes): reports allotted / not allotted once. One Upstox call covers all pending applications. |
| 10:01 | `sell` | On listing day: market-sells allotted shares (if `[sell] enabled`), else tells you to. |
| closing days, 10:05–19:45 | `snapshot` | Logs each closing IPO's subscription figures through the day to `state/sub_history.jsonl` (hourly in the morning, every 15 min from 1 PM, final at 7:45 PM). No Upstox, no Telegram. This is the data the bar gets tuned on. |
| 09:00 | `iplog` | Logs the public IP; alerts if it changed (matters only for auto-sell). |

Decision rules live in `config.toml` (`[strategy]`): QIB bar 30x, 1 lot, budget ₹1,05,000. When the budget can't
cover every qualifying IPO, they are ranked by expected listing gain (from the QIB multiple) × allotment
chance (1 / retail subscription).

### Why subscription and not grey-market premium

Until December 2026 the rule was "GMP ≥ 12% on the closing day". SEBI's advisories of 23 Nov and 16 Dec 2026
asked regulated entities to stop publishing GMP, and the sites this used dropped the figures. Subscription is
exchange data and isn't affected. On the backtest set (`backtest/`, 267 main-board IPOs, 2024–2026) final QIB
subscription ≥ 30x picked 152 IPOs with 90% listing above issue price, against 143 and 86% for GMP ≥ 12%.

Caveat: the backtest uses final figures and the job sees the 3 PM and 4 PM ones, so the bar is strict for now
and `snapshot` is collecting intraday history to tune it.

## Setup

1. Upstox account with UPI linked; TOTP enabled (Settings → Security; save the secret text); 6-digit PIN.
2. Upstox developer app (account.upstox.com → Developer): API key + secret. For auto-sell, also enable
   DDPI in the app and register your static IP against the app.
3. Telegram bot via @BotFather; send it one message.
4. `cp .env.example .env` and fill it in.
5. `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
6. `.venv/bin/python -m ipo_bidder chat-id` → put the id in `.env` (`TELEGRAM_CHAT_ID`).
7. `.venv/bin/python -m ipo_bidder test-auth` (TOTP login + profile) and `notify-test`.
8. Phone ring (optional): in Telegram send `/start` to @CallMeBot_txtbot, allow calls under Settings → Privacy
   and Security → Calls, put your `@username` in `.env` as `CALLMEBOT_USER`, then `python -m ipo_bidder ring-test`.
   CallMeBot is a free third-party service: calls ring for up to 30 seconds and can be delayed, so the Telegram
   message always goes out as well.
9. `.venv/bin/python -m ipo_bidder run --dry-run` → a decision message. Nothing is placed unless
   `[general] mode = "live"`.

On the Linux box: `./deploy/install.sh` installs systemd user timers for every job plus a self-update timer.

## Updating the box

The box is a git checkout of `main` (read-only deploy key) and `ipo-update.timer` runs `deploy/update.sh`
every 5 minutes: if `origin/main` moved, it resets to it, reinstalls deps and systemd units, and posts
"Box updated to …" on Telegram. So the workflow for any change, including config, is:

```
edit → git commit → git push        # picked up within ~5 minutes
```

`config.toml` is tracked, so edit it in git, never on the box (local edits are overwritten). Only `.env`
(secrets) and `state/` live on the box alone. Job crashes are posted to Telegram with the traceback tail.

**Only signed commits are deployed.** The box holds broker credentials, so `update.sh` runs a new commit only if
it carries a valid SSH signature from a key in `~/.config/ipo-bidder/allowed_signers` on the box (bootstrapped
once from `deploy/allowed_signers`, never overwritten from the repo). Anything else is refused and you get one
Telegram alert. Commits from this repo are signed automatically (`commit.gpgsign` with the personal SSH key).
Dependencies install only from `requirements.lock` with `--require-hashes`; regenerate it with
`uv pip compile requirements.txt --universal --generate-hashes -o requirements.lock`.

## Commands

```
python -m ipo_bidder subs             # live subscription figures from NSE and chittorgarh, no Upstox needed
python -m ipo_bidder test-auth        # Upstox TOTP login + profile
python -m ipo_bidder run [--dry-run|--live] [--recheck]
python -m ipo_bidder remind | allotment | sell | snapshot | iplog | ip
python -m ipo_bidder status [--upstox]
python -m ipo_bidder notify-test | ring-test | chat-id
```

## Safety rails

- Live needs `mode = "live"` in config (or `run --live`); `run --dry-run` decides and reports without placing.
- Never bids after `apply_deadline` (16:30 IST); UPI mandates must be approved by 17:00.
- Duplicate protection comes from Upstox's own order list, not a local file. Don't apply manually on
  another broker for the same IPO (one application per PAN).
- Subscription figures only ever grow, so of the two sources the higher one is used. If neither has a QIB
  figure for an IPO closing today, it is not applied and you're told to check it yourself.
- If Upstox's order book can't be read, nothing is applied that day (funds and duplicates can't be checked).
- Sell job only ever touches ISINs of IPOs applied for through Upstox, and only within 3 days of listing.
- Secrets stay in `.env`; state (token, applications, subscription history, logs) in `state/`.

## Files

- `ipo_bidder/` — `upstox.py` (API client), `subs.py` (subscription data), `planner.py` (scoring + budget plan),
  `jobs.py` (the jobs), `notify.py` (Telegram + phone ring), `state.py`, `config.py`, `__main__.py` (CLI).
- `deploy/` — systemd units + `install.sh` / `update.sh`.
- `backtest/` — data collection and simulation used to choose the parameters (2024–2026).
