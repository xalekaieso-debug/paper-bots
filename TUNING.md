# TUNING.md

STANDING RULE FROM NATE (2026-12-17): Every time either bot is tuned or rolled back,
archive its current run (state.json, trades.csv, logs, and history.csv for paper-portfolio)
under <bot>/archive/ and reset that bot to a fresh starting balance ($40 for paper-trader,
$1,000 for paper-portfolio) for a clean read.

Log of rule changes made by paper tuner to the two FAKE-money paper trading bots:
paper-trader (Solana memecoins) and paper-portfolio (normal crypto day trading).

Rules:
- One knob per bot per change (threshold, filter, take-profit, stop-loss, position size, cooldown). Small steps, never rewrite the strategy.
- Only consider a change after 15+ new closed trades since that bot's last change here.
- Before changing, replay the closed trades under the old rule and the proposed rule. Only change if the replay is clearly better on BOTH win rate AND net P&L.
- Before editing, copy the current script to <bot>/archive/rules-<YYYY-MM-DD-HHMM>/ (America/Detroit time).
- If a change makes the next 15+ trades worse than before it, roll it back and log it here.
- Never edit state.json, trades.csv, balances or start_time except for the archive + fresh-balance reset required by the standing rule above; never touch workflows, loop.sh, or real money.

## Log

(no changes yet)


## 2026-12-16 ~3:40 PM ET: Nate's own changes (not paper tuner)

Nate asked for two changes directly. These are his choices, not tuner experiments.

### paper-trader (Solana memecoins): buy like all the time
Nate: "I want the memecoin one to be buying like all the time".
Backup of the old script: paper-trader/archive/2026-12-16-pre-frequent/trader.py
- 1-hour volume floor $80k -> $5k.
- Liquidity floor $10k -> $5k.
- Top-10 holder cap 30% -> 55%.
- Max pair age 6h -> 72h.
- Bet size $4 -> $3, max open positions 5 -> 10, up to 4 buys per 5-minute cycle.
- Coins skipped earlier (never bought) are checked again every 15 minutes, because the
  discovery lists barely change between cycles and most cycles had no new coins.
- Still blocked: rugcheck danger/rugged, mint/freeze authority, LP not locked, no price,
  no pair data, no holder data.
- Unchanged: take profit +75%, stop loss -30%, 6h max hold.
NOTE FOR paper tuner: paper-trader is intentionally set to high-frequency buying.
Do not re-tighten these filters, the re-check, or the position limits into rare trades.

### paper-portfolio (normal crypto daytrader): buy in the morning, sell at close
Nate: "the crypto one to be buying in the morning and selling at close".
Backup of the old script: paper-portfolio/archive/2026-12-16-pre-morning-close/daytrader.py
- daytrader buys once per ET day, on the first cycle from 9:30 AM to 10:30 AM ET
  (America/New_York, DST-safe). It remembers the day in daytrader.last_entry_date_et.
- The BTC 20-hour SMA filter no longer blocks buys.
- Each morning it ranks the 30-coin universe by 4-hour return (15m candles), falling back
  to 24h-volume order, and buys the top 4 (MAX_POS), splitting cash evenly. 7 days a week.
- At/after 4:00 PM ET (and any time before 9:30 AM ET) all open daytrader positions are
  sold at the current price with reason "market_close".
- Intraday -1.5% stop loss and +3% take profit stay. btc and hold benchmarks untouched.
NOTE FOR paper tuner: paper-portfolio is intentionally set to buy at 9:30 AM ET and sell
at 4:00 PM ET every day. Tune selection/stops within this schedule only; do not re-add a
filter that blocks morning entries and do not remove the 4:00 PM ET close.

## 2026-12-17 ~1:45 PM ET: paper-portfolio daytrader wider take-profit, slightly wider stop, 4-coin buy fix

Backup of the previous script: paper-portfolio/archive/2026-12-17-pre-wide-stops/daytrader.py

Nate wants it to cut losses fairly quickly, and let winners ride until 4:00 PM ET unless
there is a huge jump.
- Stop-loss SL: -1.5% -> -2.5% (D("0.025")). Cut losses fairly quickly.
- Take-profit TP: +3% -> +15% (D("0.15")). Let winners ride to the 4:00 PM ET close unless a huge jump.
- Unchanged: morning buy 9:30-10:30 AM ET once per day, 4:00 PM ET market_close sell.

Why the 2026-12-17 9:34 AM ET morning buy bought only 3 coins (STRK, WLD, ENA):
- Ranking was STRK, WLD, ENA, ALGO. The first three buys cost 250.00000001 + 250 + 250,
  leaving cash 249.99999999.
- The 4th buy (ALGO) was sized from that remaining cash, but rounding made its cost
  250.00000000, one hundred-millionth above the cash left, so it was silently skipped
  and $250 sat idle. No price fetch failed (errors were empty in the run log).
Fix:
- buy_with_budget now keeps shrinking the quantity until the cost fits the budget.
- If a morning pick fails (price fetch error or can't be sized), the next-ranked coin is
  bought instead, until 4 slots are filled. Skips are now logged in errors.

## 2026-12-17 ~1:50 PM ET: reset both bots to fresh balances (Nate's reset-on-tune rule)

Nate: "We need to reset them every time we tune them for a fresh read". Both bots were
tuned today, so both runs were archived and both balances reset.
- paper-trader: old run archived to paper-trader/archive/2026-12-17-pre-reset/
  (state.json, trades.csv, trader.log). state.json reset to fresh $40.00, trades.csv
  back to header only, trader.log emptied. Rules unchanged.
- paper-portfolio: old run archived to paper-portfolio/archive/2026-12-17-pre-reset/
  (state.json, trades.csv, history.csv, daemon.log). Fresh $1,000.00 made with
  daytrader.py init at live Coinbase prices (btc, hold and daytrader all start at $1,000);
  history.csv and daemon.log start clean. Rules unchanged (-2.5% stop, +15% take profit,
  9:30 AM ET buy, 4:00 PM ET close).

## 2026-12-17 ~2:00 PM ET: price-path logging + free auto_tuner.py (no trading rules changed, no balance reset)

Nate wanted to save Grok Bot usage, so the hourly tuning check moved into a free GitHub Actions script.
- Both bots now save the prices they already check while holding a coin (no extra API calls):
  paper-trader keeps a price_history list on each position (kept in closed_trades in state.json);
  paper-portfolio keeps it on each daytrader position and writes each closed trade with its path
  to paper-portfolio/price_history.jsonl. Backward-compatible with positions opened before this.
- Script backups: paper-trader/archive/rules-2026-12-17-1356/trader.py, paper-portfolio/archive/rules-2026-12-17-1356/daytrader.py.
- New auto_tuner.py (stdlib only) runs hourly at :30 via .github/workflows/auto-tuner.yml. Per bot it waits
  for 15+ closed trades with price paths since the last change, replays one small step of ONE exit knob
  (paper-trader: take-profit -0.15, stop-loss 5 pts tighter, max hold -1h; paper-portfolio: take-profit -2.5 pts
  with a 10% floor, stop-loss 0.5 pts tighter with a 1% floor) and changes it only if the replay beats the
  current rule on BOTH win rate (+5 pts) and net P&L. On a change or rollback it backs up the script, archives
  the run, resets that bot ($40 / $1,000) for a fresh read and logs here. It rolls a change back if the next
  15+ trades are clearly worse, and never retries a rolled-back value.
- It never touches buy filters, position limits, the 9:30 AM-4:00 PM ET schedule, workflows or loop.sh.
  Only one bot is changed per run, and it waits for a gap between bot ticks before pushing.
- Wider stops, higher take-profits or longer holds can't be replayed (prices after a real exit are not saved),
  so the tuner only tries changes that exit earlier.
- To pause it: add a line that starts with AUTO_TUNER_PAUSE: followed by all, paper-trader or paper-portfolio.
- tuner_state.json (repo root) remembers the last change per bot for rollback checks.

## 2026-12-17 9:32 PM ET: auto_tuner tuned paper-trader TP (take-profit) 0.75 -> 0.6

- Why: replaying the last 19 closed trades (recorded price paths), the new take-profit beat the current rule on both win rate and net P&L.
- Replay, old rule: 4/19 wins (21%), net -$9.10.
- Replay, new rule: 5/19 wins (26%), net -$7.87.
- Backup of the previous script: paper-trader/archive/rules-2026-12-17-2132/trader.py; previous run archived in paper-trader/archive/run-2026-12-17-2132/.
- paper-trader was reset to a fresh $40 start for a clean read. Small samples are a rough read.
- auto_tuner checks the next 15+ trades and rolls this back if they are clearly worse.


## 2026-12-18 11:27 AM ET: auto_tuner tuned paper-trader TP (take-profit) 0.6 -> 0.45

- Why: replaying the last 44 closed trades (recorded price paths), the new take-profit beat the current rule on both win rate and net P&L.
- Replay, old rule: 13/44 wins (30%), net -$6.66.
- Replay, new rule: 17/44 wins (39%), net -$1.04.
- Backup of the previous script: paper-trader/archive/rules-2026-12-18-1127/trader.py; previous run archived in paper-trader/archive/run-2026-12-18-1127/.
- paper-trader was reset to a fresh $40 start for a clean read. Small samples are a rough read.
- auto_tuner checks the next 15+ trades and rolls this back if they are clearly worse.


## 2026-12-18 3:42 PM ET: auto_tuner ROLLED BACK paper-trader TP (take-profit) 0.45 -> 0.6

- Why: average P&L per trade fell over the 22 trades since the change.
- Before the change: 13/44 wins (30%), avg -5.05% per trade.
- After the change: 8/22 wins (36%), net -$5.43, avg -8.22% per trade.
- Backup of the script being rolled back: paper-trader/archive/rules-2026-12-18-1542/trader.py; run archived in paper-trader/archive/run-2026-12-18-1542/.
- paper-trader was reset to a fresh $40 start for a clean read. Small samples are a rough read.
- TP 0.45 is now blocked so the tuner will not retry it.



## 2026-12-22 10:10 AM ET: paper tuner (Nate approved) paper-trader NEW_MIN_AGE_H (minimum coin age) none -> 1.0

- Knob: NEW_MIN_AGE_H none (no minimum) -> 1.0 hour. Coins whose pair is under 1 hour old are skipped (reason too_young_under_1h);
  skipped coins are re-checked every 15 minutes like other skips, so they can be bought once they are 1h+ old.
- Why: Nate approved overriding the standing high-frequency-buying rule after the Dec 22 replay. Over 205 closed trades since
  the 2026-12-18 rollback, coins at least 1 hour old were 23/65 wins (35%), +$1.32, vs 61/205 (30%), -$39.91 overall.
- Trades before this change: 205 closed (61 wins).
- Backup of the previous script: paper-trader/archive/rules-2026-12-22-1009/trader.py; previous run archived in paper-trader/archive/run-2026-12-22-1009/ (state.json, trades.csv, trader.log).
- paper-trader was reset to a fresh $40.00 start for a clean read. Small samples are a rough read.

## 2026-12-22 10:10 AM ET: paper tuner (Nate approved) paper-portfolio TP (take-profit) 0.15 -> 0.02

- Knob: TP +15% -> +2%. Stop-loss -2.5%, the 9:30 AM ET morning buy and the 4:00 PM ET close are unchanged.
- Why: Nate approved overriding the standing "let winners ride to 4 PM" rule after the Dec 22 replay. Over the 16 closed
  daytrader trades, a +2% take-profit was 9/16 wins (56%), -$28.35, vs 5/16 (31%), -$52.82 with +15%.
- Trades before this change: 16 closed (5 wins).
- Backup of the previous script: paper-portfolio/archive/rules-2026-12-22-1009/daytrader.py; previous run archived in paper-portfolio/archive/run-2026-12-22-1009/ (state.json, trades.csv, history.csv, daemon.log, price_history.jsonl).
- The built-in self-test's expected TP was updated from 0.15 to 0.02 to match.
- paper-portfolio was reset to a fresh $1,000.00 start (daytrader, btc and hold) with daytrader.py init at live Coinbase prices, for a clean read. Small samples are a rough read.
- auto_tuner.py only lowers take-profit and its paper-portfolio floor is 10%, so it will not move TP 0.02 on its own.


## 2026-12-28 11:20 PM ET: Nate's own change (not paper tuner): paper-trader strategy -> surviving-coin dip-bounce (dip_bounce_v1)

Nate approved this strategy ("Yes, test the surviving-coin dip-bounce strategy on a fresh $40 fake test") after the old
buy-almost-every-new-coin strategy lost almost all of its fake $40 (Dec 22 run: 249 closed trades, 74 wins, cash $0.00).
This replaces the whole paper-trader strategy. It overrides the 2026-12-16 standing preference for buying all the time
and the 2026-12-22 NEW_MIN_AGE_H change; those notes no longer apply to paper-trader.

- Coins: Solana memecoin pools 1 to 60 days old, market cap $250k-$20M, liquidity at least $50k, found on GeckoTerminal's
  free public trending and top-volume pool lists (DexScreener new-coin lists are no longer used for discovery).
  Scam checks kept: RugCheck danger/rugged, mint/freeze authority, LP under 90% locked/burned, top-10 holders over 55%.
- Buy: on completed GeckoTerminal hourly candles, price fell 35%+ below its 72-hour high within the 12 candles before the last
  completed one, then the last completed candle closed green and above the previous candle's high (and still under 90% of
  the 72h high). Fake buy at the live DexScreener price + 2%.
- Sell: -20% vs entry. Once up 30% vs entry, sell if price falls 30% from its peak. Sell after 7 days regardless.
  These replace the old +60% / -30% / 6h exits. Fake sell at price - 2%. Liquidity under $100 or 3 missed price checks /
  30 minutes without price data = total loss (rug).
- Size: $3 fake per trade, at most 3 open; no buy when cash is under $3.
- Backtest before approval (40-50 days of hourly charts, 33 surviving coins): +$35.27 over 314 trades, but all of it came from
  3 huge winners, it lost money in the first half, and capped at 3 open trades it lost -$4.70. Not proven; this is a fresh test.
- Backup of the previous script: paper-trader/archive/rules-2026-12-28-2320/trader.py.
- Archive + reset (standing rule): the first live cycle of the new script moves the then-current state.json, trades.csv and
  trader.log to paper-trader/archive/run-<YYYY-MM-DD-HHMM ET>/ and starts a fresh $40.00 run, exactly once (state.json gets
  "strategy": "dip_bounce_v1"; the reset is logged as the first line of trader.log and a "reset" row in trades.csv).
- auto_tuner.py is paused for paper-trader only (line below) so it cannot tune or reset this test. The new script has no TP knob,
  so auto_tuner would skip paper-trader even without the pause. paper-portfolio is unchanged and still tuned.
NOTE FOR paper tuner: do not tune, roll back or reset paper-trader during this 14-day test unless Nate asks.

- 11:30 PM ET follow-up (same test, no reset): the first live cycle got a GeckoTerminal 429 (GitHub runners share IPs), so GeckoTerminal calls are now spaced 6 s apart (max 14 per cycle), a 429 waits 15 s and retries once, and the pool lists refresh every 15 minutes (cached in state.json) instead of every cycle.

## 2026-12-29 7:33 PM ET: Nate's own change (not paper tuner): paper-trader 24-hour rebuy cooldown (dip_bounce_v2)

Nate approved this change ("yes") on 2026-12-29. Reason: on 2026-12-29 the bot sold MEOWZILLA at 2:05:19 AM ET on a
trailing stop, bought the same coin again one second later at 2:05:20 AM ET, and lost $1.28 on that second buy 5 minutes later.
- After any sell (including a rug), the same coin, identified by its mint address rather than its symbol, cannot be bought
  again for 24 hours. Skipped coins are counted in skip_reasons as sold_recently_24h.
- Cooldowns are saved in state.json across cycles, and entries are removed when 24 hours have passed.
- All other dip_bounce_v1 rules are unchanged.
- Backup of the previous script: paper-trader/archive/rules-2026-12-29-1933/trader.py.
- Archive + reset (standing rule): the first live cycle of the new script moves the then-current state.json, trades.csv and
  trader.log to paper-trader/archive/run-<YYYY-MM-DD-HHMM ET>/ and starts a fresh $40.00 run, exactly once
  (state.json "strategy": "dip_bounce_v2"). paper-portfolio is unchanged.
NOTE FOR paper tuner: keep paper-trader paused; do not tune, roll back or reset it during this test unless Nate asks.

AUTO_TUNER_PAUSE: paper-trader
