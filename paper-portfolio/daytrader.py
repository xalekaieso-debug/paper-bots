#!/usr/bin/env python3
"""
PAPER (fake money) crypto day-trading simulator. No real trades, no logins, no keys.
Data: Coinbase public market data only (https://api.exchange.coinbase.com).

FIXED RULES (written 2026-12-14 at start; do not tweak mid-test):

Three fake portfolios, $1,000 each, started at init.

1. daytrader
   Universe: the 30 most-traded USD pairs on Coinbase by 24h USD volume
   (24h base volume * last price), refreshed at least daily. Only quote USD,
   status online, trading_disabled false. Excludes stablecoins (explicit list,
   fx_stablecoin flag, plus anything whose 24h high/low/last all sit within
   0.97-1.03), memecoins (explicit list below), wrapped/staked tokens
   (WBTC, CBBTC, CBETH, WETH, ...), and gold tokens (PAXG, XAUT).
   Candles: closed 15-minute candles only.
   Entry: latest closed 15m candle's close > highest high of the prior 16 candles
   (prior 4 hours, excluding the latest candle) AND latest candle volume >= 1.5x
   the average volume of those prior 16 candles AND BTC-USD latest closed 1-hour
   close > its 20-period SMA of closed 1-hour closes (SMA includes the latest).
   Buy at the ticker price at cycle time. Candidates ranked by volume ratio;
   fill best first. Never two positions in the same coin; a coin is not re-entered
   on the same signal candle it was last exited on.
   Sizing: position cost incl. fee = min(20% of current daytrader equity, cash).
   Max 4 open positions.
   Exits: take profit +15% of entry price, stop loss -2.5% of entry price, or
   time exit 24h after entry. Each cycle checks the closed 15m candles since the
   last check (only candles that began at/after entry): low <= stop -> exit at
   stop; high >= target -> exit at target; both in one candle -> STOP first.
   If a stop/target level is crossed at the current price but no candle showed
   it, exit at the worse of level and current price. At/after 24h, remaining
   candles are not checked; exit at current price.
   Order per cycle: exits first, then entries.

2. btc: 100% BTC-USD bought once at start, held.
3. hold: equal thirds BTC, ETH, SOL bought once at start, held.

Every fake buy or sell costs 0.6% of notional (fee + slippage). Buys: fee on top
of notional. Sells: fee taken out of proceeds. Decimal math; quantities rounded
down, costs/fees rounded up (8 dp), never in the daytrader's favor.

CLI: init [--force] | cycle | daemon | status | report [--json] | ensure | selftest
"""
import csv
import fcntl
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP, getcontext
from zoneinfo import ZoneInfo

getcontext().prec = 40

DIR = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(DIR, "state.json")
TRADES = os.path.join(DIR, "trades.csv")
HISTORY = os.path.join(DIR, "history.csv")
LOG = os.path.join(DIR, "daemon.log")
PIDF = os.path.join(DIR, "daytrader.pid")
LOCK = os.path.join(DIR, ".daytrader.lock")

BASE = "https://api.exchange.coinbase.com"
UA = "paper-portfolio-daytrader/1.0 (public market data, paper trading)"
D = Decimal
START_CASH = D("1000")
FEE = D("0.006")
TP = D("0.15")           # +15% (was +3%): let winners ride to the 4:00 PM ET close unless a huge jump
SL = D("0.025")          # -2.5% (was -1.5%): cut losses fairly quickly (Nate 2026-12-17)
VOL_MULT = D("1.5")
LOOKBACK = 16
BTC_SMA_N = 20
MAX_POS = 4
POS_FRAC = D("0.20")
MAX_HOLD = 24 * 3600
UNIVERSE_N = 30
UNIVERSE_REFRESH = 24 * 3600
Q8 = D("0.00000001")
DETROIT = ZoneInfo("America/Detroit")
NEW_YORK = ZoneInfo("America/New_York")
MORNING_START = (9, 30)    # buy window opens 9:30 AM ET
MORNING_END = (10, 30)     # ...and closes 10:30 AM ET (late ticks still get in)
CLOSE_TIME = (16, 0)       # sell everything at/after 4:00 PM ET
MOMENTUM_BARS = 16         # 4 hours of 15m candles

STABLES = {"USDT", "USDC", "DAI", "PYUSD", "EURC", "USDS", "FDUSD", "GUSD", "PAX", "USD1",
           "BUSD", "TUSD", "USDP", "UST", "USTC", "MUSD", "USDE", "USDD", "FRAX", "LUSD",
           "SUSD", "GYEN", "EUROC", "USDG", "RLUSD", "USD0", "GHO", "CRVUSD", "USDF"}
MEMES = {"DOGE", "SHIB", "PEPE", "BONK", "WIF", "FLOKI", "TRUMP", "MOG", "POPCAT", "PENGU",
         "FARTCOIN", "BRETT", "MEW", "TURBO", "SPX", "USELESS", "PUMP", "GIGA", "PNUT",
         "NEIRO", "BOME", "MYRO", "WEN", "SLERF", "MICHI", "PONKE", "BABYDOGE", "LADYS",
         "TOSHI", "KEYCAT", "DEGEN", "CHILLGUY", "MOODENG", "GOAT", "MELANIA", "BODEN",
         "MOTHER", "HARAMBE", "SUNDOG", "BIRB", "CLANKER", "DOGINME", "HIPPO", "FWOG",
         "COQ", "SIGMA", "MAGA", "TREMP", "BERT", "CHEEMS", "DOGS", "HMSTR", "MEME",
         "WOJAK", "ANDY", "MOCHI", "SNEK", "SPX6900", "JELLYJELLY", "PIPPIN", "ELON",
         "SAMO", "KISHU", "AKITA", "HOGE", "LUCE", "RETARDIO", "BILLY", "MANEKI", "NPC"}
WRAPPED = {"WBTC", "CBBTC", "CBETH", "WETH", "STETH", "WSTETH", "TBTC", "SOLVBTC", "LBTC",
           "WEETH", "RETH", "METH", "CBXRP", "EZETH", "RSETH", "JITOSOL", "MSOL",
           "CBDOGE", "WSOL", "BTCB", "PAXG", "XAUT"}

TRADE_COLS = ["timestamp_utc", "portfolio", "product", "side", "qty", "price", "notional",
              "fee", "reason", "pnl_after_fees"]
PRICE_PATHS = os.path.join(DIR, "price_history.jsonl")   # one line per closed daytrader trade
PRICE_HISTORY_MAX = 400
HIST_COLS = ["timestamp_utc", "daytrader_value", "daytrader_cash", "open_positions",
             "btc_value", "hold_value"]


def now_ts():
    return int(time.time())


def iso_utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def et(ts):
    return datetime.fromtimestamp(ts, DETROIT).strftime("%Y-%m-%d %H:%M ET")


def log(msg):
    print(f"{iso_utc(now_ts())} {msg}", flush=True)


def down8(x):
    return D(x).quantize(Q8, rounding=ROUND_DOWN)


def up8(x):
    return D(x).quantize(Q8, rounding=ROUND_UP)


def money(x):
    return D(x).quantize(D("0.01"), rounding=ROUND_DOWN)


def pct(v, start):
    return (D(v) / D(start) - 1) * 100


def http_json(path, tries=5):
    url = BASE + path
    delay = 1.0
    last = None
    for i in range(tries):
        time.sleep(0.25)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429 or e.code >= 500:
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            last = e
            time.sleep(delay)
            delay *= 2
    raise RuntimeError(f"GET {path} failed after {tries} tries: {last}")


def get_candles(product, gran, start=None, end=None):
    """Sorted list of CLOSED candles: dicts t, low, high, open, close, volume (Decimal)."""
    q = f"/products/{product}/candles?granularity={gran}"
    if start is not None and end is not None:
        q += f"&start={iso_utc(start)}&end={iso_utc(end)}"
    raw = http_json(q)
    now = now_ts()
    out = []
    for row in raw:
        t = int(row[0])
        if t + gran > now:
            continue
        out.append({"t": t, "low": D(str(row[1])), "high": D(str(row[2])), "open": D(str(row[3])),
                    "close": D(str(row[4])), "volume": D(str(row[5]))})
    out.sort(key=lambda c: c["t"])
    return out


def get_price(product):
    t = http_json(f"/products/{product}/ticker")
    return D(str(t["price"]))


def load_state():
    with open(STATE) as f:
        return json.load(f)


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE)


def append_csv(path, cols, row):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        if new:
            w.writeheader()
        w.writerow(row)


class Lock:
    def __enter__(self):
        self.f = open(LOCK, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def build_universe():
    products = http_json("/products")
    stats = http_json("/products/stats")
    rows = []
    for p in products:
        if p.get("quote_currency") != "USD":
            continue
        if p.get("status") != "online" or p.get("trading_disabled"):
            continue
        base = p.get("base_currency", "").upper()
        pid = p["id"]
        if base in STABLES or base in MEMES or base in WRAPPED or p.get("fx_stablecoin"):
            continue
        s = stats.get(pid, {}).get("stats_24hour", {})
        try:
            vol = D(str(s.get("volume", "0")))
            last = D(str(s.get("last", "0")))
            hi = D(str(s.get("high", "0")))
            lo = D(str(s.get("low", "0")))
        except Exception:
            continue
        if last <= 0 or vol <= 0:
            continue
        if all(D("0.97") <= x <= D("1.03") for x in (last, hi, lo)):
            continue
        rows.append((vol * last, pid))
    rows.sort(key=lambda r: (-r[0], r[1]))
    return [{"product": pid, "usd_volume_24h": str(money(v))} for v, pid in rows[:UNIVERSE_N]]


def cached_price(cache, product):
    if product not in cache:
        cache[product] = get_price(product)
    return cache[product]


def daytrader_equity(st, cache):
    dt = st["daytrader"]
    eq = D(dt["cash"])
    for pos in dt["positions"]:
        eq += D(pos["qty"]) * cached_price(cache, pos["product"])
    return eq


def btc_value(st, cache):
    return D(st["btc"]["qty"]) * cached_price(cache, "BTC-USD") + D(st["btc"]["cash"])


def hold_value(st, cache):
    return sum((D(h["qty"]) * cached_price(cache, h["product"]) for h in st["hold"]["holdings"]), D(0)) \
        + D(st["hold"]["cash"])


def update_dd(port, value):
    v = D(value)
    peak = D(port["peak"])
    if v > peak:
        peak = v
        port["peak"] = str(peak)
    dd = (peak - v) / peak if peak > 0 else D(0)
    if dd > D(port["max_drawdown"]):
        port["max_drawdown"] = str(dd)


def record_trade(ts, portfolio, product, side, qty, price, notional, fee, reason, pnl=""):
    append_csv(TRADES, TRADE_COLS, {
        "timestamp_utc": iso_utc(ts), "portfolio": portfolio, "product": product, "side": side,
        "qty": str(qty), "price": str(price), "notional": str(notional), "fee": str(fee),
        "reason": reason, "pnl_after_fees": "" if pnl == "" else str(pnl)})


def record_price(pos, t, low, high, close, kind):
    """Price-path logging for replaying stops/take-profits later (no extra API calls).
    Points are [unix_ts, low, high, close, kind]: b=buy, c=closed 15m candle the exit check
    already fetched, p=ticker price checked this cycle, x=exit price (market close).
    Older positions without price_history get one on first check."""
    try:
        ph = pos.setdefault("price_history", [])
        ph.append([int(t), float(low), float(high), float(close), kind])
        if len(ph) > PRICE_HISTORY_MAX:
            del ph[1:len(ph) - PRICE_HISTORY_MAX + 1]   # keep the first (entry) point
    except Exception:
        pass


def save_closed_path(pos, ts, exit_price, reason, pnl):
    """Append the closed trade with its price path to price_history.jsonl (never raises)."""
    try:
        rec = {"product": pos["product"], "entry_ts": int(pos["entry_ts"]), "entry_price": str(pos["entry_price"]),
               "qty": str(pos["qty"]), "cost": str(pos["cost"]), "stop": str(pos.get("stop")),
               "target": str(pos.get("target")), "exit_ts": int(ts), "exit_price": str(exit_price),
               "exit_reason": reason, "pnl_after_fees": str(pnl), "sl": str(SL), "tp": str(TP),
               "price_history": pos.get("price_history", [])}
        with open(PRICE_PATHS, "a") as f:
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
    except Exception as e:
        log(f"price path save failed: {e}")


def buy_with_budget(budget, price):
    """budget = total cash to spend incl fee. qty rounded down, notional & fee rounded up."""
    qty = down8((D(budget) / (1 + FEE)) / D(price))
    notional = up8(qty * D(price))
    fee = up8(notional * FEE)
    cost = notional + fee
    for _ in range(50):
        if cost <= D(budget) or qty <= 0:
            break
        # drop enough units to cover the overshoot (at least one 1e-8 step)
        steps = max(D(1), ((cost - D(budget)) / D(price) / Q8).to_integral_value(rounding=ROUND_UP))
        qty = down8(max(D(0), qty - steps * Q8))
        notional = up8(qty * D(price))
        fee = up8(notional * FEE)
        cost = notional + fee
    return qty, notional, fee, cost


def sell_proceeds(qty, price):
    notional = down8(D(qty) * D(price))
    fee = up8(notional * FEE)
    return notional, fee, notional - fee


def check_exit_candles(pos, candles):
    """Walk closed candles in time order. Returns (reason, price) or None.
    Candles that begin before entry or at/after entry+24h are ignored.
    Both stop and target in one candle -> stop."""
    entry_t = int(pos["entry_ts"])
    stop = D(pos["stop"])
    target = D(pos["target"])
    for c in sorted(candles, key=lambda c: c["t"]):
        if c["t"] < entry_t or c["t"] >= entry_t + MAX_HOLD:
            continue
        if c["low"] <= stop:
            return ("stop_loss", stop)
        if c["high"] >= target:
            return ("take_profit", target)
    return None


def in_morning_window(ts):
    """True from 9:30 AM ET (inclusive) to 10:30 AM ET (exclusive)."""
    d = datetime.fromtimestamp(ts, NEW_YORK)
    return MORNING_START <= (d.hour, d.minute) < MORNING_END


def is_market_closed(ts):
    """True outside 9:30 AM - 4:00 PM ET, i.e. when daytrader positions must be sold."""
    d = datetime.fromtimestamp(ts, NEW_YORK)
    return not (MORNING_START <= (d.hour, d.minute) < CLOSE_TIME)


def morning_entry_due(daytrader, ts):
    """Morning buy happens only inside the window and only once per ET calendar day."""
    today_et = datetime.fromtimestamp(ts, NEW_YORK).date().isoformat()
    return in_morning_window(ts) and daytrader.get("last_entry_date_et") != today_et


def momentum_4h(candles):
    """Return over the last 4 hours of closed 15m candles (latest close vs close 16 candles earlier)."""
    if len(candles) < MOMENTUM_BARS + 1:
        return None
    base = candles[-1 - MOMENTUM_BARS]["close"]
    if base <= 0:
        return None
    return candles[-1]["close"] / base - 1


def evaluate_signal(candles):
    if len(candles) < LOOKBACK + 1:
        return False, D(0), None, "not enough candles"
    last = candles[-1]
    prior = candles[-1 - LOOKBACK:-1]
    hi = max(c["high"] for c in prior)
    avg_vol = sum((c["volume"] for c in prior), D(0)) / LOOKBACK
    ratio = (last["volume"] / avg_vol) if avg_vol > 0 else D(0)
    ok = last["close"] > hi and avg_vol > 0 and last["volume"] >= VOL_MULT * avg_vol
    info = f"close {last['close']} vs prior4h high {hi}; vol ratio {ratio.quantize(D('0.01'))}"
    return ok, ratio, last["t"], info


def btc_filter():
    c = get_candles("BTC-USD", 3600)
    if len(c) < BTC_SMA_N:
        return False, None, None
    closes = [x["close"] for x in c[-BTC_SMA_N:]]
    sma = sum(closes, D(0)) / BTC_SMA_N
    return closes[-1] > sma, closes[-1], sma


def cmd_init(force=False):
    with Lock():
        if os.path.exists(STATE) and not force:
            print("state.json exists; refusing to re-init (use --force)")
            return 1
        if force:
            for p in (TRADES, HISTORY):
                if os.path.exists(p):
                    os.replace(p, p + f".bak{now_ts()}")
        ts = now_ts()
        prices = {p: get_price(p) for p in ("BTC-USD", "ETH-USD", "SOL-USD")}
        st = {"start_ts": ts, "start_utc": iso_utc(ts), "start_value": str(START_CASH),
              "rules_version": "2026-12-14 fixed", "last_cycle_ts": None, "last_cycle_slot": None,
              "last_history_hour": None, "universe": [], "universe_refreshed_ts": None}
        q, n, f, cost = buy_with_budget(START_CASH, prices["BTC-USD"])
        record_trade(ts, "btc", "BTC-USD", "buy", q, prices["BTC-USD"], n, f, "initial")
        st["btc"] = {"qty": str(q), "cash": str(START_CASH - cost), "entry_price": str(prices["BTC-USD"]),
                     "fees_paid": str(f), "peak": str(START_CASH), "max_drawdown": "0"}
        st["hold"] = {"holdings": [], "cash": "0", "fees_paid": "0", "peak": str(START_CASH), "max_drawdown": "0"}
        third = START_CASH / 3
        hcash, hfees = D(0), D(0)
        for p in ("BTC-USD", "ETH-USD", "SOL-USD"):
            q, n, f, cost = buy_with_budget(third, prices[p])
            record_trade(ts, "hold", p, "buy", q, prices[p], n, f, "initial")
            st["hold"]["holdings"].append({"product": p, "qty": str(q), "entry_price": str(prices[p])})
            hcash += third - cost
            hfees += f
        st["hold"]["cash"] = str(hcash)
        st["hold"]["fees_paid"] = str(hfees)
        st["daytrader"] = {"cash": str(START_CASH), "positions": [], "fees_paid": "0", "closed_trades": 0,
                           "wins": 0, "losses": 0, "realized_pnl": "0", "peak": str(START_CASH),
                           "max_drawdown": "0", "last_exit_candle": {}}
        st["universe"] = build_universe()
        st["universe_refreshed_ts"] = ts
        cache = {}
        update_dd(st["btc"], btc_value(st, cache))
        update_dd(st["hold"], hold_value(st, cache))
        save_state(st)
        print(f"initialized at {iso_utc(ts)} ({et(ts)}); btc {prices['BTC-USD']} eth {prices['ETH-USD']} sol {prices['SOL-USD']}")
        print("universe:", " ".join(u["product"] for u in st["universe"]))
        return 0


def run_cycle(verbose=True):
    with Lock():
        st = load_state()
        now = now_ts()
        slot = now // 900 * 900
        if st.get("last_cycle_slot") == slot:
            if verbose:
                print(f"cycle for slot {iso_utc(slot)} already done; skipping")
            return {"skipped": True, "slot": iso_utc(slot)}
        cache = {}
        events, errors = [], []
        dt = st["daytrader"]

        if not st.get("universe") or now - int(st.get("universe_refreshed_ts") or 0) >= UNIVERSE_REFRESH:
            try:
                u = build_universe()
                if len(u) >= 10:
                    st["universe"] = u
                    st["universe_refreshed_ts"] = now
            except Exception as e:
                log(f"universe refresh failed, keeping old list: {e}")

        # exits
        # outside 9:30 AM - 4:00 PM ET every open daytrader position is sold at market
        # (4:00 PM close; also clears anything left over before the next morning's buy)
        close_due = is_market_closed(now)
        still = []
        for pos in dt["positions"]:
            entry_t = int(pos["entry_ts"])
            if close_due:
                try:
                    exit_price = cached_price(cache, pos["product"])
                except Exception as e:
                    errors.append(f"market_close price {pos['product']}: {e}")
                    still.append(pos)
                    continue
                n, f, proceeds = sell_proceeds(pos["qty"], exit_price)
                pnl = proceeds - D(pos["cost"])
                dt["cash"] = str(D(dt["cash"]) + proceeds)
                dt["fees_paid"] = str(D(dt["fees_paid"]) + f)
                dt["closed_trades"] += 1
                if pnl > 0:
                    dt["wins"] += 1
                else:
                    dt["losses"] += 1
                dt["realized_pnl"] = str(D(dt["realized_pnl"]) + pnl)
                dt["last_exit_candle"][pos["product"]] = slot - 900
                record_price(pos, now, exit_price, exit_price, exit_price, "x")
                save_closed_path(pos, now, exit_price, "market_close", down8(pnl))
                record_trade(now, "daytrader", pos["product"], "sell", pos["qty"], exit_price, n, f,
                             "market_close", down8(pnl))
                events.append(f"SELL {pos['product']} market_close @ {exit_price} pnl {down8(pnl)}")
                continue
            checked = int(pos.get("checked_until", entry_t))
            exit_reason = exit_price = None
            candles = None
            try:
                candles = get_candles(pos["product"], 900, start=checked - 900, end=now)
            except Exception as e:
                errors.append(f"exit candles {pos['product']}: {e}")
            if candles is not None:
                candles = [c for c in candles if c["t"] >= checked]
                for c in sorted(candles, key=lambda c: c["t"]):
                    if entry_t <= c["t"] < entry_t + MAX_HOLD:
                        record_price(pos, c["t"], c["low"], c["high"], c["close"], "c")
                r = check_exit_candles(pos, candles)
                if r:
                    exit_reason, exit_price = r
                if candles:
                    pos["checked_until"] = candles[-1]["t"] + 900
            if exit_reason is None:
                cur = cached_price(cache, pos["product"])
                record_price(pos, now, cur, cur, cur, "p")
                if cur <= D(pos["stop"]):
                    exit_reason, exit_price = "stop_loss", min(D(pos["stop"]), cur)
                elif now >= entry_t + MAX_HOLD:
                    exit_reason, exit_price = "time_exit", cur
                elif cur >= D(pos["target"]):
                    exit_reason, exit_price = "take_profit", D(pos["target"])
            if exit_reason:
                n, f, proceeds = sell_proceeds(pos["qty"], exit_price)
                pnl = proceeds - D(pos["cost"])
                dt["cash"] = str(D(dt["cash"]) + proceeds)
                dt["fees_paid"] = str(D(dt["fees_paid"]) + f)
                dt["closed_trades"] += 1
                if pnl > 0:
                    dt["wins"] += 1
                else:
                    dt["losses"] += 1
                dt["realized_pnl"] = str(D(dt["realized_pnl"]) + pnl)
                dt["last_exit_candle"][pos["product"]] = slot - 900
                save_closed_path(pos, now, exit_price, exit_reason, down8(pnl))
                record_trade(now, "daytrader", pos["product"], "sell", pos["qty"], exit_price, n, f,
                             exit_reason, down8(pnl))
                events.append(f"SELL {pos['product']} {exit_reason} @ {exit_price} pnl {down8(pnl)}")
            else:
                still.append(pos)
        dt["positions"] = still

        # morning entries (9:30-10:30 AM ET, once per ET day). The BTC 20h SMA filter was
        # removed on 2026-12-16 (Nate: buy in the morning, sell at close).
        ny_now = datetime.fromtimestamp(now, NEW_YORK)
        today_et = ny_now.date().isoformat()
        signals = []
        checked_n = 0
        entries = []
        ranked = []
        entry_due = morning_entry_due(dt, now)
        if entry_due:
            held = {p["product"] for p in dt["positions"]}
            scored, unscored = [], []
            for u in st["universe"]:
                pid = u["product"]
                try:
                    candles = get_candles(pid, 900)
                except Exception as e:
                    errors.append(f"{pid}: {e}")
                    candles = []
                checked_n += 1
                mom = momentum_4h(candles) if candles and candles[-1]["t"] >= slot - 2 * 900 else None
                if mom is None:
                    unscored.append(pid)   # fallback: universe order = 24h USD volume rank
                else:
                    scored.append((mom, pid))
            scored.sort(key=lambda x: (-x[0], x[1]))
            ranked = [pid for _, pid in scored] + unscored
            mom_by = {pid: mom for mom, pid in scored}
            # Walk down the ranking until MAX_POS slots are filled, so a coin whose price
            # fetch fails (or that can't be sized) is replaced by the next-ranked coin.
            # 2026-12-17: the 4th pick was dropped and $250 sat idle because rounding made
            # its cost 0.00000001 above the cash left.
            candidates = [pid for pid in ranked if pid not in held]
            slots = max(0, MAX_POS - len(dt["positions"]))
            cash0 = D(dt["cash"])
            if slots > 0 and candidates and cash0 >= D("1") * slots:
                budget = cash0 / slots
                ci = 0
                while len(entries) < slots and ci < len(candidates):
                    pid = candidates[ci]
                    ci += 1
                    try:
                        price = cached_price(cache, pid)
                    except Exception as e:
                        errors.append(f"price {pid}: {e}")
                        continue
                    if price <= 0:
                        errors.append(f"price {pid}: bad price {price}")
                        continue
                    last_slot = len(entries) == slots - 1 or ci == len(candidates)
                    b = D(dt["cash"]) if last_slot else min(budget, D(dt["cash"]))
                    if b < D("1"):
                        break
                    q, n, f, cost = buy_with_budget(b, price)
                    if q <= 0 or cost > D(dt["cash"]):
                        errors.append(f"size {pid}: qty {q} cost {cost} cash {dt['cash']}")
                        continue
                    dt["cash"] = str(D(dt["cash"]) - cost)
                    dt["fees_paid"] = str(D(dt["fees_paid"]) + f)
                    mom = mom_by.get(pid)
                    dt["positions"].append({
                        "product": pid, "qty": str(q), "entry_price": str(price), "entry_ts": now,
                        "entry_utc": iso_utc(now), "stop": str(price * (1 - SL)),
                        "target": str(price * (1 + TP)), "cost": str(cost), "fee": str(f),
                        "checked_until": slot, "strategy": "morning_close",
                        "momentum_4h": None if mom is None else str(mom.quantize(D("0.0001"))),
                        "price_history": [[int(now), float(price), float(price), float(price), "b"]]})
                    held.add(pid)
                    record_trade(now, "daytrader", pid, "buy", q, price, n, f, "morning_entry")
                    entries.append(pid)
                    events.append(f"BUY {pid} @ {price} qty {q} cost {cost} (morning entry, 4h momentum {mom})")
            if entries:
                dt["last_entry_date_et"] = today_et
        signals = [{"product": pid, "ratio": D(0), "info": "morning rank"} for pid in ranked]
        # valuation
        dv = daytrader_equity(st, cache)
        bv = btc_value(st, cache)
        hv = hold_value(st, cache)
        update_dd(dt, dv)
        update_dd(st["btc"], bv)
        update_dd(st["hold"], hv)
        st["last_values"] = {"daytrader": str(dv), "btc": str(bv), "hold": str(hv), "utc": iso_utc(now)}

        hour = now // 3600 * 3600
        if st.get("last_history_hour") != hour and (now % 3600 < 900 or st.get("last_history_hour") is None):
            append_csv(HISTORY, HIST_COLS, {
                "timestamp_utc": iso_utc(now), "daytrader_value": str(money(dv)),
                "daytrader_cash": str(money(D(dt["cash"]))), "open_positions": len(dt["positions"]),
                "btc_value": str(money(bv)), "hold_value": str(money(hv))})
            st["last_history_hour"] = hour

        st["last_cycle_ts"] = now
        st["last_cycle_slot"] = slot
        save_state(st)
        res = {"slot": iso_utc(slot), "strategy": "morning_close",
               "ny_time": ny_now.strftime("%Y-%m-%d %H:%M ET"),
               "morning_entry_due": bool(entry_due),
               "last_entry_date_et": dt.get("last_entry_date_et"),
               "universe_checked": checked_n, "morning_ranked": ranked[:8], "entries": entries, "events": events,
               "errors": errors, "daytrader": str(money(dv)), "btc": str(money(bv)), "hold": str(money(hv)),
               "open_positions": len(dt["positions"])}
        if verbose:
            print(json.dumps(res, indent=2))
        return res


def daemon_pid():
    try:
        pid = int(open(PIDF).read().strip())
        os.kill(pid, 0)
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().decode(errors="ignore")
        if "daytrader" in cmd and "daemon" in cmd:
            return pid
    except Exception:
        pass
    return None


def cmd_daemon():
    old = daemon_pid()
    if old and old != os.getpid():
        print(f"daemon already running pid {old}")
        return 1
    with open(PIDF, "w") as f:
        f.write(str(os.getpid()))
    log(f"daemon start pid {os.getpid()}")
    while True:
        try:
            now = time.time()
            nxt = (int(now) // 900 + 1) * 900 + 30
            time.sleep(max(1, nxt - now))
            res = run_cycle(verbose=False)
            log("cycle " + json.dumps(res))
        except Exception as e:
            log(f"cycle error: {type(e).__name__}: {e}")
            time.sleep(30)


def cmd_status():
    pid = daemon_pid()
    st = load_state() if os.path.exists(STATE) else {}
    last = st.get("last_cycle_ts")
    print(f"daemon: {'alive pid ' + str(pid) if pid else 'dead'}")
    if last:
        print(f"last cycle: {iso_utc(last)} ({et(last)}), {(now_ts() - last) / 60:.1f} min ago")
    else:
        print("last cycle: never")
    return 0


def cmd_ensure():
    pid = daemon_pid()
    st = load_state()
    last = st.get("last_cycle_ts") or st.get("start_ts") or 0
    age = (now_ts() - last) / 60
    if pid and age <= 45:
        print("alive")
        return 0
    if pid:
        try:
            os.kill(pid, 15)
        except Exception:
            pass
        time.sleep(2)
    subprocess.Popen(
        f"setsid nohup {sys.executable} {os.path.abspath(__file__)} daemon >> {LOG} 2>&1 < /dev/null &",
        shell=True, cwd=DIR)
    time.sleep(2)
    print("restarted" + (f" pid {daemon_pid()}" if daemon_pid() else ""))
    return 0


def cmd_report(as_json=False):
    st = load_state()
    cache = {}
    dv = daytrader_equity(st, cache)
    bv = btc_value(st, cache)
    hv = hold_value(st, cache)
    start = D(st["start_value"])
    dt = st["daytrader"]
    yday = datetime.now(DETROIT).date() - timedelta(days=1)
    closed_y = []
    if os.path.exists(TRADES):
        with open(TRADES) as f:
            for r in csv.DictReader(f):
                if r["portfolio"] == "daytrader" and r["side"] == "sell":
                    t = datetime.strptime(r["timestamp_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    if t.astimezone(DETROIT).date() == yday:
                        closed_y.append(r)
    y_wins = sum(1 for r in closed_y if D(r["pnl_after_fees"] or "0") > 0)
    y_pnl = sum((D(r["pnl_after_fees"] or "0") for r in closed_y), D(0))
    n = dt["closed_trades"]
    wr = (D(dt["wins"]) / n * 100) if n else None
    fees_all = D(dt["fees_paid"]) + D(st["btc"]["fees_paid"]) + D(st["hold"]["fees_paid"])
    q2 = lambda x: str(D(x).quantize(D("0.01")))
    out = {
        "start_utc": st["start_utc"],
        "daytrader_value": str(money(dv)), "daytrader_pct": q2(pct(dv, start)),
        "btc_value": str(money(bv)), "btc_pct": q2(pct(bv, start)),
        "hold_value": str(money(hv)), "hold_pct": q2(pct(hv, start)),
        "open_positions": [p["product"] for p in dt["positions"]],
        "yesterday_detroit": str(yday), "closed_yesterday": len(closed_y), "wins_yesterday": y_wins,
        "pnl_yesterday": q2(y_pnl),
        "closed_trades": n, "wins": dt["wins"], "losses": dt["losses"],
        "win_rate_pct": None if wr is None else str(wr.quantize(D("0.1"))),
        "daytrader_fees": q2(dt["fees_paid"]),
        "total_fees_all_portfolios": q2(fees_all),
        "max_drawdown_pct": {k: q2(D(st[k]["max_drawdown"]) * 100) for k in ("daytrader", "btc", "hold")},
        "btc_filter_on": st.get("btc_filter", {}).get("on"),
        "daemon_alive": daemon_pid() is not None,
    }
    if as_json:
        print(json.dumps(out, indent=2))
        return 0
    print(f"daytrader ${out['daytrader_value']} (${out['daytrader_pct']}%), btc ${out['btc_value']} (${out['btc_pct']}%), "
          f"hold ${out['hold_value']} (${out['hold_pct']}%)")
    print(f"closed yesterday ({yday} ET): {len(closed_y)} trades, {y_wins} wins, pnl ${out['pnl_yesterday']}")
    print(f"win rate so far: {'n/a (no closed trades)' if wr is None else out['win_rate_pct'] + '%'} ({dt['wins']}/{n}); "
          f"open: {', '.join(out['open_positions']) or 'none'}")
    print(f"fees paid: daytrader ${out['daytrader_fees']}, all portfolios ${out['total_fees_all_portfolios']}")
    m = out["max_drawdown_pct"]
    print(f"max drawdown: daytrader {m['daytrader']}%, btc {m['btc']}%, hold {m['hold']}%")
    return 0


def cmd_selftest():
    pos = {"entry_ts": 1800, "stop": "98.5", "target": "103"}
    r = check_exit_candles(pos, [{"t": 1800, "low": D("98"), "high": D("104")}])
    assert r == ("stop_loss", D("98.5")), r
    assert check_exit_candles(pos, [{"t": 2700, "low": D("99"), "high": D("103.5")}]) == ("take_profit", D("103"))
    assert check_exit_candles(pos, [{"t": 2700, "low": D("98.4"), "high": D("102")}]) == ("stop_loss", D("98.5"))
    assert check_exit_candles(pos, [{"t": 2700, "low": D("99"), "high": D("102")}]) is None
    assert check_exit_candles(pos, [{"t": 900, "low": D("90"), "high": D("90")}]) is None
    assert check_exit_candles(pos, [{"t": 1800 + MAX_HOLD, "low": D("90"), "high": D("90")}]) is None
    r = check_exit_candles(pos, [{"t": 3600, "low": D("98"), "high": D("99")},
                                 {"t": 2700, "low": D("99"), "high": D("104")}])
    assert r[0] == "take_profit", r
    q, n, f, cost = buy_with_budget(D("200"), D("3"))
    assert cost <= D("200") and q * 3 <= n and f >= n * FEE
    base = [{"t": i * 900, "high": D(10), "low": D(9), "close": D("9.5"), "volume": D(100)} for i in range(16)]
    ok, ratio, _, _ = evaluate_signal(base + [{"t": 16 * 900, "high": D(11), "low": D(9), "close": D("10.5"), "volume": D(150)}])
    assert ok and ratio == D("1.5")
    ok, _, _, _ = evaluate_signal(base + [{"t": 16 * 900, "high": D(11), "low": D(9), "close": D("10.5"), "volume": D(149)}])
    assert not ok
    ok, _, _, _ = evaluate_signal(base + [{"t": 16 * 900, "high": D(11), "low": D(9), "close": D("10"), "volume": D(500)}])
    assert not ok
    ny = lambda *a: int(datetime(*a, tzinfo=NEW_YORK).timestamp())
    assert not in_morning_window(ny(2026, 12, 17, 9, 29))
    assert in_morning_window(ny(2026, 12, 17, 9, 30))
    assert in_morning_window(ny(2026, 12, 17, 10, 29))
    assert not in_morning_window(ny(2026, 12, 17, 10, 30))
    assert in_morning_window(ny(2027, 3, 15, 9, 30))      # after DST starts
    assert not in_morning_window(ny(2027, 3, 15, 8, 30))
    assert morning_entry_due({}, ny(2026, 12, 17, 9, 30))
    assert not morning_entry_due({"last_entry_date_et": "2026-12-17"}, ny(2026, 12, 17, 9, 45))
    assert morning_entry_due({"last_entry_date_et": "2026-12-17"}, ny(2026, 12, 18, 9, 30))
    assert not morning_entry_due({}, ny(2026, 12, 17, 12, 0))
    assert not is_market_closed(ny(2026, 12, 17, 9, 30))
    assert not is_market_closed(ny(2026, 12, 17, 15, 59))
    assert is_market_closed(ny(2026, 12, 17, 16, 0))
    assert is_market_closed(ny(2026, 12, 17, 20, 0))
    assert is_market_closed(ny(2026, 12, 18, 8, 0))
    assert is_market_closed(ny(2027, 3, 15, 16, 0))
    mc = [{"t": i * 900, "close": D(100 + i)} for i in range(20)]
    assert momentum_4h(mc) == D(119) / D(103) - 1
    assert momentum_4h(mc[:10]) is None
    for budget_s, price_s in [("250", "0.04167"), ("249.99999999", "0.1035"), ("249.99999999", "0.10"),
                              ("333.33333333", "0.04167"), ("100", "0.2162")]:
        q, n, f, cost = buy_with_budget(D(budget_s), D(price_s))
        assert cost <= D(budget_s) and q > 0, (budget_s, price_s, cost)
    assert SL == D("0.025") and TP == D("0.15")
    print("selftest ok: morning window 9:30-10:30 ET, once-per-day guard, 4:00 PM ET close, DST; "
          " stop+target same candle -> stop_loss at stop; target only -> take_profit; stop only -> stop; "
          "pre-entry and post-24h candles ignored; earlier target before later stop -> take_profit; "
          "buy cost <= budget, fee rounded up; breakout+1.5x volume signal logic ok")
    return 0


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        return 1
    cmd = a[0]
    if cmd == "init":
        return cmd_init("--force" in a)
    if cmd == "cycle":
        run_cycle()
        return 0
    if cmd == "daemon":
        return cmd_daemon()
    if cmd == "status":
        return cmd_status()
    if cmd == "report":
        return cmd_report("--json" in a)
    if cmd == "ensure":
        return cmd_ensure()
    if cmd == "selftest":
        return cmd_selftest()
    print("unknown command", cmd)
    return 1


if __name__ == "__main__":
    sys.exit(main())
