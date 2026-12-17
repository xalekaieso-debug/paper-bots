#!/usr/bin/env python3
"""auto_tuner.py: free hourly tuner for the two FAKE-money paper bots (Python 3 stdlib only).

Fake money only. Never touches wallets, keys or real trading. Never edits workflows or loop.sh.

What it does each run, per bot (paper-trader, paper-portfolio):
  1. Loads the closed trades that carry a recorded price path (price_history) and closed
     after that bot's last rule change (tuner_state.json, or a newer commit to its script).
  2. Rollback check: if auto_tuner made the last change and 15+ trades closed since, compare
     them with the pre-change baseline. Clearly worse on win rate OR P&L -> roll the knob back.
  3. Tune check: with 15+ trades, replay the trades under the current exit rules and under
     ONE small one-step change of ONE exit knob (take-profit, stop-loss, max hold). Only
     changes that exit earlier are tried, because the price path after a real exit was never
     recorded. A candidate is picked only if it beats the current rule on BOTH win rate and
     net P&L by a clear margin.
  4. On a real change or rollback: back up the script (archive/rules-...), archive the run
     (archive/run-...), edit the one knob, reset the bot to a fresh start ($40 / $1,000),
     log it in TUNING.md and update tuner_state.json.

Never touches buy filters, position limits, or the 9:30 AM-4:00 PM ET schedule (TUNING.md
standing rules). To pause it, add a line to TUNING.md that starts with AUTO_TUNER_PAUSE:
followed by all, paper-trader or paper-portfolio.

Usage:
  python3 auto_tuner.py --dry-run      # print what it sees and would do, write nothing
  python3 auto_tuner.py                # act on this checkout
  python3 auto_tuner.py --sync         # (GitHub Actions) wait for a quiet gap between bot
                                       # ticks and hard-reset to origin/main before acting
"""
import argparse, ast, csv, importlib.util, json, os, re, shutil, subprocess, sys, time
from datetime import datetime
from zoneinfo import ZoneInfo

sys.dont_write_bytecode = True   # never leave __pycache__ inside a bot folder

ROOT = os.path.dirname(os.path.abspath(__file__))
TUNING = os.path.join(ROOT, "TUNING.md")
TSTATE = os.path.join(ROOT, "tuner_state.json")
ET = ZoneInfo("America/Detroit")
MIN_TRADES = 15
WR_MARGIN = 0.05            # win rate must improve by 5+ percentage points (and 1+ more win)
EXTERNAL_TOLERANCE_S = 900  # a script commit later than this after our change = someone else's change

BOTS = {
    "paper-trader": {
        "script": "trader.py", "tick_s": 300,
        "run_files": ["state.json", "trades.csv", "trader.log"],
        # SL is negative here (-0.30). "tighter" = closer to zero.
        "knobs": {
            "TP": {"step": -0.15, "min": 0.25, "kind": "float", "label": "take-profit"},
            "SL": {"step": +0.05, "max": -0.10, "kind": "float", "label": "stop-loss"},
            "MAX_HOLD_S": {"step": -3600, "min": 3600, "kind": "int", "label": "max hold (seconds)"},
        },
        "net_min_abs": 0.50, "net_min_frac": 0.02,   # improvement needed: max(0.50 USD, 2% of USD staked)
        "rollback_avg_pct": 2.0,                     # avg P&L per trade drop (pct points) = clearly worse
        "start_label": "\x2440",
    },
    "paper-portfolio": {
        "script": "daytrader.py", "tick_s": 900,
        "run_files": ["state.json", "trades.csv", "history.csv", "daemon.log", "price_history.jsonl"],
        # SL is positive here (0.025 = -2.5%). TP floor 10%: Nate wants winners to ride to 4 PM.
        "knobs": {
            "TP": {"step": -0.025, "min": 0.10, "kind": "dec", "label": "take-profit"},
            "SL": {"step": -0.005, "min": 0.01, "kind": "dec", "label": "stop-loss"},
        },
        "net_min_abs": 2.0, "net_min_frac": 0.002,
        "rollback_avg_pct": 0.25,
        "start_label": "\x241,000",
    },
}


def now_et():
    return datetime.now(ET)


def stamp():
    return now_et().strftime("%Y-%m-%d-%H%M")


def et_label(ts=None):
    d = datetime.fromtimestamp(ts, ET) if ts else now_et()
    return d.strftime("%Y-%m-%d %I:%M %p ET").replace(" 0", " ")


def say(msg):
    print(msg, flush=True)


def git(*args):
    try:
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=120)
    except Exception:
        return None


# ---------------- knobs in the rules script ----------------
def _knob_re(name):
    return re.compile(r"^(%s)([ \t]*=[ \t]*)([^#\n]+?)([ \t]*#[^\n]*)?$" % re.escape(name), re.M)


def _eval(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval(node.operand)
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Mult, ast.Add, ast.Sub, ast.Div)):
        a, b = _eval(node.left), _eval(node.right)
        return {ast.Mult: a * b, ast.Add: a + b, ast.Sub: a - b, ast.Div: a / b if b else 0}[type(node.op)]
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("D", "Decimal")
            and len(node.args) == 1 and isinstance(node.args[0], ast.Constant)):
        return float(node.args[0].value)
    raise ValueError("unsupported knob expression")


def read_knob(src, name):
    ms = list(_knob_re(name).finditer(src))
    if len(ms) != 1:
        raise ValueError(f"knob {name}: expected exactly 1 top-level definition, found {len(ms)}")
    return float(_eval(ast.parse(ms[0].group(3).strip(), mode="eval").body)), ms[0].group(3).strip()


def fmt_knob(kind, v):
    if kind == "int":
        return str(int(round(v)))
    txt = ("%.4f" % v).rstrip("0")
    if txt.endswith("."):
        txt += "0"
    return f'D("{txt}")' if kind == "dec" else txt


def write_knob(src, name, kind, new_value, note):
    ms = list(_knob_re(name).finditer(src))
    if len(ms) != 1:
        raise ValueError(f"knob {name}: expected exactly 1 definition")
    m = ms[0]
    line = f"{name} = {fmt_knob(kind, new_value)}  # {note}"
    return src[:m.start()] + line + src[m.end():]


def knob_values(bot):
    src = open(os.path.join(ROOT, bot, BOTS[bot]["script"])).read()
    out = {k: read_knob(src, k)[0] for k in BOTS[bot]["knobs"]}
    if bot == "paper-trader":
        out["SLIP"] = read_knob(src, "SLIP")[0]
    else:
        out["FEE"] = read_knob(src, "FEE")[0]
    return out


# ---------------- trades with price paths ----------------
def load_trades(bot):
    d = os.path.join(ROOT, bot)
    out = []
    if bot == "paper-trader":
        p = os.path.join(d, "state.json")
        if not os.path.exists(p):
            return out
        s = json.load(open(p))
        for t in s.get("closed_trades", []):
            ph = t.get("price_history")
            if not ph:
                continue
            try:
                out.append({"close_ts": float(ph[-1][0]), "entry": float(t["entry_price"]), "qty": float(t["qty"]),
                            "stake": float(t["amount_usd"]), "buy_ts": float(t["buy_epoch"]), "path": ph,
                            "actual_proceeds": float(t.get("proceeds_usd") or 0.0),
                            "actual_pnl": float(t.get("pnl_usd") or 0.0), "reason": t.get("exit_reason")})
            except (KeyError, TypeError, ValueError):
                continue
    else:
        p = os.path.join(d, "price_history.jsonl")
        if not os.path.exists(p):
            return out
        for line in open(p):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                out.append({"close_ts": float(r["exit_ts"]), "entry": float(r["entry_price"]), "qty": float(r["qty"]),
                            "stake": float(r["cost"]), "path": r.get("price_history") or [],
                            "actual_exit": float(r["exit_price"]), "actual_pnl": float(r["pnl_after_fees"]),
                            "reason": r.get("exit_reason")})
            except (KeyError, TypeError, ValueError):
                continue
    out.sort(key=lambda t: t["close_ts"])
    return out


def replay_trader(t, k):
    """Exit on the first recorded check that hits TP / SL / max hold, like trader.py does."""
    entry, qty, slip = t["entry"], t["qty"], k["SLIP"]
    for pt in t["path"]:
        ts, price = float(pt[0]), float(pt[1])
        kind = pt[2] if len(pt) > 2 else "c"
        if kind == "c" and price > 0:
            chg = price / entry - 1
            if chg >= k["TP"] or chg <= k["SL"] or ts - t["buy_ts"] >= k["MAX_HOLD_S"]:
                return qty * price * (1 - slip) - t["stake"]
        elif kind == "x" and ts - t["buy_ts"] >= k["MAX_HOLD_S"]:
            return qty * price * (1 - slip) - t["stake"]
        elif kind == "r":
            break
    return t["actual_proceeds"] - t["stake"]


def replay_portfolio(t, k):
    """Walk the recorded 15m candles / ticker checks like daytrader.py: stop first, then target."""
    entry, qty, fee = t["entry"], t["qty"], k["FEE"]
    stop, target = entry * (1 - k["SL"]), entry * (1 + k["TP"])
    px = None
    for pt in t["path"]:
        lo, hi, cl = float(pt[1]), float(pt[2]), float(pt[3])
        kind = pt[4] if len(pt) > 4 else "c"
        if kind == "c":
            if lo <= stop:
                px = stop; break
            if hi >= target:
                px = target; break
        elif kind == "p":
            if cl <= stop:
                px = min(stop, cl); break
            if cl >= target:
                px = target; break
    if px is None:
        px = t["actual_exit"]
    return qty * px * (1 - fee) - t["stake"]


def stats(trades, pnls):
    n = len(trades)
    wins = sum(1 for p in pnls if p > 0)
    staked = sum(t["stake"] for t in trades)
    avg_pct = (sum(p / t["stake"] * 100 for p, t in zip(pnls, trades) if t["stake"]) / n) if n else 0.0
    return {"n": n, "wins": wins, "win_rate": (wins / n) if n else 0.0, "net": sum(pnls), "staked": staked,
            "avg_pct": avg_pct}


def replay(bot, trades, knobs):
    f = replay_trader if bot == "paper-trader" else replay_portfolio
    return stats(trades, [f(t, knobs) for t in trades])


def fmt_stats(s):
    return f"{s['wins']}/{s['n']} wins ({s['win_rate']*100:.0f}%), net {'-' if s['net'] < 0 else '+'}\x24{abs(s['net']):.2f}"


# ---------------- tuner state / TUNING.md ----------------
def load_tstate():
    if os.path.exists(TSTATE):
        try:
            return json.load(open(TSTATE))
        except Exception:
            pass
    return {}


def bot_tstate(ts, bot):
    b = ts.setdefault(bot, {})
    b.setdefault("last_change", {"by": "init", "ts": int(time.time()), "note": "no tuner state yet"})
    b.setdefault("blocked", {})
    return b


def paused(bot):
    if not os.path.exists(TUNING):
        return False
    for m in re.finditer(r"^AUTO_TUNER_PAUSE:[ \t]*([\w-]+)", open(TUNING).read(), re.M | re.I):
        if m.group(1).lower() in ("all", bot):
            return True
    return False


def script_commit_ts(bot):
    r = git("log", "-1", "--format=%ct", "--", f"{bot}/{BOTS[bot]['script']}")
    try:
        return int(r.stdout.strip()) if r and r.returncode == 0 and r.stdout.strip() else None
    except ValueError:
        return None


def effective_last_change(bot, b, knobs):
    """Our recorded change, unless someone changed the rules script after it (then theirs)."""
    lc = dict(b["last_change"])
    sct = script_commit_ts(bot)
    ours = lc.get("by") in ("auto_tuner", "auto_tuner_rollback")
    if ours and lc.get("knob") in knobs and abs(knobs[lc["knob"]] - float(lc["new"])) > 1e-9:
        lc = {"by": "external", "ts": max(sct or 0, int(lc["ts"])), "note": "script knob differs from tuner record"}
    elif sct and sct > int(lc.get("ts", 0)) + (EXTERNAL_TOLERANCE_S if ours else 0):
        lc = {"by": "external", "ts": sct, "note": "newer commit to the rules script"}
    return lc


# ---------------- decide ----------------
def candidates(bot, knobs, blocked):
    out = []
    for name, spec in BOTS[bot]["knobs"].items():
        cur = knobs[name]
        new = round(cur + spec["step"], 6)
        if "min" in spec and new < spec["min"] - 1e-9:
            continue
        if "max" in spec and new > spec["max"] + 1e-9:
            continue
        if any(abs(new - float(x)) < 1e-9 for x in blocked.get(name, [])):
            continue
        out.append((name, cur, new))
    return out


def plan_bot(bot, tstate):
    """Decide what to do for one bot. Writes nothing."""
    cfg = BOTS[bot]
    b = bot_tstate(tstate, bot)
    if paused(bot):
        say(f"[{bot}] paused by AUTO_TUNER_PAUSE in TUNING.md")
        return None
    knobs = knob_values(bot)
    lc = effective_last_change(bot, b, knobs)
    all_trades = load_trades(bot)
    new = [t for t in all_trades if t["close_ts"] > float(lc["ts"])]
    say(f"[{bot}] knobs {{{', '.join(f'{k}={v:g}' for k, v in knobs.items())}}}; last change by {lc.get('by')} at "
        f"{et_label(int(lc['ts']))}; trades with price paths: {len(all_trades)} total, {len(new)} since last change")
    cur = replay(bot, new, knobs)
    if new:
        say(f"[{bot}] current rules on those trades: {fmt_stats(cur)}")

    if lc.get("by") == "auto_tuner" and not lc.get("reviewed"):
        if len(new) < MIN_TRADES:
            say(f"[{bot}] waiting for {MIN_TRADES}+ trades to judge the last change ({len(new)} so far)")
            return None
        base = lc["baseline"]
        worse_wr = base["win_rate"] - cur["win_rate"] >= WR_MARGIN - 1e-9
        worse_pnl = base["avg_pct"] - cur["avg_pct"] >= cfg["rollback_avg_pct"]
        if worse_wr or worse_pnl:
            why = " and ".join(x for x in (("win rate fell" if worse_wr else ""),
                                           ("average P&L per trade fell" if worse_pnl else "")) if x)
            return {"bot": bot, "action": "rollback", "knob": lc["knob"], "old": float(lc["new"]),
                    "new": float(lc["old"]), "trades": len(new), "cur": cur, "base": base, "why": why}
        say(f"[{bot}] last change held up ({fmt_stats(cur)}, avg {cur['avg_pct']:+.2f}%/trade vs baseline "
            f"{base['win_rate']*100:.0f}% / {base['avg_pct']:+.2f}%); keeping it")
        return {"bot": bot, "action": "mark_reviewed"}

    if len(new) < MIN_TRADES:
        say(f"[{bot}] fewer than {MIN_TRADES} trades with price paths since the last change; nothing to do")
        return None
    best = None
    need_net = max(cfg["net_min_abs"], cfg["net_min_frac"] * cur["staked"])
    for name, old, newv in candidates(bot, knobs, b["blocked"]):
        k2 = dict(knobs); k2[name] = newv
        s = replay(bot, new, k2)
        ok = (s["wins"] > cur["wins"] and s["win_rate"] - cur["win_rate"] >= WR_MARGIN - 1e-9
              and s["net"] - cur["net"] >= need_net)
        say(f"[{bot}]   try {name} {old:g} -> {newv:g}: {fmt_stats(s)} {'PASSES' if ok else 'no'}")
        if ok and (best is None or s["net"] > best["cand"]["net"]):
            best = {"bot": bot, "action": "tune", "knob": name, "old": old, "new": newv, "trades": len(new),
                    "cur": cur, "cand": s}
    if not best:
        say(f"[{bot}] no candidate clearly beats the current rules (needs +{WR_MARGIN*100:.0f} pts win rate and "
            f"+\x24{need_net:.2f} net); nothing to do")
    return best


# ---------------- act ----------------
def _unique_dir(path):
    p, i = path, 2
    while os.path.exists(p):
        p = f"{path}-{i}"; i += 1
    return p


def reset_bot(bot):
    d = os.path.join(ROOT, bot)
    if bot == "paper-trader":
        spec = importlib.util.spec_from_file_location("_trader_for_reset", os.path.join(d, "trader.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        st = mod.new_state()
        assert float(st["cash"]) == 40.0 and float(st["start_bankroll"]) == 40.0
        mod.save_state(st)
        with open(os.path.join(d, "trades.csv"), "w", newline="") as f:
            csv.writer(f).writerow(mod.CSV_COLS)
        open(os.path.join(d, "trader.log"), "w").close()
    else:
        for fn in ("state.json", "trades.csv", "history.csv", "price_history.jsonl"):
            p = os.path.join(d, fn)
            if os.path.exists(p):
                os.remove(p)
        r = subprocess.run([sys.executable, "daytrader.py", "init"], cwd=d, capture_output=True, text=True,
                           timeout=600, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        if r.returncode != 0 or not os.path.exists(os.path.join(d, "state.json")):
            raise RuntimeError(f"daytrader init failed: {r.stdout[-400:]} {r.stderr[-400:]}")
        st = json.load(open(os.path.join(d, "state.json")))
        assert st["daytrader"]["cash"] == "1000" and st["daytrader"]["positions"] == []
        assert st["btc"]["qty"] and len(st["hold"]["holdings"]) == 3
        with open(os.path.join(d, "history.csv"), "w", newline="") as f:
            csv.writer(f).writerow(["timestamp_utc", "daytrader_value", "daytrader_cash", "open_positions",
                                    "btc_value", "hold_value"])
        open(os.path.join(d, "daemon.log"), "w").close()


def apply(plan, tstate):
    bot = plan["bot"]
    b = bot_tstate(tstate, bot)
    if plan["action"] == "mark_reviewed":
        b["last_change"]["reviewed"] = True
        return f"auto-tuner: {bot} last change held up"
    cfg = BOTS[bot]
    d = os.path.join(ROOT, bot)
    script = os.path.join(d, cfg["script"])
    st = stamp()
    rules_dir = _unique_dir(os.path.join(d, "archive", f"rules-{st}"))
    run_dir = _unique_dir(os.path.join(d, "archive", f"run-{st}"))
    os.makedirs(rules_dir); os.makedirs(run_dir)
    shutil.copy2(script, rules_dir)
    for fn in cfg["run_files"]:
        if os.path.exists(os.path.join(d, fn)):
            shutil.copy2(os.path.join(d, fn), run_dir)
    try:
        src = open(script).read()
        verb = "rolled back from" if plan["action"] == "rollback" else "was"
        note = f"auto_tuner {now_et().strftime('%Y-%m-%d %H:%M')} ET: {verb} {plan['old']:g}"
        new_src = write_knob(src, plan["knob"], cfg["knobs"][plan["knob"]]["kind"], plan["new"], note)
        compile(new_src, script, "exec")
        with open(script, "w") as f:
            f.write(new_src)
        if abs(knob_values(bot)[plan["knob"]] - plan["new"]) > 1e-9:
            raise RuntimeError("knob edit did not take")
        reset_bot(bot)
    except Exception:
        shutil.copy2(os.path.join(rules_dir, cfg["script"]), script)
        for fn in cfg["run_files"]:
            src_p = os.path.join(run_dir, fn)
            if os.path.exists(src_p):
                shutil.copy2(src_p, os.path.join(d, fn))
        shutil.rmtree(rules_dir, ignore_errors=True); shutil.rmtree(run_dir, ignore_errors=True)
        raise

    rel_rules = os.path.relpath(rules_dir, ROOT); rel_run = os.path.relpath(run_dir, ROOT)
    label = cfg["knobs"][plan["knob"]]["label"]
    if plan["action"] == "tune":
        lines = [f"\n## {et_label()}: auto_tuner tuned {bot} {plan['knob']} ({label}) {plan['old']:g} -> {plan['new']:g}\n",
                 f"- Why: replaying the last {plan['trades']} closed trades (recorded price paths), the new {label} "
                 f"beat the current rule on both win rate and net P&L.",
                 f"- Replay, old rule: {fmt_stats(plan['cur'])}.",
                 f"- Replay, new rule: {fmt_stats(plan['cand'])}.",
                 f"- Backup of the previous script: {rel_rules}/{cfg['script']}; previous run archived in {rel_run}/.",
                 f"- {bot} was reset to a fresh {cfg['start_label']} start for a clean read. Small samples are a rough read.",
                 f"- auto_tuner checks the next {MIN_TRADES}+ trades and rolls this back if they are clearly worse.\n"]
        b["last_change"] = {"by": "auto_tuner", "ts": int(time.time()), "knob": plan["knob"], "old": plan["old"],
                            "new": plan["new"], "et": et_label(),
                            "baseline": {k: plan["cur"][k] for k in ("n", "wins", "win_rate", "net", "avg_pct")},
                            "replay_new": {k: plan["cand"][k] for k in ("n", "wins", "win_rate", "net", "avg_pct")}}
        msg = f"auto-tuner: {bot} {plan['knob']} {plan['old']:g} -> {plan['new']:g}, reset for a fresh read"
    else:
        base = plan["base"]
        lines = [f"\n## {et_label()}: auto_tuner ROLLED BACK {bot} {plan['knob']} ({label}) {plan['old']:g} -> {plan['new']:g}\n",
                 f"- Why: {plan['why']} over the {plan['trades']} trades since the change.",
                 f"- Before the change: {base['wins']}/{base['n']} wins ({base['win_rate']*100:.0f}%), avg {base['avg_pct']:+.2f}% per trade.",
                 f"- After the change: {fmt_stats(plan['cur'])}, avg {plan['cur']['avg_pct']:+.2f}% per trade.",
                 f"- Backup of the script being rolled back: {rel_rules}/{cfg['script']}; run archived in {rel_run}/.",
                 f"- {bot} was reset to a fresh {cfg['start_label']} start for a clean read. Small samples are a rough read.",
                 f"- {plan['knob']} {plan['old']:g} is now blocked so the tuner will not retry it.\n"]
        b["blocked"].setdefault(plan["knob"], []).append(plan["old"])
        b["last_change"] = {"by": "auto_tuner_rollback", "ts": int(time.time()), "knob": plan["knob"],
                            "old": plan["old"], "new": plan["new"], "et": et_label()}
        msg = f"auto-tuner: roll back {bot} {plan['knob']} {plan['old']:g} -> {plan['new']:g}, reset for a fresh read"
    with open(TUNING, "a") as f:
        f.write("\n".join(lines) + "\n")
    return msg


def save_tstate(ts):
    tmp = TSTATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ts, f, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, TSTATE)


def wait_for_gap(bot, max_wait=900):
    """Wait until the bot has just committed a tick, so our reset lands between its ticks."""
    tick = BOTS[bot]["tick_s"]
    t0 = time.time()
    while True:
        git("fetch", "-q", "origin", "main")
        r = git("log", "-1", "--format=%ct", f"--grep=^{bot} tick", "origin/main")
        last = int(r.stdout.strip()) if r and r.stdout.strip().isdigit() else 0
        age = time.time() - last
        if age > tick + 600:
            say(f"[{bot}] bot has not ticked for {int(age)}s; proceeding")
            return True
        if 3 <= age <= tick * 0.4:
            say(f"[{bot}] last tick {int(age)}s ago; acting in the gap")
            return True
        if time.time() - t0 > max_wait:
            return False
        time.sleep(10)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--sync", action="store_true")
    ap.add_argument("--msg-file")
    a = ap.parse_args()
    say(f"auto_tuner {et_label()}{' (dry run)' if a.dry_run else ''}")
    if a.sync:
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "origin/main")
    tstate = load_tstate()
    first_run = not os.path.exists(TSTATE)
    plans = []
    for bot in BOTS:
        try:
            p = plan_bot(bot, tstate)
        except Exception as e:
            say(f"[{bot}] skipped: {e!r}")
            p = None
        if p:
            plans.append(p)
    if a.dry_run:
        for p in plans:
            say(f"WOULD {p['action']} {p['bot']}" + (f" {p['knob']} {p['old']:g} -> {p['new']:g}" if "knob" in p else ""))
        if not plans:
            say("would change nothing")
        return 0
    if not plans and not first_run:
        say("nothing to do; no files changed")
        return 0
    msgs = []
    for p in plans:
        if p["action"] == "mark_reviewed":
            msgs.append(apply(p, tstate))
    acting = [p for p in plans if p["action"] != "mark_reviewed"][:1]   # at most one bot reset per run
    if acting and a.sync:
        bot = acting[0]["bot"]
        if not wait_for_gap(bot):
            say(f"[{bot}] no quiet gap between ticks; trying again next run")
            acting = []
        else:
            git("reset", "-q", "--hard", "origin/main")   # newest bot state, then decide again
            tstate = load_tstate()
            for p in plans:
                if p["action"] == "mark_reviewed":
                    apply(p, tstate)
            try:
                p2 = plan_bot(bot, tstate)
            except Exception as e:
                say(f"[{bot}] skipped: {e!r}")
                p2 = None
            acting = [p2] if p2 and p2["action"] != "mark_reviewed" else []
    for p in acting:
        msgs.append(apply(p, tstate))
    if msgs or first_run:
        save_tstate(tstate)
    if a.msg_file:
        with open(a.msg_file, "w") as f:
            f.write("; ".join(m for m in msgs if m) or "auto-tuner: start tuner_state.json")
    for m in msgs:
        say(m)
    return 0


if __name__ == "__main__":
    sys.exit(main())
