"""上位アドレスの建玉を遅れて真似したらどうなるか（15分足、手数料・資金調達込み）。
python3 -I copysim.py RUN_DIR FEATURES_CSV OUT_CSV
各アドレス・各15分足について、その人の建玉（名目額÷口座残高）を L 本遅れで持つ。
L=0 はその人の足ごとの成績（真似の上限）、L=1 は15分遅れ、L=4 は1時間遅れ。
"""
import bisect
import csv
import gzip
import json
import os
import sys
from collections import defaultdict

RUN, FEAT, OUT = sys.argv[1:4]
BAR = 900_000
candles = json.load(gzip.open(os.path.join(RUN, "market", "candles_15m.json.gz")))
fhist = json.load(gzip.open(os.path.join(RUN, "market", "funding_hist.json.gz")))
TAKER = 0.00045
SLIP = {"BTC": 0.0001, "ETH": 0.0001}
SLIP_DEFAULT = 0.0005
LEV_CAP = 10.0
LAGS = (0, 1, 4)

close = {}
bar_index = None
for c, rows in candles.items():
    close[c] = {int(r[0]): r[4] for r in rows}
all_bars = sorted(set(t for c in ("BTC", "ETH") for t in close.get(c, {})))
funding = {}
for c, rows in fhist.items():
    d = {}
    for t, rate, _ in rows:
        d[(int(t) // 3600_000) * 3600_000] = rate
    funding[c] = d

feat = {r["a"]: r for r in csv.DictReader(open(FEAT))}


def av_series(rec):
    pf = rec.get("portfolio") or []
    pts = []
    for item in pf:
        if isinstance(item, list) and item[0] in ("month", "allTime"):
            for t, v in item[1].get("accountValueHistory", []):
                pts.append((int(t), float(v)))
    pts.sort()
    return pts


def av_at(pts, t):
    if not pts:
        return None
    i = bisect.bisect_right(pts, (t, float("inf"))) - 1
    if i < 0:
        return pts[0][1]
    return pts[i][1]


def simulate(rec, t_from=None, t_to=None):
    fills = [x for x in (rec.get("fills") or []) if x[1] in close and x[9] not in (5, 6, 9)]
    if not fills:
        return None
    pts = av_series(rec)
    span0 = fills[0][0]
    bars = [t for t in all_bars if t >= span0 - span0 % BAR + BAR]
    if t_from:
        bars = [t for t in bars if t >= t_from]
    if t_to:
        bars = [t for t in bars if t < t_to]
    if len(bars) < 20:
        return None
    # 銘柄ごとの建玉（足の終わり時点）
    bycoin = defaultdict(list)
    for x in fills:
        bycoin[x[1]].append(x)
    expo = defaultdict(dict)  # bar_t -> coin -> exposure
    for coin, fl in bycoin.items():
        ts = [x[0] for x in fl]
        cl = close[coin]
        for t in bars:
            tend = t + BAR  # 足の終わり
            i = bisect.bisect_right(ts, tend) - 1
            if i < 0:
                pos = fl[0][5]  # 最初の約定の前の建玉
            else:
                x = fl[i]
                pos = x[5] + x[4] * x[3]
            if abs(pos) < 1e-12:
                continue
            px = cl.get(t)
            av = av_at(pts, tend)
            if not px or not av or av <= 0:
                continue
            expo[t][coin] = pos * px / av
    # 総レバ上限
    for t, d in expo.items():
        g = sum(abs(v) for v in d.values())
        if g > LEV_CAP:
            for c in d:
                d[c] *= LEV_CAP / g
    res = {}
    for L in LAGS:
        ret = cost = fund = 0.0
        prev = {}
        active = 0
        for k in range(L, len(bars) - 1):
            t_obs = bars[k - L]
            t = bars[k]
            t_next = bars[k + 1]
            if t_next - t != BAR:
                continue
            e = expo.get(t_obs, {})
            for c in set(e) | set(prev):
                de = abs(e.get(c, 0.0) - prev.get(c, 0.0))
                if de:
                    cost += de * (TAKER + SLIP.get(c, SLIP_DEFAULT))
            if e:
                active += 1
            for c, v in e.items():
                p0 = close[c].get(t)
                p1 = close[c].get(t_next)
                if p0 and p1:
                    ret += v * (p1 / p0 - 1)
                if (t_next % 3600_000) == 0:
                    fund -= v * funding.get(c, {}).get(t_next - 3600_000, 0.0)
            prev = e
        res[L] = (ret, cost, fund, active)
    return {"bars": len(bars), "res": res}


out = []
acc_dir = os.path.join(RUN, "accounts")
T_COH = 1798251300 * 1000  # cohort_20261226 を選んだ後
mid_split = None
if all_bars:
    mid_split = all_bars[len(all_bars) // 2] // BAR * BAR
for fn in sorted(os.listdir(acc_dir)):
    a = fn.split(".")[0]
    fr = feat.get(a)
    if not fr or not fr.get("type", "").startswith(("dir_", "hf_taker", "funding_carry", "market_maker", "position")):
        continue
    rec = json.load(gzip.open(os.path.join(acc_dir, fn)))
    row = {"a": a, "groups": fr["groups"], "type": fr["type"], "focus": fr.get("focus", "")}
    for tag, tf, tt in (("all", None, None), ("h1", None, mid_split), ("h2", mid_split, None), ("coh", T_COH, None)):
        s = simulate(rec, tf, tt)
        if not s:
            continue
        row[f"{tag}_bars"] = s["bars"]
        for L, (ret, cost, fund, active) in s["res"].items():
            row[f"{tag}_L{L}_gross"] = round(ret, 6)
            row[f"{tag}_L{L}_net"] = round(ret - cost + fund, 6)
            row[f"{tag}_L{L}_cost"] = round(cost, 6)
            row[f"{tag}_L{L}_fund"] = round(fund, 6)
            row[f"{tag}_L{L}_active"] = active
    out.append(row)
    print(a, row.get("all_L0_gross"), row.get("all_L1_net"), flush=True)

keys = []
for r in out:
    for k in r:
        if k not in keys:
            keys.append(k)
with open(OUT, "w", newline="") as fo:
    w = csv.DictWriter(fo, fieldnames=keys)
    w.writeheader()
    w.writerows(out)
print("mid_split", mid_split)
