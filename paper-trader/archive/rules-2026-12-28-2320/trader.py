#!/usr/bin/env python3
"""FAKE-money paper trader for brand-new Solana memecoins. Public read-only APIs only.
No wallets, no keys, no signing, no real trades."""
import csv, json, os, sys, time, signal, traceback, urllib.request, urllib.error
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(BASE, "state.json")
CSV = os.path.join(BASE, "trades.csv")
LOG = os.path.join(BASE, "trader.log")
PID = os.path.join(BASE, "trader.pid")

START_BANKROLL = 40.0
MAX_TRADE = 3.0          # was $4; smaller bets so more positions fit in the $40 (2026-12-16 frequent buying)
MAX_OPEN = 10            # was 5
MAX_BUYS_PER_CYCLE = 4   # buy up to this many passing coins in one 5-minute cycle
RECHECK_SKIPPED_S = 15 * 60  # re-check coins skipped earlier (they may pass later) at most every 15 min
SLIP = 0.02
TP = 0.6  # auto_tuner 2026-12-18 15:42 ET: rolled back from 0.45
SL = -0.30               # -30% vs effective entry
MAX_HOLD_S = 6 * 3600
CYCLE_S = 300
NEW_MAX_AGE_H = 72.0     # pair created within last 72h (was 6h; Nate 2026-12-16: buy like all the time)
NEW_MIN_AGE_H = 1.0      # skip coins under 1h old (Nate approved 2026-12-22 after replay)
MIN_LIQ = 5000.0         # was $10k
MIN_VOL_H1 = 5000.0      # was $80k: skip only coins with under $5k traded in the last hour
RUG_LIQ = 100.0
MIN_LP_LOCKED = 90.0
TOP10_MAX = 55.0         # was 30%
MISS_CHECKS = 3
MISS_SECS = 30 * 60
NO_PAIR_GIVEUP_S = 3600
PRICE_HISTORY_MAX = 200  # price-path points kept per position (5-min checks; 6h hold = ~72 points)
UA = "paper-trader/1.0 (fake-money research; read-only)"

CSV_COLS = ["timestamp","event","token_symbol","mint","pair_address","price_usd","amount_usd",
            "qty","pnl_usd","pnl_pct","reason","cash_after","scanned_total","skipped_total"]

_stop = False

def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")

def log(msg):
    line = f"{now_iso()} {msg}"
    with open(LOG, "a") as f:
        f.write(line + "\n")

def http_json(url, timeout=25, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504):
                wait = 2 ** (i + 1)
                ra = e.headers.get("Retry-After") if e.headers else None
                try:
                    if ra: wait = min(60, max(wait, float(ra)))
                except ValueError:
                    pass
                time.sleep(wait)
                continue
            raise
        except Exception as e:
            last = e
            time.sleep(2 ** (i + 1))
    raise last

def fnum(x):
    try:
        if x is None: return None
        return float(x)
    except (TypeError, ValueError):
        return None

# ---------------- state ----------------
def new_state():
    return {
        "start_time": now_iso(),
        "start_bankroll": START_BANKROLL,
        "cash": START_BANKROLL,
        "open_positions": [],
        "closed_trades": [],
        "seen": {},            # mint -> {first_seen, result}
        "pending_no_pair": {}, # mint -> first_seen epoch
        "counters": {"cycles": 0, "scanned": 0, "skipped": 0, "skip_reasons": {},
                     "passed_not_bought": 0, "buys": 0, "sells": 0, "rugs": 0, "wins": 0},
        "last_cycle": None,
    }

def load_state():
    if os.path.exists(STATE):
        with open(STATE) as f:
            s = json.load(f)
        d = new_state()
        for k, v in d.items():
            s.setdefault(k, v)
        for k, v in d["counters"].items():
            s["counters"].setdefault(k, v)
        return s
    return new_state()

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
    """Price-path logging for replaying stops/take-profits later (no extra API calls).
    Points are [unix_ts, market_price, kind]: b=buy, c=checked each cycle, r=rug/dead exit,
    x=time exit on a stale price. Older positions without price_history get one on first check."""
    try:
        ph = pos.setdefault("price_history", [])
        ph.append([int(t), float(price or 0.0), kind])
        if len(ph) > PRICE_HISTORY_MAX:
            del ph[1:len(ph) - PRICE_HISTORY_MAX + 1]   # keep the first (entry) point
    except Exception:
        pass

def bump_reason(s, r):
    sr = s["counters"]["skip_reasons"]
    sr[r] = sr.get(r, 0) + 1

# ---------------- discovery ----------------
DISCOVERY = [
    "https://api.dexscreener.com/token-profiles/latest/v1",
    "https://api.dexscreener.com/token-boosts/latest/v1",
    "https://api.dexscreener.com/token-profiles/recent-updates/v1",
]

def discover():
    mints, ok = [], 0
    for url in DISCOVERY:
        try:
            d = http_json(url)
            if isinstance(d, dict): d = d.get("data") or []
            for x in d or []:
                if x.get("chainId") == "solana" and x.get("tokenAddress"):
                    m = x["tokenAddress"]
                    if m not in mints: mints.append(m)
            ok += 1
        except Exception as e:
            log(f"discovery error {url}: {e!r}")
        time.sleep(0.5)
    return mints, ok

def fetch_pairs_for_tokens(mints):
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i+30]
        url = "https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk)
        try:
            d = http_json(url)
            if isinstance(d, dict): d = d.get("pairs") or []
            for p in d or []:
                if p.get("chainId") != "solana": continue
                b = (p.get("baseToken") or {}).get("address")
                if b in chunk:
                    out.setdefault(b, []).append(p)
        except Exception as e:
            log(f"tokens/v1 error: {e!r}")
            for m in chunk:
                out.setdefault(m, None)  # unknown: fetch failed
        time.sleep(0.5)
    return out

def best_pair(pairs):
    def liq(p): return fnum((p.get("liquidity") or {}).get("usd")) or 0.0
    return max(pairs, key=liq)

# ---------------- rugcheck ----------------
def rugcheck(mint):
    d = http_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report", timeout=30, retries=3)
    if not isinstance(d, dict) or "mint" not in d:
        raise RuntimeError(f"unexpected rugcheck payload: {str(d)[:120]}")
    return d

POOL_TYPES = {"AMM", "CLOB"}

def top10_pct(rc):
    """Sum pct of the top 10 holders after removing accounts RugCheck marks as AMM/CLOB
    (pool vaults). Lockers, creator and unmarked wallets are counted."""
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
    # fallback: most liquid market
    if markets:
        def lq(m):
            lp = m.get("lp") or {}
            return (fnum(lp.get("baseUSD")) or 0) + (fnum(lp.get("quoteUSD")) or 0)
        m = max(markets, key=lq)
        return fnum((m.get("lp") or {}).get("lpLockedPct")), m.get("marketType")
    return None, None

def evaluate(mint, pair):
    """Return (reasons list, details dict). Empty reasons = passes."""
    reasons, det = [], {}
    price = fnum(pair.get("priceUsd"))
    liq = fnum((pair.get("liquidity") or {}).get("usd"))
    created = pair.get("pairCreatedAt")
    det.update(price=price, liq=liq, pair=pair.get("pairAddress"),
               symbol=(pair.get("baseToken") or {}).get("symbol"))
    if created:
        age_h = (time.time() * 1000 - created) / 3.6e6
        det["age_h"] = age_h
        if age_h > NEW_MAX_AGE_H:
            reasons.append("not_new")
        if age_h < NEW_MIN_AGE_H:
            reasons.append("too_young_under_1h")
    else:
        reasons.append("no_created_time")
    if liq is None or liq < MIN_LIQ:
        reasons.append("liquidity_under_5k")
    if price is None or price <= 0:
        reasons.append("no_price")
    vol_h1 = fnum((pair.get("volume") or {}).get("h1"))
    det["vol_h1"] = vol_h1
    if vol_h1 is None or vol_h1 < MIN_VOL_H1:
        reasons.append("volume_1h_under_5k")
    time.sleep(0.6)
    try:
        rc = rugcheck(mint)
    except Exception as e:
        log(f"rugcheck unavailable for {mint}: {e!r}")
        reasons.append("rugcheck_unavailable")
        return reasons, det
    if rc.get("mintAuthority"):
        reasons.append("mint_authority")
    if rc.get("freezeAuthority"):
        reasons.append("freeze_authority")
    t10, nh = top10_pct(rc)
    det["top10_ex_pools"] = t10
    if nh == 0:
        reasons.append("no_holder_data")
    elif t10 > TOP10_MAX:
        reasons.append("top10_over_55")
    lp, mtype = lp_locked_for_pair(rc, pair.get("pairAddress"))
    det["lp_locked_pct"] = lp; det["market_type"] = mtype
    if lp is None:
        reasons.append("lp_lock_unknown")
    elif lp < MIN_LP_LOCKED:
        reasons.append("lp_not_locked")
    risks = rc.get("risks") or []
    danger = [r.get("name") for r in risks if str(r.get("level", "")).lower() == "danger"]
    if danger:
        reasons.append("rugcheck_danger")
        det["danger"] = danger
    if rc.get("rugged"):
        reasons.append("rugcheck_rugged_flag")
    return reasons, det

# ---------------- trading ----------------
def buy(s, mint, det):
    amount = min(MAX_TRADE, s["cash"])
    if amount <= 0:
        return False
    entry = det["price"] * (1 + SLIP)
    qty = amount / entry
    s["cash"] -= amount
    pos = {"mint": mint, "symbol": det.get("symbol"), "pair": det["pair"],
           "buy_time": now_iso(), "buy_epoch": time.time(),
           "market_price_at_buy": det["price"], "entry_price": entry,
           "amount_usd": amount, "qty": qty, "last_price": det["price"],
           "last_liq": det.get("liq"), "last_seen_epoch": time.time(), "miss_count": 0,
           "details": {k: det.get(k) for k in ("top10_ex_pools", "lp_locked_pct", "age_h", "market_type", "vol_h1", "liq")}}
    record_price(pos, pos["buy_epoch"], det["price"], "b")
    s["open_positions"].append(pos)
    s["counters"]["buys"] += 1
    csv_row(event="buy", token_symbol=pos["symbol"], mint=mint, pair_address=pos["pair"],
            price_usd=entry, amount_usd=amount, qty=qty,
            reason=f"passed_filters market_price={det['price']!r}", cash_after=s["cash"],
            scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    log(f"BUY {pos['symbol']} {mint} amount={amount!r} entry={entry!r} market={det['price']!r}")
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
    s["counters"]["sells"] += 1
    if rug: s["counters"]["rugs"] += 1
    if pnl > 0: s["counters"]["wins"] += 1
    csv_row(event="rug" if rug else "sell", token_symbol=pos["symbol"], mint=pos["mint"],
            pair_address=pos["pair"], price_usd=exit_price, amount_usd=proceeds, qty=pos["qty"],
            pnl_usd=pnl, pnl_pct=pnl_pct, reason=reason, cash_after=s["cash"],
            scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    log(f"{'RUG' if rug else 'SELL'} {pos['symbol']} {pos['mint']} reason={reason} exit={exit_price!r} proceeds={proceeds!r} pnl={pnl!r}")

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

def check_positions(s):
    for pos in list(s["open_positions"]):
        status, p = fetch_pair(pos["pair"])
        t = time.time()
        price = fnum(p.get("priceUsd")) if p else None
        if status == "error":
            # our API/network problem, not evidence of a rug: don't count a miss, but
            # still honor the time exit later if data never returns -> handled by miss timer? no.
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
            chg = price / pos["entry_price"] - 1
            reason = None
            if chg >= TP: reason = "take_profit"
            elif chg <= SL: reason = "stop_loss"
            elif t - pos["buy_epoch"] >= MAX_HOLD_S: reason = "time_exit_6h"
            if reason:
                proceeds = pos["qty"] * price * (1 - SLIP)
                close(s, pos, proceeds, price, reason)
                continue
        # time exit also applies when price is missing but not yet declared dead:
        if pos in s["open_positions"] and t - pos["buy_epoch"] >= MAX_HOLD_S and pos.get("miss_count", 0) == 0:
            price = pos["last_price"]
            record_price(pos, t, price, "x")
            close(s, pos, pos["qty"] * price * (1 - SLIP), price, "time_exit_6h")
        time.sleep(0.4)
    save_state(s)

def recheckable(s, m, now):
    """A coin skipped earlier (never bought) may be checked again after RECHECK_SKIPPED_S."""
    info = s["seen"].get(m)
    if info is None:
        return True
    res = str(info.get("result", ""))
    if not res.startswith("skipped:") or res == "skipped:no_pair_data":
        return False
    if any(p["mint"] == m for p in s["open_positions"]):
        return False
    if any(t.get("mint") == m for t in s["closed_trades"]):
        return False
    return now - float(info.get("checked_epoch") or 0) >= RECHECK_SKIPPED_S

def scan(s):
    c = s["counters"]
    mints, ok = discover()
    if ok == 0:
        csv_row(event="scan", reason="discovery_failed_all_sources", cash_after=s["cash"],
                scanned_total=c["scanned"], skipped_total=c["skipped"])
        return {"discovered": 0, "new": 0, "scanned": 0, "skipped": 0, "buys": 0, "reasons": {}}
    # retry previously pair-less mints
    pend = list(s["pending_no_pair"].keys())
    t_scan = time.time()
    cand = [m for m in mints if recheckable(s, m, t_scan)]
    for m in pend:
        if m not in cand and m not in s["seen"]:
            cand.append(m)
    pairs_by = fetch_pairs_for_tokens(cand) if cand else {}
    cyc = {"discovered": len(mints), "new": len(cand), "scanned": 0, "skipped": 0, "buys": 0, "reasons": {}}
    for m in cand:
        if m in s["seen"] and not str(s["seen"][m].get("result", "")).startswith("skipped:"):
            continue
        if m in s["seen"] and not recheckable(s, m, t_scan) and m not in pend:
            continue
        plist = pairs_by.get(m, [])
        if plist is None:
            continue  # dexscreener fetch failed; retry next cycle, not evaluated
        if not plist:
            first = s["pending_no_pair"].setdefault(m, time.time())
            if time.time() - first < NO_PAIR_GIVEUP_S:
                continue
            s["pending_no_pair"].pop(m, None)
            c["scanned"] += 1; cyc["scanned"] += 1
            c["skipped"] += 1; cyc["skipped"] += 1
            bump_reason(s, "no_pair_data"); cyc["reasons"]["no_pair_data"] = cyc["reasons"].get("no_pair_data", 0) + 1
            s["seen"][m] = {"first_seen": now_iso(), "result": "skipped:no_pair_data"}
            csv_row(event="skip", mint=m, reason="no_pair_data", cash_after=s["cash"],
                    scanned_total=c["scanned"], skipped_total=c["skipped"])
            continue
        s["pending_no_pair"].pop(m, None)
        pair = best_pair(plist)
        try:
            reasons, det = evaluate(m, pair)
        except Exception as e:
            log(f"evaluate error {m}: {e!r}")
            reasons, det = ["eval_error"], {"pair": pair.get("pairAddress"),
                                             "symbol": (pair.get("baseToken") or {}).get("symbol")}
        c["scanned"] += 1; cyc["scanned"] += 1
        if reasons:
            c["skipped"] += 1; cyc["skipped"] += 1
            for r in reasons:
                bump_reason(s, r); cyc["reasons"][r] = cyc["reasons"].get(r, 0) + 1
            prev = s["seen"].get(m) or {}
            s["seen"][m] = {"first_seen": prev.get("first_seen") or now_iso(), "result": "skipped:" + "|".join(reasons),
                            "symbol": det.get("symbol"), "checked_epoch": time.time()}
            csv_row(event="skip", token_symbol=det.get("symbol"), mint=m, pair_address=det.get("pair"),
                    price_usd=det.get("price"), reason="|".join(reasons), cash_after=s["cash"],
                    scanned_total=c["scanned"], skipped_total=c["skipped"])
        else:
            if any(p["mint"] == m for p in s["open_positions"]):
                res = "passed_already_open"
            elif cyc["buys"] >= MAX_BUYS_PER_CYCLE:
                res = "passed_cycle_buy_cap"
            elif len(s["open_positions"]) >= MAX_OPEN:
                res = "passed_max_open_positions"
            elif s["cash"] <= 0:
                res = "passed_no_cash"
            else:
                buy(s, m, det); cyc["buys"] += 1; res = "bought"
            if res != "bought":
                c["passed_not_bought"] += 1
                csv_row(event="pass_no_buy", token_symbol=det.get("symbol"), mint=m,
                        pair_address=det.get("pair"), price_usd=det.get("price"), reason=res,
                        cash_after=s["cash"], scanned_total=c["scanned"], skipped_total=c["skipped"])
            prev = s["seen"].get(m) or {}
            # passed but not bought because slots/cash/cycle cap were full: keep it re-checkable
            stored = ("skipped:" + res) if res in ("passed_cycle_buy_cap", "passed_max_open_positions",
                                                   "passed_no_cash") else res
            s["seen"][m] = {"first_seen": prev.get("first_seen") or now_iso(), "result": stored,
                            "symbol": det.get("symbol"), "checked_epoch": time.time()}
        save_state(s)
    return cyc

def cycle(s):
    s["counters"]["cycles"] += 1
    try:
        check_positions(s)
    except Exception:
        log("check_positions crashed: " + traceback.format_exc().replace("\n", " | "))
    cyc = {"discovered": 0, "new": 0, "scanned": 0, "skipped": 0, "buys": 0, "reasons": {}}
    try:
        cyc = scan(s)
    except Exception:
        log("scan crashed: " + traceback.format_exc().replace("\n", " | "))
    s["last_cycle"] = now_iso()
    csv_row(event="scan_cycle", cash_after=s["cash"],
            reason=(f"cycle={s['counters']['cycles']} discovered={cyc['discovered']} new={cyc['new']} "
                    f"scanned={cyc['scanned']} skipped={cyc['skipped']} buys={cyc['buys']} "
                    f"reasons={json.dumps(cyc['reasons'], sort_keys=True)} open={len(s['open_positions'])}"),
            scanned_total=s["counters"]["scanned"], skipped_total=s["counters"]["skipped"])
    save_state(s)
    log(f"cycle {s['counters']['cycles']} done: {cyc} cash={s['cash']!r} open={len(s['open_positions'])}")
    return cyc

def _sig(signum, frame):
    global _stop
    _stop = True

def main():
    once = "--once" in sys.argv
    s = load_state()
    if once:
        cyc = cycle(s)
        print(json.dumps({"cycle": cyc, "cash": s["cash"], "open": len(s["open_positions"]),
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
