#!/usr/bin/env python3
"""ループ6「曜日効果」評価スクリプト(確定版) 2026-12-11

事前登録 data/loop/F-DOW/prereg_20261211_DOW.md とセットで使う。
**事前登録のコミットが済むまで、実データでの `evaluate` は実行しない。**

モード:
  selftest                 合成データで集計・判定ロジックを確認する(実データを読まない)
  count <csv.gz>           成績に関係しない情報だけを出す(日数、足の欠損、ハッシュ)
  evaluate <csv.gz> --prereg-commit <sha>
                           本評価。1回だけ実行する。コミットのハッシュを必ず渡す
"""
import sys, gzip, hashlib, math
from datetime import date, timedelta
import numpy as np
import pandas as pd
from scipy import stats

EXPECTED_SHA256 = "4e229f64c26cd49a3c73a5648c36fca8ef399625d35177c27ff57a6558ac70f8"
TZ_OFFSET_SEC = 9 * 3600            # 曜日の区切り: JST(UTC+9)。00:00 JST = 前日15:00 UTC
EVAL_START = date(2025, 10, 1)      # 未見の期間の始まり(探索期間の曜日別リターンは閲覧済みのため使わない)
EVAL_END = date(2026, 5, 21)        # 観測日記169件の対象期間開始(2026-05-22 JST)の前日
SPLIT = date(2026, 1, 25)           # 評価期間の前半/後半の境界(233日を116日/117日に分ける)
BARS_PER_DAY = 96
FEE_ROUNDTRIP = 0.0005              # 往復0.05%(リポジトリの既定)
ALPHA = 0.05
SUN, WED, THU = 6, 2, 3
WD = ["月", "火", "水", "木", "金", "土", "日"]


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load_bars(path):
    return pd.read_csv(path, usecols=["t", "open", "close"])


def daily_returns(bars, offset_sec):
    """15分足から、offset_sec で区切った暦日ごとの単純リターン(終値/始値-1)を作る。
    96本そろった日だけを返す。"""
    b = bars.sort_values("t")
    day = (b["t"] + offset_sec) // 86400
    g = b.groupby(day)
    d = pd.DataFrame({"n": g.size(), "open": g["open"].first(), "close": g["close"].last()})
    d.index = [date(1970, 1, 1) + timedelta(days=int(k)) for k in d.index]
    d["ret"] = d["close"] / d["open"] - 1.0
    return d


def restrict(d, start=EVAL_START, end=EVAL_END):
    return d[(d.index >= start) & (d.index <= end)]


def one_vs_rest(d, wd, alternative):
    x = d[[k.weekday() == wd for k in d.index]]["ret"].to_numpy()
    y = d[[k.weekday() != wd for k in d.index]]["ret"].to_numpy()
    t = stats.ttest_ind(x, y, equal_var=False, alternative=alternative)
    return dict(n=len(x), n_rest=len(y), mean=x.mean(), mean_rest=y.mean(),
                diff=x.mean() - y.mean(), p=t.pvalue, up_rate=(x > 0).mean())


def judge(d):
    """主仮説の判定。返り値: (合格bool, 詳細dict)"""
    full = one_vs_rest(d, SUN, "greater")
    pre = one_vs_rest(d[d.index < SPLIT], SUN, "greater")
    post = one_vs_rest(d[d.index >= SPLIT], SUN, "greater")
    c1 = full["p"] < ALPHA
    c2 = full["mean"] - FEE_ROUNDTRIP > 0
    c3 = pre["diff"] > 0 and post["diff"] > 0
    return (c1 and c2 and c3), dict(full=full, pre=pre, post=post, c1=c1, c2=c2, c3=c3)


def fmt(r):
    return (f"n={r['n']} 平均{r['mean']*100:+.3f}% 他曜日{r['mean_rest']*100:+.3f}% "
            f"差{r['diff']*100:+.3f}% p={r['p']:.4f} 上昇率{r['up_rate']*100:.0f}%")


def check_days(d):
    exp = (EVAL_END - EVAL_START).days + 1
    bad = d[d["n"] != BARS_PER_DAY]
    return exp, len(d), len(bad)


# ---------------- モード ----------------
def mode_count(path):
    h = sha256(path)
    print(f"SHA-256 {h} {'一致' if h == EXPECTED_SHA256 else '**不一致**'}")
    bars = load_bars(path)
    day = (bars["t"] + TZ_OFFSET_SEC) // 86400
    n = day.value_counts()
    n.index = [date(1970, 1, 1) + timedelta(days=int(k)) for k in n.index]
    n = n[(n.index >= EVAL_START) & (n.index <= EVAL_END)]
    exp = (EVAL_END - EVAL_START).days + 1
    print(f"評価期間 {EVAL_START}〜{EVAL_END}(JST) 暦日{exp} / データあり{len(n)} / 96本でない日{(n != BARS_PER_DAY).sum()}")
    for w in range(7):
        print(f"  {WD[w]}: {sum(1 for k in n.index if k.weekday() == w)}日")
    # 価格・リターンは計算しない


def mode_evaluate(path, commit):
    h = sha256(path)
    if h != EXPECTED_SHA256:
        sys.exit(f"データのハッシュが不一致: {h}")
    print(f"事前登録コミット: {commit}")
    bars = load_bars(path)
    d = restrict(daily_returns(bars, TZ_OFFSET_SEC))
    exp, got, bad = check_days(d)
    print(f"日数 期待{exp} 取得{got} 不完全{bad}")
    if got != exp or bad:
        sys.exit("日数が想定と違うため中止(事前登録4章)")
    ok, r = judge(d)
    print("== 主仮説: 日曜(JST)の日次リターンは他の6曜日より高い ==")
    print(" 全期間 ", fmt(r["full"]))
    print(" 前半       ", fmt(r["pre"]))
    print(" 後半       ", fmt(r["post"]))
    print(f" 条件1 p<{ALPHA}: {r['c1']}  条件2 日曜平均-手数料>0: {r['c2']}  条件3 前後半とも差>0: {r['c3']}")
    print(f" 判定: {'合格' if ok else '不合格'}")
    print("== 参考(判定に使わない) ==")
    for wd in (WED, THU):
        print(f" {WD[wd]}曜 vs 他(両側)", fmt(one_vs_rest(d, wd, "two-sided")))
    sun = d[[k.weekday() == SUN for k in d.index]]["ret"]
    rest = d[[k.weekday() != SUN for k in d.index]]["ret"]
    print(f" 日曜 Mann-Whitney(片側) p={stats.mannwhitneyu(sun, rest, alternative='greater').pvalue:.4f}")
    s = sun.sort_values().iloc[5:-5]
    print(f" 日曜 上下5日除外の平均 {s.mean()*100:+.3f}%")
    du = restrict(daily_returns(bars, 0))
    print(" UTC区切りの日曜 vs 他", fmt(one_vs_rest(du, SUN, "greater")))
    for w in range(7):
        x = d[[k.weekday() == w for k in d.index]]["ret"]
        print(f"  {WD[w]}: n={len(x)} 平均{x.mean()*100:+.3f}% SD{x.std()*100:.2f}% 上昇率{(x>0).mean()*100:.0f}%")


def synth_bars(sunday_drift, seed, sd_bar=0.0025):
    """評価期間を含む合成15分足。JSTの日曜の足だけに drift を上乗せする。"""
    rng = np.random.default_rng(seed)
    t0 = 1727740800                      # 2024-10-01 00:00 UTC
    n = BARS_PER_DAY * 640
    t = t0 + 900 * np.arange(n)
    wd = np.array([(date(1970, 1, 1) + timedelta(days=int(k))).weekday()
                   for k in (t + TZ_OFFSET_SEC) // 86400])
    r = rng.normal(0, sd_bar, n) + np.where(wd == SUN, sunday_drift / BARS_PER_DAY, 0.0)
    close = 60000 * np.exp(np.cumsum(r))
    open_ = np.concatenate([[60000.0], close[:-1]])
    return pd.DataFrame({"t": t, "open": open_, "close": close})


def mode_selftest():
    # 1) 曜日の区切り: 2024-10-06(日)JST は 2024-10-05 15:00 UTC 〜 2024-10-06 14:45 UTC 開始の足
    t = 1727740800 + 900 * np.arange(BARS_PER_DAY * 10)
    bars = pd.DataFrame({"t": t, "open": 100.0, "close": 100.0})
    sun_start = int(pd.Timestamp("2024-10-05 15:00", tz="UTC").timestamp())
    sun_end = int(pd.Timestamp("2024-10-06 14:45", tz="UTC").timestamp())
    bars.loc[bars.t == sun_start, "open"] = 50.0
    bars.loc[bars.t == sun_end, "close"] = 75.0
    d = daily_returns(bars, TZ_OFFSET_SEC)
    assert date(2024, 10, 6).weekday() == SUN
    assert abs(d.loc[date(2024, 10, 6), "ret"] - 0.5) < 1e-12, d.loc[date(2024, 10, 6)]
    assert d.loc[date(2024, 10, 6), "n"] == BARS_PER_DAY
    assert d.loc[date(2024, 10, 1), "n"] == 60          # 09:00 JST 開始のため不完全
    du = daily_returns(bars, 0)
    assert abs(du.loc[date(2024, 10, 6), "ret"]) < 1e-12   # UTC区切りでは別の日に入る
    print("区切りテスト OK")
    # 2) 期間と日数
    d = restrict(daily_returns(synth_bars(0.0, 1), TZ_OFFSET_SEC))
    exp, got, bad = check_days(d)
    assert (exp, got, bad) == (233, 233, 0), (exp, got, bad)
    assert sum(k.weekday() == SUN for k in d.index) == 33
    print("日数テスト OK (233日, 日曜33日)")
    # 3) 判定: 効果なしなら合格率≒5%以下、大きな効果ならほぼ合格
    for drift, label in ((0.0, "効果なし"), (0.015, "日曜+1.5%")):
        passes = sum(judge(restrict(daily_returns(synth_bars(drift, s), TZ_OFFSET_SEC)))[0]
                     for s in range(200))
        print(f"{label}: 200回中 合格 {passes}")
        if drift == 0.0:
            assert passes <= 20
        else:
            assert passes >= 100
    print("selftest 完了(実データは読んでいない)")


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    if a[0] == "selftest":
        mode_selftest()
    elif a[0] == "count" and len(a) == 2:
        mode_count(a[1])
    elif a[0] == "evaluate" and len(a) == 4 and a[2] == "--prereg-commit":
        mode_evaluate(a[1], a[3])
    else:
        sys.exit(__doc__)
