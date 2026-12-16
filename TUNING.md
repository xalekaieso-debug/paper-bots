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

