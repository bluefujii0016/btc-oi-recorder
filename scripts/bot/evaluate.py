"""Score the paper bot (no orders). Deterministic; the LLM never computes results.

Usage:
  python3 -I scripts/bot/evaluate.py --repo . --start 1798588800 \
      --decisions decisions.jsonl --b-variants b_variants.json [--c1-ledger c1.csv] [--md]

Decisions (JSON lines, one per candidate per A-version):
  {"ver":"A1","flip_t":..,"fill_bar_t":..,"dec":"enter|skip","side":"L|S","entry":"mkt|lmt",
   "lmt":null,"sl":1.0,"tp":1.5,"tb":6,"tf":0.2,"mx":16,"conf":3,"tags":[...],"note":"..."}
"""
import argparse, json, os, sys, random, math
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import load_bars, load_dot2, load_history_closes, trend_and_distortion, BAR

DEFAULT = {"sl": 1.0, "tp": 1.5, "tb": 6, "tf": 0.2, "mx": 16}
FEE_MEXC = 0.04      # round trip %, MEXC taker 0.02% x2 (conservative: ignores 0% maker)
FEE_CONS = 0.08      # round trip %, HelloTrade-like
SLIP_USD = 50.0      # $/BTC on stop exits, conservative line only
LMT_WAIT = 4         # bars a limit entry may wait

def sim(bars, fill_bar_t, side, entry="mkt", lmt=None, sl=1.0, tp=1.5, tb=6, tf=0.2, mx=16):
    s = 1 if side == "L" else -1
    t = fill_bar_t
    if t not in bars:
        return {"status": "open"}
    if entry == "lmt" and lmt:
        fill = None
        for k in range(LMT_WAIT):
            b = bars.get(t + k * BAR)
            if b is None:
                return {"status": "open"}
            if s == 1 and b["low"] <= lmt:
                fill, t = (min(lmt, b["open"]), t + k * BAR); break
            if s == -1 and b["high"] >= lmt:
                fill, t = (max(lmt, b["open"]), t + k * BAR); break
        if fill is None:
            return {"status": "unfilled"}
    else:
        fill = bars[t]["open"]
    slp = fill * (1 - s * sl / 100)
    tpp = fill * (1 + s * sl * tp / 100)
    mfe = 0.0
    for j in range(mx):
        b = bars.get(t + j * BAR)
        if b is None:
            return {"status": "open", "fill": fill, "fill_t": t, "held": j}
        if (s == 1 and b["low"] <= slp) or (s == -1 and b["high"] >= slp):
            return _close(fill, slp, s, "sl", j + 1, t, sl)
        if (s == 1 and b["high"] >= tpp) or (s == -1 and b["low"] <= tpp):
            return _close(fill, tpp, s, "tp", j + 1, t, sl)
        fav = (b["high"] / fill - 1) * 100 if s == 1 else (1 - b["low"] / fill) * 100
        mfe = max(mfe, fav)
        if j + 1 == tb and mfe < tf:
            return _close(fill, b["close"], s, "time", j + 1, t, sl)
        if j + 1 == mx:
            return _close(fill, b["close"], s, "max", j + 1, t, sl)
    return {"status": "open"}

def _close(fill, px, s, why, held, fill_t, sl):
    g = s * (px / fill - 1) * 100
    m = g - FEE_MEXC
    c = g - FEE_CONS - (SLIP_USD / fill * 100 if why == "sl" else 0)
    return {"status": "closed", "why": why, "held": held, "fill": round(fill, 1), "fill_t": fill_t,
            "exit": round(px, 1), "gross": round(g, 4), "net": round(m, 4), "net_cons": round(c, 4),
            "R": round(m / sl, 4), "R_cons": round(c / sl, 4)}

def rnd_side(ft):
    return "L" if random.Random(ft * 7919 + 13).random() < 0.5 else "S"

def stats(rows):
    """rows: list of (key, result) where result has status; skip -> R 0."""
    closed = [r for _, r in rows if r.get("status") == "closed"]
    skips = [r for _, r in rows if r.get("status") == "skip"]
    per = [r["R"] if r.get("status") == "closed" else 0.0 for _, r in rows
           if r.get("status") in ("closed", "skip", "unfilled")]
    cum, peak, dd = 0.0, 0.0, 0.0
    for x in per:
        cum += x; peak = max(peak, cum); dd = min(dd, cum - peak)
    n = len(closed)
    return {
        "signals": len(rows), "trades": n, "skips": len(skips),
        "unfilled": sum(1 for _, r in rows if r.get("status") == "unfilled"),
        "open": sum(1 for _, r in rows if r.get("status") == "open"),
        "sumR": round(sum(per), 2), "meanR_per_signal": round(sum(per) / len(per), 3) if per else None,
        "meanR_per_trade": round(sum(r["R"] for r in closed) / n, 3) if n else None,
        "meanR_cons_per_trade": round(sum(r["R_cons"] for r in closed) / n, 3) if n else None,
        "mean_net_pct": round(sum(r["net"] for r in closed) / n, 3) if n else None,
        "win": round(sum(1 for r in closed if r["R"] > 0) / n, 3) if n else None,
        "maxDD_R": round(dd, 2),
    }

def paired(a, b, iters=20000, seed=1):
    """a, b: dict key->R (closed or skip=0). One-sided sign-flip test that mean(a-b)>0."""
    keys = sorted(set(a) & set(b))
    d = [a[k] - b[k] for k in keys]
    if not d:
        return {"n": 0}
    m = sum(d) / len(d)
    rng = random.Random(seed)
    ge = 0
    for _ in range(iters):
        mm = sum(x if rng.random() < 0.5 else -x for x in d) / len(d)
        if mm >= m - 1e-12:
            ge += 1
    return {"n": len(d), "mean_diff_R": round(m, 3), "p_one_sided": round(ge / iters, 4)}

def rmap(rows):
    out = {}
    for k, r in rows:
        if r.get("status") == "closed":
            out[k] = r["R"]
        elif r.get("status") in ("skip", "unfilled"):
            out[k] = 0.0
    return out

def derived(r):
    tr, ds = trend_and_distortion(r)
    side = r.get("side")
    sg = 1 if side == "L" else -1
    rel = lambda d: None if d is None else ("same" if (d == "up") == (side == "L") else "opposite")
    x = dict(r)
    x.update({"trend_dir": tr.get("dir"), "trend_stage": tr.get("stage"), "trend_vs_flip": rel(tr.get("dir")),
              "dist_dir": ds.get("dir"), "dist_stage": ds.get("stage"), "dist_vs_flip": rel(ds.get("dir")),
              "hour_utc": (int(r["flip_t"]) // 3600) % 24})
    for k in ("tq", "td", "vw", "mh"):
        if r.get(k) is not None:
            x[k + "_al"] = r[k] * sg
    return x

OPS = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
       "<": lambda a, b: a < b, "==": lambda a, b: a == b, "!=": lambda a, b: a != b,
       "in": lambda a, b: a in b, "not_in": lambda a, b: a not in b}

def passes(x, filters):
    for f in filters:
        v = x.get(f["f"])
        if v is None:
            return False
        try:
            if not OPS[f["op"]](v, f["v"]):
                return False
        except TypeError:
            return False
    return True

def daily_closes(repo, bars):
    c = load_history_closes(repo)
    for t, b in bars.items():
        c[t] = b["close"]
    days = {}
    for t in sorted(c):
        days[t // 86400 * 86400] = (t, c[t])
    # complete days only: last bar starts at day+86400-900
    return {d: v[1] for d, v in days.items() if v[0] == d + 86400 - BAR}

def c3(repo, bars, start):
    dc = daily_closes(repo, bars)
    ds = sorted(dc)
    rets = {}
    for i in range(1, len(ds)):
        if ds[i] - ds[i - 1] == 86400:
            rets[ds[i]] = dc[ds[i]] / dc[ds[i - 1]] - 1
    rd = sorted(rets)
    rows = []
    for i, d in enumerate(rd):
        if d + 86400 < start:
            continue
        hist = [rets[x] for x in rd[max(0, i - 90):i]]
        if len(hist) < 60:
            continue
        hs = sorted(hist)
        q = lambda p: hs[min(len(hs) - 1, max(0, int(math.ceil(p * len(hs))) - 1))]
        side = "S" if rets[d] > q(0.9) else ("L" if rets[d] < q(0.1) else None)
        if not side:
            continue
        t0 = d + 86400
        b0 = bars.get(t0)
        bl = bars.get(t0 + 86400 - BAR)
        if b0 is None or bl is None:
            rows.append((d, {"status": "open", "side": side}))
            continue
        s = 1 if side == "L" else -1
        g = s * (bl["close"] / b0["open"] - 1) * 100
        rows.append((d, {"status": "closed", "side": side, "gross": round(g, 4), "net": round(g - FEE_MEXC, 4),
                         "net_cons": round(g - FEE_CONS, 4), "R": round(g - FEE_MEXC, 4),
                         "R_cons": round(g - FEE_CONS, 4), "why": "24h", "day_ret": round(rets[d] * 100, 3)}))
    return rows

def c1(repo, ledger_path, start):
    """FR receipt (spot long + perp short). Ledger lines: settle_t,fr_pct. Returns new lines + totals."""
    seen = {}
    if ledger_path and os.path.exists(ledger_path):
        for line in open(ledger_path):
            p = line.strip().split(",")
            if len(p) == 2 and p[0].isdigit():
                seen[int(p[0])] = float(p[1])
    try:
        oi = json.load(open(os.path.join(repo, "data/oi_history.json")))
    except Exception:
        oi = []
    import datetime
    pts = []
    for o in oi:
        try:
            t = int(datetime.datetime.strptime(o["ts"][:19], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=datetime.timezone.utc).timestamp())
            pts.append((t, float(o["funding"])))
        except Exception:
            pass
    pts.sort()
    new = []
    if pts:
        s0 = max(start, pts[0][0]) // 28800 * 28800
        for st in range(s0, pts[-1][0] + 1, 28800):
            if st < start or st in seen:
                continue
            before = [f for t, f in pts if st - 3600 <= t <= st]
            if before:
                seen[st] = before[-1]
                new.append(f"{st},{before[-1]}")
    tot = sum(seen.values())
    return new, {"settlements": len(seen), "sum_fr_pct": round(tot, 4),
                 "net_after_entry_exit_fees_pct": round(tot - 0.16, 4),
                 "note": "spot+perp, both legs round trip at 0.04% each = 0.16% once"}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--start", type=int, required=True)
    ap.add_argument("--decisions")
    ap.add_argument("--b-variants")
    ap.add_argument("--c1-ledger")
    ap.add_argument("--champion-a", default="A1")
    ap.add_argument("--detail", action="store_true")
    a = ap.parse_args()
    bars = load_bars(a.repo)
    out = {"as_of": max(bars), "start": a.start}

    # ---- A: LLM decisions
    decs = []
    if a.decisions and os.path.exists(a.decisions):
        for line in open(a.decisions):
            line = line.strip()
            if line.startswith("{"):
                try:
                    decs.append(json.loads(line))
                except ValueError:
                    pass
    by_ver = {}
    for d in decs:
        by_ver.setdefault(d["ver"], {})[int(d["flip_t"])] = d
    A = {}
    flip_meta = {}
    for ver, m in by_ver.items():
        rows = []
        for ft in sorted(m):
            d = m[ft]
            flip_meta.setdefault(ft, d)
            if d.get("dec") != "enter":
                rows.append((ft, {"status": "skip"}))
                continue
            p = {k: d.get(k, DEFAULT[k]) for k in DEFAULT}
            rows.append((ft, sim(bars, int(d["fill_bar_t"]), d["side"], d.get("entry", "mkt"), d.get("lmt"), **p)))
        A[ver] = rows
    # baselines on the champion's candidates, same fill time
    champ = by_ver.get(a.champion_a, {})
    flip_side = {}
    for r in load_dot2(a.repo):
        flip_side[int(r["flip_t"])] = r
    take_all, rand_rows, skipped_cf = [], [], []
    for ft in sorted(champ):
        d = champ[ft]
        fside = flip_side.get(ft, {}).get("side") or d.get("flip_side")
        if not fside:
            continue
        res = sim(bars, int(d["fill_bar_t"]), fside, **DEFAULT)
        take_all.append((ft, res))
        rand_rows.append((ft, sim(bars, int(d["fill_bar_t"]), rnd_side(ft), **DEFAULT)))
        if d.get("dec") != "enter":
            skipped_cf.append((ft, res))
    out["A"] = {ver: stats(rows) for ver, rows in A.items()}
    out["A_baseline_take_all"] = stats(take_all)
    out["A_baseline_random_side"] = stats(rand_rows)
    out["A_skipped_counterfactual"] = stats(skipped_cf)
    out["A_vs_take_all"] = paired(rmap(A.get(a.champion_a, [])), rmap(take_all))
    out["A_vs_random"] = paired(rmap(A.get(a.champion_a, [])), rmap(rand_rows))
    cm = rmap(A.get(a.champion_a, []))
    out["A_challengers_vs_champion"] = {v: paired(rmap(rows), cm) for v, rows in A.items() if v != a.champion_a}
    # by reason tag (champion): entered trades' R and skipped candidates' take-all R
    tag_rows = {}
    ta = dict(take_all)
    for ft, res in A.get(a.champion_a, []):
        d = champ.get(ft, {})
        for tg in d.get("tags") or []:
            e = tag_rows.setdefault(tg, {"enter": [], "skip_cf": []})
            if res.get("status") == "closed":
                e["enter"].append(res["R"])
            elif res.get("status") == "skip" and ta.get(ft, {}).get("status") == "closed":
                e["skip_cf"].append(ta[ft]["R"])
    out["A_by_tag"] = {tg: {"n_enter": len(v["enter"]),
                            "meanR_enter": round(sum(v["enter"]) / len(v["enter"]), 3) if v["enter"] else None,
                            "n_skip": len(v["skip_cf"]),
                            "meanR_if_taken_skips": round(sum(v["skip_cf"]) / len(v["skip_cf"]), 3) if v["skip_cf"] else None}
                       for tg, v in sorted(tag_rows.items())}
    out["A_stop_flag"] = (out["A"].get(a.champion_a, {}).get("sumR") or 0) <= -15

    # ---- B: numeric rule variants on every flip, fill at dot3 open
    variants = []
    if a.b_variants and os.path.exists(a.b_variants):
        txt = open(a.b_variants).read()
        i, j = txt.find("["), txt.rfind("]")
        variants = json.loads(txt[i:j + 1]) if i >= 0 else []
    B, Bmaps = {}, {}
    dot2 = [derived(r) for r in load_dot2(a.repo) if int(r["flip_t"]) >= a.start]
    for v in variants:
        reg = max(a.start, int(v.get("registered_t", a.start)))
        ex = dict(DEFAULT); ex.update(v.get("exit", {}))
        rows = []
        for x in dot2:
            ft = int(x["flip_t"])
            if ft < reg:
                continue
            if not passes(x, v.get("filters", [])):
                rows.append((ft, {"status": "skip"}))
                continue
            side = x["side"] if v.get("direction", "flip") == "flip" else ("S" if x["side"] == "L" else "L")
            rows.append((ft, sim(bars, int(x["dot2_t"]) + BAR, side, **ex)))
        B[v["id"]] = stats(rows)
        Bmaps[v["id"]] = (reg, rmap(rows))
    out["B"] = B
    champ_b = next((v["id"] for v in variants if v.get("role") == "champion"), None)
    if champ_b:
        out["B_challengers_vs_champion"] = {}
        for v in variants:
            if v["id"] == champ_b or v.get("role") != "challenger":
                continue
            reg, m = Bmaps[v["id"]]
            cmap = {k: r for k, r in Bmaps[champ_b][1].items() if k >= reg}
            out["B_challengers_vs_champion"][v["id"]] = paired(m, cmap)

    # ---- C3: big daily move -> next-day reversal (24h)
    c3rows = c3(a.repo, bars, a.start)
    out["C3_daily_reversal"] = stats(c3rows)
    out["C3_daily_reversal"]["note"] = "R here = net % (no stop), MEXC fee 0.04%"
    # ---- C1: FR receipt
    new, tot = c1(a.repo, a.c1_ledger, a.start)
    out["C1_funding_receipt"] = tot
    out["C1_new_ledger_lines"] = new
    if a.detail:
        out["detail"] = {"A": {v: rows for v, rows in A.items()}, "take_all": take_all, "C3": c3rows}
    print(json.dumps(out, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()
