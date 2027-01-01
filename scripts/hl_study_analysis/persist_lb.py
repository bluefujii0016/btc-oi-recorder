"""リーダーボードの12/26時点の成績で並べた人が、その後の1週間（1/2時点の week）にどうだったか。
python3 -I persist_lb.py OLD_LB_GZ NEW_LB_GZ
"""
import gzip
import json
import statistics as st
import sys

old = json.load(gzip.open(sys.argv[1]))["rows"]
new = {r["a"]: r for r in json.load(gzip.open(sys.argv[2]))["rows"]}


def g(r, w, k):
    return r["p"].get(w, {}).get(k, 0.0)


pool = [r for r in old if r["av"] >= 10_000 and g(r, "month", "vlm") >= r["av"]]  # 実際に取引している人
print("pool (12/26, av>=10k, month vlm>=av):", len(pool))
for key in ("roi", "pnl"):
    pool.sort(key=lambda r: -g(r, "month", key))
    n = len(pool)
    print(f"\n== 12/26 の1か月 {key} で10分位 → 1/2 の1週間 ROI")
    print("decile  n  found  med_week_roi  mean_week_roi(clip±1)  share>0  med_month_roi_at_1226")
    for d in range(10):
        seg = pool[d * n // 10:(d + 1) * n // 10]
        fw = [new[r["a"]] for r in seg if r["a"] in new]
        wr = [g(x, "week", "roi") for x in fw]
        wrc = [max(-1, min(1, x)) for x in wr]
        print(d + 1, len(seg), len(fw), round(st.median(wr), 4) if wr else None, round(st.mean(wrc), 4) if wrc else None,
              round(sum(1 for x in wr if x > 0) / len(wr), 3) if wr else None,
              round(st.median(g(r, "month", "roi") for r in seg), 3))
    top = pool[:100]
    fw = [new[r["a"]] for r in top if r["a"] in new]
    wr = [g(x, "week", "roi") for x in fw]
    print(f"top100 by month {key}: found {len(fw)}/100, week roi median {st.median(wr):.4f}, share>0 {sum(1 for x in wr if x>0)/len(wr):.2f}")
# 順位の相関（スピアマン）
import math
common = [r for r in pool if r["a"] in new]
xs = [g(r, "month", "roi") for r in common]
ys = [g(new[r["a"]], "week", "roi") for r in common]


def rank(v):
    o = sorted(range(len(v)), key=lambda i: v[i])
    rk = [0] * len(v)
    for j, i in enumerate(o):
        rk[i] = j
    return rk


rx, ry = rank(xs), rank(ys)
n = len(rx)
mx = my = (n - 1) / 2
cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
sd = math.sqrt(sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry))
print("\nspearman(month roi 12/26, week roi 1/2) =", round(cov / sd, 4), "n=", n)
