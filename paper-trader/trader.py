#!/usr/bin/env python3
"""FAKE-money paper trader for Solana memecoins. Public read-only APIs only.
No wallets, no keys, no signing, no real trades.

Strategy "dip_bounce_v2" (Nate approved 2026-12-28; 24h rebuy cooldown approved 2026-12-29): surviving-coin dip-bounce.
  Coins:  Solana memecoin pools 1-60 days old, market cap 250k-20M USD, liquidity >= 50k USD,
          found on GeckoTerminal's free trending + top-volume pool lists. Scam checks kept
          (RugCheck danger/rugged, mint/freeze authority, LP not locked, top-10 holders).
  Buy:    using completed GeckoTerminal hourly candles: within the 12 candles before the
          last completed one, price fell 35%+ below the 72-hour high, then the last
          completed candle closed green and above the previous candle's high (and still
          under 90% of the 72h high, i.e. not already recovered). Fake buy at the live
          DexScreener price + 2%.
  Sell:   -20% vs entry (before +30% is reached). Once up 30% vs entry, sell if price falls
          30% from its peak. Sell after 7 days regardless. Fake sell at price - 2%.
          Liquidity vanishing or price data stopping = total loss (rug).
  Size:   3 USD fake per trade, at most 3 open; no buy when cash is under 3 USD.
  Rebuy:  after any sell (including a rug), do not buy the same mint again for 24 hours.
On the first cycle of this strategy the previous run is archived to archive/run-<ET stamp>/
and the bankroll resets to a fresh 40 USD once (marker: state["strategy"]).
"""
import csv, json, os, shutil, sys, time, signal, traceback, urllib.request, urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state.json")
CSV = os.path.join(BASE, "trades.csv")
LOG = os.path.join(BASE, "trader.log")
PID = os.path.join(BASE, "trader.pid")
ARCHIVE = os.path.join(BASE, "archive")
ET = ZoneInfo("America/Detroit")

STRATEGY = "dip_bounce_v2"
REBUY_COOLDOWN_S = 24 * 3600   # seconds after any sell before the same mint can be bought again
START_BANKROLL = 40.0
MAX_TRADE = 3.0           # 3 USD fake per trade
MAX_OPEN = 3
MAX_BUYS_PER_CYCLE = 3
SLIP = 0.02               # 2% cost each way
# Exits (replace the old +60% / -30% / 6h). No fixed take-profit in this strategy.
SL = -0.20                # -20% vs effective entry, while the trail is not armed
TRAIL_ARM = 0.30          # trail arms once peak >= entry * 1.30
TRAIL = 0.30              # then sell if price <= peak * 0.70
MAX_HOLD_S = 7 * 86400    # 7 days
CYCLE_S = 300
# Coin filters
MIN_AGE_D = 1.0
MAX_AGE_D = 60.0
MIN_MCAP = 250_000.0
MAX_MCAP = 20_000_000.0
MIN_LIQ = 50_000.0
TOP10_MAX = 55.0
MIN_LP_LOCKED = 90.0
# Entry signal
DIP = 0.35                # low in the window must be <= 72h high * (1 - DIP)
DIP_LOOKBACK_H = 72
LOW_WINDOW = 12           # candles before the signal candle searched for the dip low
MAX_FRAC_OF_HIGH = 0.90   # signal close (and live price) must still be under 90% of the 72h high
MIN_CANDLES = 24
CANDLE_SETTLE_S = 90      # wait this long after the hour before trusting the last candle
# Rug handling
RUG_LIQ = 100.0
MISS_CHECKS = 3
MISS_SECS = 30 * 60
# GeckoTerminal free API: ~30 calls/min. Stay well under it.
GT = "https://api.geckoterminal.com/api/v2"
GT_LISTS = [
    GT + "/networks/solana/trending_pools?page=1",
    GT + "/networks/solana/trending_pools?page=2",
    GT + "/networks/solana/pools?page=1&sort=h24_volume_usd_desc",
    GT + "/networks/solana/pools?page=2&sort=h24_volume_usd_desc",
    GT + "/networks/solana/trending_pools?page=1&duration=1h",
    GT + "/networks/solana/trending_pools?page=1&duration=6h",
    GT + "/networks/solana/pools?page=1&sort=h24_tx_count_desc",
]
GT_MIN_GAP_S = 6.0         # about 10 calls/min max (GitHub runners share IPs, so stay far under the limit)
GT_MAX_CALLS_PER_CYCLE = 14
GT_429_WAIT_S = 15         # on a 429: wait once, retry once, then stop GeckoTerminal calls for this cycle
DISCOVERY_EVERY_S = 900    # refresh the pool lists every 15 min; candle checks use the cached list in between
CYCLE_BUDGET_S = 200      # stop starting new candle fetches after this many seconds
EXCLUDE_BASES = {
    "So11111111111111111111111111111111111111112",   # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}
PRICE_HISTORY_MAX = 600
UA = "paper-trader/2.0 (fake-money research; read-only)"

CSV_COLS = ["timestamp","event","token_symbol","mint","pair_address","price_usd","amount_usd",
            "qty","pnl_usd","pnl_pct","reason","cash_after","scanned_total","skipped_total"]

_stop = False
_gt = {"last": 0.0, "calls": 0, "blocked": False}

def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def log(msg):
    with open(LOG, "a") as f:
        f.write(f"{now_iso()} {msg}\n")

def http_json(url, timeout=25, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and i < retries - 1:
                wait = 2 ** (i + 1)
                ra = e.headers.get("Retry-After") if e.headers else None
                try:
                    if ra: wait = min(30, max(wait, float(ra)))
                except ValueError:
                    pass
                time.sleep(wait)
                continue
            raise
        except Exception as e:
            last = e
            if i < retries - 1:
                time.sleep(2 ** (i + 1))
    raise last

def gt_json(url):
    """Throttled GeckoTerminal call. Raises RuntimeError('gt_budget') when this cycle's budget is used."""
    if _gt["blocked"] or _gt["calls"] >= GT_MAX_CALLS_PER_CYCLE:
        raise RuntimeError("gt_budget")
    wait = _gt["last"] + GT_MIN_GAP_S - time.time()
    if wait > 0: time.sleep(wait)
    for attempt in (1, 2):
        _gt["calls"] += 1
        try:
            return http_json(url, timeout=20, retries=1)
        except urllib.error.HTTPError as e:
            if e.code != 429:
                raise
            if attempt == 1 and _gt["calls"] < GT_MAX_CALLS_PER_CYCLE:
                time.sleep(GT_429_WAIT_S)
                continue
            _gt["blocked"] = True   # still rate limited: no more GeckoTerminal calls this cycle
            log(f"geckoterminal 429 on {url}; pausing GeckoTerminal until next cycle")
            raise
        finally:
            _gt["last"] = time.time()

def fnum(x):
    try:
        if x is None: return None
        return float(x)
    except (TypeError, ValueError):
        return None

# ---------------- state ----------------
def new_state():
    return {
        "strategy": STRATEGY,
        "start_time": now_iso(),
        "start_bankroll": START_BANKROLL,
        "cash": START_BANKROLL,
        "open_positions": [],
        "closed_trades": [],
        "rebuy_cooldowns": {}, # mint -> unix time of its last sell
        "evals": {},           # pool -> hour bucket (unix) of the last completed evaluation
        "coins_seen": {},      # mint -> first time seen in discovery
        "counters": {"cycles": 0, "scanned": 0, "skipped": 0, "skip_reasons": {},
                     "passed_not_bought": 0, "buys": 0, "sells": 0, "rugs": 0, "wins": 0,
                     "signals": 0, "gt_calls": 0},
        "last_cycle": None,
    }

def load_state():
    if os.path.exists(STATE):
        with open(STATE) as f:
            s = json.load(f)
        if s.get("strategy") == STRATEGY:
            d = new_state()
            for k, v in d.items():
                s.setdefault(k, v)
            for k, v in d["counters"].items():
                s["counters"].setdefault(k, v)
        return s
    return None

def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, STATE)

def csv_row(**kw):
    new = not os.path.exists(CSV) or os.path.getsize(CSV) == 0
    with open(CSV, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLS)
        if new: w.writeheader()
        row = {c: "" for c in CSV_COLS}
        row["timestamp"] = now_iso()
        for k, v in kw.items():
            if v is None: continue
            row[k] = repr(v) if isinstance(v, float) else v
        w.writerow(row)

def record_price(pos, t, price, kind="c"):
    """Price path [unix_ts, market_price, kind]: b=buy, c=check, r=rug/dead exit, x=time exit on stale price."""
    try:
        ph = pos.setdefault("price_history", [])
        ph.append([int(t), float(price or 0.0), kind])
        if len(ph) > PRICE_HISTORY_MAX:
            del ph[1:len(ph) - PRICE_HISTORY_MAX + 1]   # keep the entry point
    except Exception:
        pass

def bump(s, cyc, r):
    sr = s["counters"]["skip_reasons"]
    sr[r] = sr.get(r, 0) + 1
    cyc["reasons"][r] = cyc["reasons"].get(r, 0) + 1

# ---------------- one-time archive + fresh 40 USD for a new strategy ----------------
def _unique_dir(path):
    p, n = path, 2
    while os.path.exists(p):
        p = f"{path}-{n}"; n += 1
    return p

def start_strategy_run():
    """Archive the previous run (state.json, trades.csv, trader.log) once and start a fresh 40 USD run."""
    old = None
    if os.path.exists(STATE):
        try:
            with open(STATE) as f:
                old = json.load(f)
        except Exception:
            old = None
    moved, note = [], ""
    if any(os.path.exists(p) for p in (STATE, CSV, LOG)):
        dest = _unique_dir(os.path.join(ARCHIVE, "run-" + datetime.now(ET).strftime("%Y-%m-%d-%H%M")))
        os.makedirs(dest)
        for p in (STATE, CSV, LOG):
            if os.path.exists(p):
                shutil.move(p, os.path.join(dest, os.path.basename(p)))
                moved.append(os.path.basename(p))
        rel = os.path.relpath(dest, BASE)
        if old:
            opens = old.get("open_positions") or []
            held = sum((fnum(p.get("qty")) or 0) * (fnum(p.get("last_price")) or 0) for p in opens)
            note = (f" previous run (strategy {old.get('strategy', 'old buy-new-coins')}, started {old.get('start_time')}) "
                    f"archived to paper-trader/{rel}: cash={old.get('cash')!r} open={len(opens)} "
                    f"open_value_at_last_price={held!r} equity={(fnum(old.get('cash')) or 0) + held!r} "
                    f"sells={(old.get('counters') or {}).get('sells')} wins={(old.get('counters') or {}).get('wins')}; "
                    f"open positions dropped by the reset: "
                    + ", ".join(f"{p.get('symbol')}={(fnum(p.get('qty')) or 0) * (fnum(p.get('last_price')) or 0)!r}" for p in opens))
        else:
            note = f" previous files archived to paper-trader/{rel}"
    s = new_state()
    save_state(s)
    log(f"NEW RUN strategy={STRATEGY} fresh bankroll {START_BANKROLL:.2f} USD (Nate approved 2026-12-29).{note} moved={moved}")
    csv_row(event="reset", reason=f"new_run strategy={STRATEGY} start_bankroll={START_BANKROLL}", cash_after=s["cash"],
            scanned_total=0, skipped_total=0)
    return s

# ---------------- discovery (GeckoTerminal) ----------------
def _tid(rel, key):
    try:
        return str(rel[key]["data"]["id"]).split("_", 1)[1]
    except Exception:
        return None

def parse_pools(payload):
    out = []
    for p in (payload or {}).get("data") or []:
        a = p.get("attributes") or {}
        rel = p.get("relationships") or {}
        out.append({
            "pool": a.get("address"), "name": a.get("name"),
            "base": _tid(rel, "base_token"), "quote": _tid(rel, "quote_token"),
            "created": a.get("pool_created_at"),
            "mcap": fnum(a.get("market_cap_usd")) or fnum(a.get("fdv_usd")),
            "liq": fnum(a.get("reserve_in_usd")),
            "price": fnum(a.get("base_token_price_usd")),
        })
    return out

def discover(s=None):
    """Returns (pools deduped by base token keeping the deepest pool, number of lists that loaded).
    With a state, the lists are refreshed at most every DISCOVERY_EVERY_S and cached in state["pool_cache"]."""
    cache = (s or {}).get("pool_cache") or {}
    if s is not None and cache.get("pools") and time.time() - float(cache.get("ts") or 0) < DISCOVERY_EVERY_S:
        return cache["pools"], -1
    by_base, ok = {}, 0
    if s is not None:
        for p in cache.get("pools") or []:     # keep last known pools if some lists fail now
            by_base[p["base"]] = p
    for url in GT_LISTS:
        try:
            pools = parse_pools(gt_json(url))
            ok += 1
        except Exception as e:
            log(f"discovery error {url}: {e!r}")
            continue
        for p in pools:
            if not p["pool"] or not p["base"]:
                continue
            cur = by_base.get(p["base"])
            if cur is None or (p["liq"] or 0) > (cur["liq"] or 0):
                by_base[p["base"]] = p
    pools = sorted(by_base.values(), key=lambda p: -(p["liq"] or 0))
    if s is not None and ok > 0:
        if ok == len(GT_LISTS) or not cache.get("pools"):
            s["pool_cache"] = {"ts": time.time(), "pools": pools}
        else:   # partial refresh: keep it, but try a full refresh again next cycle
            s["pool_cache"] = {"ts": float(cache.get("ts") or 0), "pools": pools}
    return pools, ok

def age_days(created_iso, now):
    try:
        t = datetime.fromisoformat(str(created_iso).replace("Z", "+00:00")).timestamp()
        return (now - t) / 86400
    except Exception:
        return None

def prefilter(p, now):
    r = []
    if p["base"] in EXCLUDE_BASES:
        r.append("not_memecoin")
        return r
    a = age_days(p["created"], now)
    if a is None: r.append("no_created_time")
    elif a < MIN_AGE_D: r.append("age_under_1d")
    elif a > MAX_AGE_D: r.append("age_over_60d")
    if p["mcap"] is None: r.append("no_market_cap")
    elif p["mcap"] < MIN_MCAP: r.append("mcap_under_250k")
    elif p["mcap"] > MAX_MCAP: r.append("mcap_over_20m")
    if p["liq"] is None or p["liq"] < MIN_LIQ: r.append("liquidity_under_50k")
    return r

# ---------------- entry signal (completed hourly candles) ----------------
def fetch_candles(pool):
    d = gt_json(f"{GT}/networks/solana/pools/{pool}/ohlcv/hour?aggregate=1&limit=100&currency=usd")
    rows = ((d or {}).get("data") or {}).get("attributes", {}).get("ohlcv_list") or []
    out = []
    for x in rows:
        try:
            out.append([int(x[0]), float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5] or 0)])
        except Exception:
            continue
    return sorted(out, key=lambda c: c[0])

def dip_bounce_signal(candles, now):
    """candles: [ts, o, h, l, c, v] ascending. Uses only candles that finished before the current hour.
    Returns (ok, reason, details)."""
    hour = int(now // 3600) * 3600
    done = [c for c in candles if c[0] + 3600 <= hour]
    if len(done) < MIN_CANDLES:
        return False, "under_24_hourly_candles", {}
    last, prev = done[-1], done[-2]
    if last[0] != hour - 3600:
        return False, "no_candle_last_hour", {}
    window = [c for c in done if c[0] > last[0] - DIP_LOOKBACK_H * 3600]   # 72 candles up to and incl. last
    hh = max(c[2] for c in window)
    before = done[-1 - LOW_WINDOW:-1]
    low = min(c[3] for c in before)
    det = {"high_72h": hh, "low_12h": low, "dip_pct": (1 - low / hh) * 100 if hh > 0 else None,
           "signal_open": last[1], "signal_close": last[4], "prev_high": prev[2], "signal_candle": last[0]}
    if hh <= 0:
        return False, "bad_candles", det
    if low > hh * (1 - DIP):
        return False, "no_35pct_dip", det
    if not (last[4] > last[1] and last[4] > prev[2]):
        return False, "no_green_bounce", det
    if last[4] >= hh * MAX_FRAC_OF_HIGH:
        return False, "already_recovered", det
    return True, "dip_bounce", det

# ---------------- dexscreener + rugcheck ----------------
def fetch_pair(pair_addr):
    """Returns ('ok', pair) / ('missing', None) / ('error', None)."""
    try:
        d = http_json(f"https://api.dexscreener.com/latest/dex/pairs/solana/{pair_addr}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return "missing", None
        return "error", None
    except Exception:
        return "error", None
    pairs = d.get("pairs") if isinstance(d, dict) else None
    if not pairs and isinstance(d, dict) and d.get("pair"):
        pairs = [d["pair"]]
    if not pairs:
        return "missing", None
    for p in pairs:
        if p.get("pairAddress") == pair_addr:
            return "ok", p
    return "ok", pairs[0]

def rugcheck(mint):
    d = http_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=30, retries=3)
    if not isinstance(d, dict) or "mint" not in d:
        raise RuntimeError(f"unexpected rugcheck payload: {str(d)[:120]}")
    return d

POOL_TYPES = {"AMM", "CLOB"}

def top10_pct(rc):
    ka = rc.get("knownAccounts") or {}
    holders = []
    for h in rc.get("topHolders") or []:
        t_owner = (ka.get(h.get("owner")) or {}).get("type")
        t_addr = (ka.get(h.get("address")) or {}).get("type")
        if t_owner in POOL_TYPES or t_addr in POOL_TYPES:
            continue
        holders.append(fnum(h.get("pct")) or 0.0)
    holders.sort(reverse=True)
    return sum(holders[:10]), len(rc.get("topHolders") or [])

def lp_locked_for_pair(rc, pair_addr):
    markets = rc.get("markets") or []
    for m in markets:
        if m.get("pubkey") == pair_addr:
            return fnum((m.get("lp") or {}).get("lpLockedPct")), m.get("marketType")
    if markets:
        def lq(m):
            lp = m.get("lp") or {}
            return (fnum(lp.get("baseUSD")) or 0) + (fnum(lp.get("quoteUSD")) or 0)
        m = max(markets, key=lq)
        return fnum((m.get("lp") or {}).get("lpLockedPct")), m.get("marketType")
    return None, None

def scam_check(mint, pair_addr):
    """Returns (reasons, details). Empty reasons = passes."""
    reasons, det = [], {}
    try:
        rc = rugcheck(mint)
    except Exception as e:
        log(f"rugcheck unavailable for {mint}: {e!r}")
        return ["rugcheck_unavailable"], det
    if rc.get("mintAuthority"): reasons.append("mint_authority")
    if rc.get("freezeAuthority"): reasons.append("freeze_authority")
    t10, nh = top10_pct(rc)
    det["top10_ex_pools"] = t10
    if nh == 0: reasons.append("no_holder_data")
    elif t10 > TOP10_MAX: reasons.append("top10_over_55")
    lp, mtype = lp_locked_for_pair(rc, pair_addr)
    det["lp_locked_pct"] = lp; det["market_type"] = mtype
    if lp is None: reasons.append("lp_lock_unknown")
    elif lp < MIN_LP_LOCKED: reasons.append("lp_not_locked")
    danger = [r.get("name") for r in (rc.get("risks") or []) if str(r.get("level", "")).lower() == "danger"]
    if danger:
        reasons.append("rugcheck_danger"); det["danger"] = danger
    if rc.get("rugged"): reasons.append("rugcheck_rugged_flag")
    return reasons, det

# ---------------- trading ----------------
def prune_rebuy_cooldowns(s):
    cd = s.setdefault("rebuy_cooldowns", {})
    t = time.time()
    for mint in [m for m, sold_at in cd.items() if t - float(sold_at) >= REBUY_COOLDOWN_S]:
        del cd[mint]

def sold_recently(s, mint):
    cd = s.get("rebuy_cooldowns") or {}
    return mint in cd and time.time() - float(cd[mint]) < REBUY_COOLDOWN_S

def buy(s, mint, det):
    if s["cash"] < MAX_TRADE:
        return False
    amount = MAX_TRADE
    entry = det["price"] * (1 + SLIP)
    qty = amount / entry
    s["cash"] -= amount
    t = time.time()
    pos = {"mint": mint, "symbol": det.get("symbol"), "pair": det["pair"],
           "buy_time": now_iso(), "buy_epoch": t,
           "market_price_at_buy": det["price"], "entry_price": entry,
           "amount_usd": amount, "qty": qty, "last_price": det["price"], "peak_price": det["price"],
           "trail_armed": False, "last_liq": det.get("liq"), "last_seen_epoch": t, "miss_count": 0,
           "details": {k: det.get(k) for k in ("age_d", "mcap", "liq", "high_72h", "low_12h", "dip_pct",
                                               "signal_close", "prev_high", "signal_candle",
                                               "top10_ex_pools", "lp_locked_pct", "market_type")}}
    record_price(pos, t, det["price"], "b")
    s["open_positions"].append(pos)
    s["counters"]["buys"] += 1
    csv_row(event="buy", token_symbol=pos["symbol"], mint=mint, pair_address=pos["pair"],
            price_usd=entry, amount_usd=amount, qty=qty,
            reason=f"dip_bounce market_price={det['price']!r} dip_pct={det.get('dip_pct')!r}",
            cash_after=s["cash"], scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    log(f"BUY {pos['symbol']} {mint} amount={amount!r} entry={entry!r} market={det['price']!r} det={pos['details']}")
    return True

def close(s, pos, proceeds, exit_price, reason, rug=False):
    pnl = proceeds - pos["amount_usd"]
    pnl_pct = pnl / pos["amount_usd"] * 100 if pos["amount_usd"] else 0.0
    s["cash"] += proceeds
    s["open_positions"].remove(pos)
    rec = dict(pos)
    rec.update(sell_time=now_iso(), exit_price=exit_price, proceeds_usd=proceeds,
               pnl_usd=pnl, pnl_pct=pnl_pct, exit_reason=reason, rug=rug)
    s["closed_trades"].append(rec)
    s.setdefault("rebuy_cooldowns", {})[pos["mint"]] = time.time()
    s["counters"]["sells"] += 1
    if rug: s["counters"]["rugs"] += 1
    if pnl > 0: s["counters"]["wins"] += 1
    csv_row(event="rug" if rug else "sell", token_symbol=pos["symbol"], mint=pos["mint"],
            pair_address=pos["pair"], price_usd=exit_price, amount_usd=proceeds, qty=pos["qty"],
            pnl_usd=pnl, pnl_pct=pnl_pct, reason=reason, cash_after=s["cash"],
            scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    log(f"{'RUG' if rug else 'SELL'} {pos['symbol']} {pos['mint']} reason={reason} exit={exit_price!r} proceeds={proceeds!r} pnl={pnl!r}")

def exit_reason(pos, price, t):
    """Updates the peak, then returns an exit reason or None."""
    pos["peak_price"] = max(fnum(pos.get("peak_price")) or 0.0, price)
    if pos["peak_price"] >= pos["entry_price"] * (1 + TRAIL_ARM) * (1 - 1e-9):
        pos["trail_armed"] = True
    chg = price / pos["entry_price"] - 1
    if pos.get("trail_armed"):
        if price <= pos["peak_price"] * (1 - TRAIL) * (1 + 1e-9):
            return "trail_stop_30pct_from_peak"
    elif chg <= SL + 1e-9:
        return "stop_loss_20pct"
    if t - pos["buy_epoch"] >= MAX_HOLD_S:
        return "time_exit_7d"
    return None

def check_positions(s):
    for pos in list(s["open_positions"]):
        status, p = fetch_pair(pos["pair"])
        t = time.time()
        price = fnum(p.get("priceUsd")) if p else None
        if status == "error":
            log(f"position check api error {pos['symbol']} {pos['pair']}")
        elif status == "missing" or price is None or price <= 0:
            pos["miss_count"] = pos.get("miss_count", 0) + 1
            gone = t - pos.get("last_seen_epoch", pos["buy_epoch"])
            if pos["miss_count"] >= MISS_CHECKS or gone >= MISS_SECS:
                record_price(pos, t, 0.0, "r")
                close(s, pos, 0.0, 0.0, f"price_data_missing({pos['miss_count']} checks,{int(gone/60)}min)", rug=True)
                continue
        else:
            pos["miss_count"] = 0
            pos["last_seen_epoch"] = t
            pos["last_price"] = price
            liq = fnum((p.get("liquidity") or {}).get("usd"))
            pos["last_liq"] = liq
            if liq is None or liq < RUG_LIQ:
                record_price(pos, t, price, "r")
                close(s, pos, 0.0, price, f"liquidity_gone({liq!r})", rug=True)
                continue
            record_price(pos, t, price, "c")
            reason = exit_reason(pos, price, t)
            if reason:
                close(s, pos, pos["qty"] * price * (1 - SLIP), price, reason)
                continue
        # 7-day exit also applies when this check failed but the coin is not declared dead
        if pos in s["open_positions"] and t - pos["buy_epoch"] >= MAX_HOLD_S and pos.get("miss_count", 0) == 0:
            price = pos["last_price"]
            record_price(pos, t, price, "x")
            close(s, pos, pos["qty"] * price * (1 - SLIP), price, "time_exit_7d")
        time.sleep(0.4)
    save_state(s)

# ---------------- scan ----------------
def scan(s, t_start):
    c = s["counters"]
    cyc = {"discovered": 0, "evaluated": 0, "scanned": 0, "skipped": 0, "signals": 0, "buys": 0,
           "deferred": 0, "reasons": {}}
    now = time.time()
    hour = int(now // 3600) * 3600
    if now - hour < CANDLE_SETTLE_S:
        cyc["reasons"]["waiting_for_hour_candle"] = 1
        return cyc
    pools, ok = discover(s)
    cyc["lists_loaded"] = ok
    if ok == 0 and not pools:
        csv_row(event="scan", reason="discovery_failed_all_sources", cash_after=s["cash"],
                scanned_total=c["scanned"], skipped_total=c["skipped"])
        return cyc
    cyc["discovered"] = len(pools)
    evals = s["evals"]
    for k in [k for k, v in evals.items() if v < hour - 3 * 3600]:
        evals.pop(k, None)
    cooldown_skips = s.setdefault("rebuy_cooldown_skips", {})
    for pool in list(cooldown_skips):
        if not sold_recently(s, cooldown_skips[pool]) or evals.get(pool) != hour:
            # An expired cooldown frees this hour's candle for a normal check.
            if not sold_recently(s, cooldown_skips[pool]) and evals.get(pool) == hour:
                evals.pop(pool, None)
            del cooldown_skips[pool]
    for p in pools:
        s["coins_seen"].setdefault(p["base"], now_iso())
        if evals.get(p["pool"]) == hour:
            continue                      # already checked against this hour's candle
        if any(o["mint"] == p["base"] for o in s["open_positions"]):
            evals[p["pool"]] = hour
            continue
        if sold_recently(s, p["base"]):
            c["scanned"] += 1; cyc["scanned"] += 1; c["skipped"] += 1; cyc["skipped"] += 1
            bump(s, cyc, "sold_recently_24h")
            evals[p["pool"]] = hour
            cooldown_skips[p["pool"]] = p["base"]
            continue
        reasons = prefilter(p, time.time())
        if reasons:
            c["scanned"] += 1; cyc["scanned"] += 1; c["skipped"] += 1; cyc["skipped"] += 1
            for r in reasons: bump(s, cyc, r)
            evals[p["pool"]] = hour
            continue
        if _gt["blocked"] or _gt["calls"] >= GT_MAX_CALLS_PER_CYCLE or time.time() - t_start > CYCLE_BUDGET_S:
            cyc["deferred"] += 1          # try again next cycle (same hour candle)
            continue
        try:
            candles = fetch_candles(p["pool"])
        except Exception as e:
            log(f"candles error {p['name']} {p['pool']}: {e!r}")
            cyc["deferred"] += 1
            continue
        cyc["evaluated"] += 1
        sig, why, det = dip_bounce_signal(candles, time.time())
        det.update(symbol=(p["name"] or "").split(" / ")[0], pair=p["pool"], age_d=age_days(p["created"], time.time()),
                   mcap=p["mcap"], liq=p["liq"])
        evals[p["pool"]] = hour
        c["scanned"] += 1; cyc["scanned"] += 1
        if not sig:
            c["skipped"] += 1; cyc["skipped"] += 1; bump(s, cyc, why)
            continue
        c["signals"] += 1; cyc["signals"] += 1
        # live price + liquidity from DexScreener (also proves positions can be tracked there)
        reasons = []
        status, dp = fetch_pair(p["pool"])
        price = fnum(dp.get("priceUsd")) if dp else None
        dliq = fnum((dp.get("liquidity") or {}).get("usd")) if dp else None
        if status != "ok" or price is None or price <= 0:
            reasons.append("no_live_price")
        else:
            det["price"], det["liq"] = price, dliq
            if dliq is None or dliq < MIN_LIQ: reasons.append("liquidity_under_50k")
            if price >= det["high_72h"] * MAX_FRAC_OF_HIGH: reasons.append("already_recovered_live")
        if not reasons:
            time.sleep(0.6)
            r2, d2 = scam_check(p["base"], p["pool"])
            reasons += r2; det.update(d2)
        if reasons:
            c["skipped"] += 1; cyc["skipped"] += 1
            for r in reasons: bump(s, cyc, r)
            csv_row(event="skip", token_symbol=det.get("symbol"), mint=p["base"], pair_address=p["pool"],
                    price_usd=det.get("price"), reason="signal_but_" + "|".join(reasons), cash_after=s["cash"],
                    scanned_total=c["scanned"], skipped_total=c["skipped"])
            log(f"SIGNAL SKIPPED {det.get('symbol')} {p['base']} reasons={reasons} det={det}")
            continue
        if sold_recently(s, p["base"]):
            c["skipped"] += 1; cyc["skipped"] += 1
            bump(s, cyc, "sold_recently_24h")
            cooldown_skips[p["pool"]] = p["base"]
            save_state(s)
            continue
        if len(s["open_positions"]) >= MAX_OPEN: res = "passed_max_open_positions"
        elif cyc["buys"] >= MAX_BUYS_PER_CYCLE: res = "passed_cycle_buy_cap"
        elif s["cash"] < MAX_TRADE: res = "passed_cash_under_3"
        else:
            buy(s, p["base"], det); cyc["buys"] += 1; res = "bought"
        if res != "bought":
            c["passed_not_bought"] += 1
            csv_row(event="pass_no_buy", token_symbol=det.get("symbol"), mint=p["base"], pair_address=p["pool"],
                    price_usd=det.get("price"), reason=res, cash_after=s["cash"],
                    scanned_total=c["scanned"], skipped_total=c["skipped"])
        save_state(s)
    return cyc

def cycle(s):
    t0 = time.time()
    _gt.update(calls=0, blocked=False)
    prune_rebuy_cooldowns(s)
    s["counters"]["cycles"] += 1
    try:
        check_positions(s)
    except Exception:
        log("check_positions crashed: " + traceback.format_exc().replace("\n", " | "))
    cyc = {"discovered": 0, "evaluated": 0, "scanned": 0, "skipped": 0, "signals": 0, "buys": 0, "deferred": 0, "reasons": {}}
    try:
        cyc = scan(s, t0)
    except Exception:
        log("scan crashed: " + traceback.format_exc().replace("\n", " | "))
    prune_rebuy_cooldowns(s)
    s["counters"]["gt_calls"] += _gt["calls"]
    s["last_cycle"] = now_iso()
    held = sum(p["qty"] * (fnum(p.get("last_price")) or 0) for p in s["open_positions"])
    csv_row(event="scan_cycle", cash_after=s["cash"],
            reason=(f"cycle={s['counters']['cycles']} strategy={STRATEGY} discovered={cyc['discovered']} "
                    f"evaluated={cyc['evaluated']} scanned={cyc['scanned']} skipped={cyc['skipped']} "
                    f"signals={cyc['signals']} buys={cyc['buys']} deferred={cyc['deferred']} gt_calls={_gt['calls']} "
                    f"reasons={json.dumps(cyc['reasons'], sort_keys=True)} open={len(s['open_positions'])} "
                    f"open_value={held!r} secs={time.time() - t0:.0f}"),
            scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    save_state(s)
    log(f"cycle {s['counters']['cycles']} done in {time.time() - t0:.0f}s: {cyc} gt_calls={_gt['calls']} "
        f"cash={s['cash']!r} open={len(s['open_positions'])}")
    return cyc

def load_or_start():
    s = load_state()
    if s is None or s.get("strategy") != STRATEGY:
        s = start_strategy_run()
    return s

def _sig(signum, frame):
    global _stop
    _stop = True

def main():
    once = "--once" in sys.argv
    s = load_or_start()
    if once:
        cyc = cycle(s)
        print(json.dumps({"strategy": STRATEGY, "cycle": cyc, "cash": s["cash"], "open": len(s["open_positions"]),
                          "counters": s["counters"]}, indent=1))
        return
    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    with open(PID, "w") as f:
        f.write(str(os.getpid()))
    log(f"trader loop started pid={os.getpid()}")
    try:
        while not _stop:
            t0 = time.time()
            try:
                cycle(s)
            except Exception:
                log("cycle crashed: " + traceback.format_exc().replace("\n", " | "))
            while not _stop and time.time() - t0 < CYCLE_S:
                time.sleep(2)
    finally:
        save_state(s)
        log("trader loop stopped")
        try:
            if open(PID).read().strip() == str(os.getpid()):
                os.remove(PID)
        except Exception:
            pass

if __name__ == "__main__":
    main()
