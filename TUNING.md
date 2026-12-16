# TUNING.md

Log of rule changes made by paper tuner to the two FAKE-money paper trading bots:
paper-trader (Solana memecoins) and paper-portfolio (normal crypto day trading).

Rules:
- One knob per bot per change (threshold, filter, take-profit, stop-loss, position size, cooldown). Small steps, never rewrite the strategy.
- Only consider a change after 15+ new closed trades since that bot's last change here.
- Before changing, replay the closed trades under the old rule and the proposed rule. Only change if the replay is clearly better on BOTH win rate AND net P&L.
- Before editing, copy the current script to <bot>/archive/rules-<YYYY-MM-DD-HHMM>/ (America/Detroit time).
- If a change makes the next 15+ trades worse than before it, roll it back and log it here.
- Never edit state.json, trades.csv, balances or start_time; never touch workflows, loop.sh, or real money.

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
