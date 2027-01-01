"""資金調達の受け取り（現物ロング＋無期限ショート、同じ数量）を個人が真似した場合の試算。
python3 -I carry.py RUN_DIR
- 1時間ごとの資金調達率（Hyperliquid）を使う。ショートは正の率の時に受け取る。
- 建てる・閉じる時に 現物とperpの両方で手数料（perp テイカー0.045%、現物テイカー0.07%、各往復）を払う。
- 規則: 直近 LOOKBACK 時間の平均率が閾値を超えたら建て、下回ったら閉じる（その時点までのデータだけで判断）。
- 前半を探索、後半を確認に分ける。
"""
import gzip
import json
import os
import statistics as st
import sys

RUN = sys.argv[1]
fh = json.load(gzip.open(os.path.join(RUN, "market", "funding_hist.json.gz")))
PERP_FEE = 0.00045
SPOT_FEE = 0.0007
ROUND = 2 * (PERP_FEE + SPOT_FEE)  # 建てて閉じる1回分


def run(rates, lookback, thr_apr):
    thr = thr_apr / (24 * 365)
    pos = 0
    pnl = 0.0
    trades = 0
    held = 0
    for i in range(len(rates)):
        if i >= lookback:
            avg = sum(rates[i - lookback:i]) / lookback
            want = 1 if avg > thr else 0
            if want != pos:
                pnl -= ROUND / 2
                trades += 1
                pos = want
        if pos:
            pnl += rates[i]  # 次の1時間の受け取り（ショート側）
            held += 1
    return pnl, trades, held


print("coin hours  mean_apr  share_pos | always-on net APR | best rule on first half -> second half")
for coin, rows in sorted(fh.items(), key=lambda kv: kv[0]):
    rates = [r[1] for r in sorted(rows)]
    if len(rates) < 24 * 60:
        continue
    n = len(rates)
    yrs = n / (24 * 365)
    mean_apr = st.mean(rates) * 24 * 365
    always = (sum(rates) - ROUND) / yrs
    h = n // 2
    best = None
    for lb in (24, 72, 168):
        for thr in (0.05, 0.10, 0.20, 0.30):
            p, t, held = run(rates[:h], lb, thr)
            if best is None or p > best[0]:
                best = (p, lb, thr, t, held)
    p2, t2, held2 = run(rates[h:], best[1], best[2])
    apr2 = p2 / ((n - h) / (24 * 365))
    print(f"{coin:10s} {n:5d} {mean_apr*100:7.1f}% {sum(1 for x in rates if x>0)/n:5.2f} | {always*100:6.1f}% | "
          f"lb={best[1]} thr={best[2]:.2f} -> 2nd half APR {apr2*100:6.1f}% trades={t2} held={held2/(n-h):.2f}")
