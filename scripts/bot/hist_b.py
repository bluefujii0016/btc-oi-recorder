"""Judge a B (numeric rule) variant on past SAR flips, same rules as the live paper bot (no orders).

Usage:
  python3 -I scripts/bot/hist_b.py --repo . --variant cand.json --champion b.json --period explore
periods: explore 2024-10-01..2025-09-30 (free), pre 2024-01-11..2024-09-30 (price/volume only),
         confirm 2025-10-01..2026-04-30, final 2026-05-01..2026-09-30. ETF-after only.
Fields per flip (at the 2nd dot close) follow RANK_FORMULA.md (30-day ranks, OI as |oq|), same names as
data/dot2_context.jsonl, so B filters work the same. fr is in % (x100 of the history fraction).
Entry at the open of dot 3 (flip_t+1800). Fee 0.08% round trip (main), 0.04% shown too.
--variant / --champion: a JSON object or a list (the role=champion entry is used for --champion).
"""
import argparse, json, os, sys, random
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from evaluate import sim, DEFAULT, BAR, passes, derived, paired, rnd_side

PERIODS = {"explore": ("2024-10-01", "2025-10-01"), "pre": ("2024-01-11", "2024-10-01"),
           "confirm": ("2025-10-01", "2026-05-01"), "final": ("2026-05-01", "2026-10-01")}
TS = lambda s: int(pd.Timestamp(s, tz="UTC").timestamp())

def build(repo, cache=None):
    if cache and os.path.exists(cache):
        return pd.read_csv(cache), None
    H = os.path.join(repo, "data/history")
    parts = [pd.read_csv(os.path.join(H, f)) for f in ("sar_history_BTCUSDT_15m_2019-2024.csv.gz",
                                                       "sar_history_BTCUSDT_15m.csv.gz")
             if os.path.exists(os.path.join(H, f))]
    b = pd.concat(parts).drop_duplicates("t").sort_values("t").reset_index(drop=True)
    b = b[b.t >= TS("2023-10-01")].reset_index(drop=True)
    t = b.t.values; c = b.close; h = b.high; l = b.low; v = b.volume
    F = pd.DataFrame({"t": t}); tend = t + BAR
    F["tq"] = (c / c.shift(16) - 1) * 100
    F["td"] = (c / c.shift(96) - 1) * 100
    tp = (h + l + c) / 3
    F["vw"] = (c / ((tp * v).rolling(96).sum() / v.rolling(96).sum()) - 1) * 100
    v16 = v.rolling(16).sum(); F["vr"] = v16 / (sum(v16.shift(16 * k) for k in range(1, 7)) / 6)
    r16 = h.rolling(16).max() - l.rolling(16).min(); F["vx"] = r16 / (sum(r16.shift(16 * k) for k in range(1, 7)) / 6)
    hi7 = h.rolling(672).max(); lo7 = l.rolling(672).min(); F["rp"] = (c - lo7) / (hi7 - lo7) * 100
    g = pd.DataFrame({"t4": (b.t // 14400) * 14400, "c": c}).groupby("t4").agg(c4=("c", "last"), k=("c", "size")).reset_index()
    g = g[g.k == 16]; x = g.c4.values
    def ema(a, n):
        k = 2 / (n + 1); o = np.empty_like(a); o[0] = a[0]
        for i in range(1, len(a)):
            o[i] = o[i - 1] + k * (a[i] - o[i - 1])
        return o
    macd = ema(x, 12) - ema(x, 26); mh = macd - ema(macd, 9)
    d = np.diff(x); gn = np.maximum(d, 0); ls_ = np.maximum(-d, 0); rsi = np.full(len(x), np.nan)
    ag = gn[:14].mean(); al = ls_[:14].mean(); rsi[14] = 100 - 100 / (1 + ag / al)
    for i in range(15, len(x)):
        ag = (ag * 13 + gn[i - 1]) / 14; al = (al * 13 + ls_[i - 1]) / 14
        rsi[i] = 100 if al == 0 else 100 - 100 / (1 + ag / al)
    k4 = np.searchsorted(g.t4.values + 14400, tend, side="right") - 1
    F["mh"] = np.where(k4 >= 0, mh[np.clip(k4, 0, None)], np.nan)
    F["ri"] = np.where(k4 >= 0, rsi[np.clip(k4, 0, None)], np.nan)
    def asof(df, col, tt):
        i = np.searchsorted(df.t.values, tt, side="right") - 1
        return np.where(i >= 0, df[col].values[np.clip(i, 0, None)], np.nan)
    mp = os.path.join(H, "deriv_metrics_BTCUSDT_5m.csv.gz")
    if os.path.exists(mp):
        m = pd.read_csv(mp, usecols=["t", "sum_open_interest_value", "count_long_short_ratio"]).sort_values("t")
        o1 = asof(m, "sum_open_interest_value", tend); o0 = asof(m, "sum_open_interest_value", tend - 14400)
        with np.errstate(divide="ignore", invalid="ignore"):
            F["oq"] = (o1 / o0 - 1) * 100
        F["oq"] = F["oq"].replace([np.inf, -np.inf], np.nan); F.loc[tend - 14400 < m.t.min(), "oq"] = np.nan
        F["ls"] = asof(m, "count_long_short_ratio", tend); F.loc[tend < m.t.min(), "ls"] = np.nan
    else:
        F["oq"] = np.nan; F["ls"] = np.nan
    fp = os.path.join(H, "funding_BTCUSDT.csv.gz")
    if os.path.exists(fp):
        f = pd.read_csv(fp, usecols=["t", "last_funding_rate"]).sort_values("t")
        F["fr"] = asof(f, "last_funding_rate", tend) * 100; F.loc[tend < f.t.min(), "fr"] = np.nan
    else:
        F["fr"] = np.nan
    src = {"r_tq": F.tq.abs(), "r_td": F.td.abs(), "r_vr": F.vr, "r_vx": F.vx, "r_oq": F.oq.abs(),
           "r_fr": F.fr, "r_ls": F.ls}
    for k, s in src.items():
        F[k] = s.rolling(2880, min_periods=1440).rank(pct=True)
    rev = b.reversed.values; trend = b.trend.values
    rows = []
    for i in np.where(rev == 1)[0]:
        j = i + 1
        if j >= len(b) or rev[j] == 1:
            continue
        r = {k: (None if pd.isna(F.at[j, k]) else float(F.at[j, k])) for k in
             ("tq", "td", "vw", "vr", "vx", "rp", "mh", "ri", "oq", "fr", "ls",
              "r_tq", "r_td", "r_vr", "r_vx", "r_oq", "r_fr", "r_ls")}
        r.update({"flip_t": int(t[i]), "dot2_t": int(t[j]), "side": "L" if trend[i] == "up" else "S",
                  "close": float(c.iat[j])})
        rows.append(r)
    tab = pd.DataFrame(rows)
    if cache:
        tab.to_csv(cache, index=False)
    bars = {int(r.t): {"open": r.open, "high": r.high, "low": r.low, "close": r.close} for r in b.itertuples()}
    return tab, bars

def load_bars_hist(repo):
    H = os.path.join(repo, "data/history")
    parts = [pd.read_csv(os.path.join(H, f), usecols=["t", "open", "high", "low", "close"])
             for f in ("sar_history_BTCUSDT_15m_2019-2024.csv.gz", "sar_history_BTCUSDT_15m.csv.gz")
             if os.path.exists(os.path.join(H, f))]
    b = pd.concat(parts).drop_duplicates("t")
    b = b[b.t >= TS("2023-10-01")]
    return {int(r.t): {"open": r.open, "high": r.high, "low": r.low, "close": r.close} for r in b.itertuples()}

def pick(path, role=None):
    x = json.load(open(path)) if not open(path).read().lstrip().startswith("#") else None
    if x is None:
        txt = open(path).read(); x = json.loads(txt[txt.find("["):txt.rfind("]") + 1])
    if isinstance(x, list):
        if role:
            x = [v for v in x if v.get("role") == role] or x
        x = x[0]
    return x

def run(tab, bars, v, lo, hi, fee):
    ex = dict(DEFAULT); ex.update(v.get("exit", {}))
    out = {}
    for rec in tab.to_dict("records"):
        ft = int(rec["flip_t"])
        if not (lo <= ft < hi):
            continue
        rec = {k: (None if (isinstance(val, float) and np.isnan(val)) else val) for k, val in rec.items()}
        x = derived(rec)
        if not passes(x, v.get("filters", [])):
            out[ft] = 0.0
            continue
        side = x["side"] if v.get("direction", "flip") == "flip" else ("S" if x["side"] == "L" else "L")
        res = sim(bars, int(rec["dot2_t"]) + BAR, side, **ex)
        if res.get("status") == "closed":
            out[ft] = (res["gross"] - fee) / ex["sl"]
    return out

def summ(m, n_all):
    tr = [r for r in m.values() if r != 0.0]
    return {"candidates": n_all, "trades": len(tr), "sumR": round(sum(m.values()), 2),
            "meanR_per_candidate": round(sum(m.values()) / len(m), 4) if m else None,
            "meanR_per_trade": round(sum(tr) / len(tr), 4) if tr else None,
            "win": round(sum(1 for r in tr if r > 0) / len(tr), 3) if tr else None}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--variant", required=True)
    ap.add_argument("--champion", required=True)
    ap.add_argument("--period", required=True, choices=sorted(PERIODS))
    ap.add_argument("--cache")
    ap.add_argument("--alpha", type=float, default=0.10)
    a = ap.parse_args()
    tab, bars = build(a.repo, a.cache)
    if bars is None:
        bars = load_bars_hist(a.repo)
    lo, hi = (TS(s) for s in PERIODS[a.period])
    v = pick(a.variant); ch = pick(a.champion, "champion")
    n_all = int(((tab.flip_t >= lo) & (tab.flip_t < hi)).sum())
    res = {"period": a.period, "range": PERIODS[a.period], "variant": v.get("id"), "champion": ch.get("id")}
    for fee, lab in ((0.08, "fee008"), (0.04, "fee004")):
        mv = run(tab, bars, v, lo, hi, fee); mc = run(tab, bars, ch, lo, hi, fee)
        rv = dict(v); rv["direction"] = "flip"
        # random-side baseline on the same candidates the variant takes
        mr = {}
        ex = dict(DEFAULT); ex.update(v.get("exit", {}))
        for rec in tab.to_dict("records"):
            ft = int(rec["flip_t"])
            if ft in mv and mv[ft] != 0.0:
                r = sim(bars, int(rec["dot2_t"]) + BAR, rnd_side(ft), **ex)
                if r.get("status") == "closed":
                    mr[ft] = (r["gross"] - fee) / ex["sl"]
        mvt = {k: x for k, x in mv.items() if k in mr}
        res[lab] = {"variant": summ(mv, n_all), "champion": summ(mc, n_all),
                    "vs_champion": paired(mv, mc), "vs_random_on_taken": paired(mvt, mr)}
    m = res["fee008"]
    res["pass_at_alpha"] = a.alpha
    res["pass"] = bool(m["vs_champion"].get("n") and m["vs_champion"]["mean_diff_R"] > 0 and
                       m["vs_champion"]["p_one_sided"] < a.alpha and
                       m["vs_random_on_taken"].get("n") and m["vs_random_on_taken"]["mean_diff_R"] > 0)
    print(json.dumps(res, ensure_ascii=False, indent=1))

if __name__ == "__main__":
    main()
