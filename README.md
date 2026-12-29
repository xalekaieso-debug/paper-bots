# paper-bots

Fake-money paper trading only. No wallets, keys, logins or real trades.

- `paper-trader/`: Solana memecoin paper trader, surviving-coin dip-bounce strategy (GeckoTerminal + DexScreener + RugCheck public APIs), one tick every 5 min.
- `paper-portfolio/`: crypto day trader + BTC and hold benchmarks (Coinbase public market data), one tick every 15 min.

Each bot runs in its own GitHub Actions workflow (`.github/workflows/`), a ~5h45m loop restarted by cron every 6 hours. State is committed back after every tick.
