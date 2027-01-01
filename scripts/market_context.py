"""2点目の通知に添える地合いの数値（生の値だけ。判定はしない）。

Coinalyze の Binance BTCUSDT無期限（BTCUSDT_PERP.A）から、転換後2本目の足の確定時点までに出ていた値だけを使う。
  tq: 4時間の価格変化%     td: 24時間の価格変化%     rp: 7日レンジ内の位置%
  vw: 24時間VWAPからの乖離%  vr: 直近4時間の出来高 ÷ その前24時間の4時間平均
  vx: 直近4時間の値幅 ÷ その前24時間の4時間平均     oq: 4時間のOI変化%（ドル建て）
  mh: 4時間足MACD(12,26,9)ヒストグラム（確定した4時間足）   ri: 4時間足RSI(14)（同）
  fr: 直近のファンディング（Coinalyzeの値そのまま）   ls: ロング/ショート比率（sar_tracker と同じ取得）
  bu/bm/bl: 4時間足ボリンジャーバンド(20, 2σ)の上限/中心/下限（確定した4時間足）   wh/wl: 7日の高値/安値
取れなかった値は入れない（推定で埋めない）。
r_* は直近30日の中での順位（下の rank_series）。
"""
import csv
import json
import os
import sys
import time

import requests

BASE = "https://api.coinalyze.net/v1"
SYMBOL = "BTCUSDT_PERP.A"
BAR = 900
H4 = 4 * 3600


def _hist(path, api_key, interval, frm, to, extra=None):
    params = {"symbols": SYMBOL, "interval": interval, "from": int(frm), "to": int(to)}
    params.update(extra or {})
    r = requests.get(f"{BASE}/{path}", params=params, headers={"api_key": api_key}, timeout=30)
    r.raise_for_status()
    d = r.json()
    if not d or "history" not in d[0]:
        return []
    return sorted(d[0]["history"], key=lambda x: x["t"])


def _ema(xs, n):
    k, out = 2 / (n + 1), []
    for x in xs:
        out.append(x if not out else out[-1] + k * (x - out[-1]))
    return out


def macd_hist(closes):
    if len(closes) < 35:
        return None
    macd = [a - b for a, b in zip(_ema(closes, 12), _ema(closes, 26))]
    sig = _ema(macd, 9)
    return macd[-1] - sig[-1]


def rsi(closes, n=14):
    if len(closes) < n + 1:
        return None
    gains = [max(closes[i] - closes[i - 1], 0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0) for i in range(1, len(closes))]
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for g, l in zip(gains[n:], losses[n:]):
        ag, al = (ag * (n - 1) + g) / n, (al * (n - 1) + l) / n
    if al == 0:
        return 100.0
    return 100 - 100 / (1 + ag / al)


def from_bars(b15, b4h, oi15, fund, t_end):
    """取得済みの系列から値を作る（テスト用に分けてある）。t_end は2点目の足が閉じた時刻。"""
    out = {}
    b = [x for x in b15 if x["t"] + BAR <= t_end]
    if len(b) >= 17:
        c = float(b[-1]["c"])
        out["tq"] = (c / float(b[-17]["c"]) - 1) * 100
        if len(b) >= 97:
            out["td"] = (c / float(b[-97]["c"]) - 1) * 100
            last = b[-96:]
            pv = sum((float(x["h"]) + float(x["l"]) + float(x["c"])) / 3 * float(x.get("v") or 0) for x in last)
            vv = sum(float(x.get("v") or 0) for x in last)
            if vv > 0:
                out["vw"] = (c / (pv / vv) - 1) * 100
        if len(b) >= 16 * 7:
            wins = [b[len(b) - 16 * (i + 1): len(b) - 16 * i] for i in range(7)]  # wins[0] が直近4時間
            vols = [sum(float(x.get("v") or 0) for x in w) for w in wins]
            rngs = [max(float(x["h"]) for x in w) - min(float(x["l"]) for x in w) for w in wins]
            if sum(vols[1:]) > 0:
                out["vr"] = vols[0] / (sum(vols[1:]) / 6)
            if sum(rngs[1:]) > 0:
                out["vx"] = rngs[0] / (sum(rngs[1:]) / 6)
        if len(b) >= 672:
            w = b[-672:]
            hi, lo = max(float(x["h"]) for x in w), min(float(x["l"]) for x in w)
            out["wh"], out["wl"] = hi, lo
            if hi > lo:
                out["rp"] = (c - lo) / (hi - lo) * 100
    h = [float(x["c"]) for x in b4h if x["t"] + H4 <= t_end]
    m = macd_hist(h)
    if m is not None:
        out["mh"] = m
    r = rsi(h)
    if r is not None:
        out["ri"] = r
    if len(h) >= 20:
        w = h[-20:]
        mid = sum(w) / 20
        sd = (sum((x - mid) ** 2 for x in w) / 20) ** 0.5
        out["bu"], out["bm"], out["bl"] = mid + 2 * sd, mid, mid - 2 * sd
    o = [x for x in oi15 if x["t"] + BAR <= t_end]
    if len(o) >= 17 and float(o[-17]["c"]) > 0:
        out["oq"] = (float(o[-1]["c"]) / float(o[-17]["c"]) - 1) * 100
    f = [x for x in fund if x["t"] <= t_end]
    if f:
        out["fr"] = float(f[-1]["c"])
    nd = {"tq": 3, "td": 3, "rp": 1, "vw": 3, "vr": 2, "vx": 2, "oq": 3, "mh": 1, "ri": 1, "fr": 5,
          "bu": 1, "bm": 1, "bl": 1, "wh": 1, "wl": 1}
    return {k: round(v, nd[k]) for k, v in out.items()}


# ---- 直近30日の中での順位（生の値。判定はしない） ----
# r_tq: |4時間の価格変化|  r_vr: 出来高比  r_vx: 値幅比  r_oq: |4時間のOI変化|  r_fr: ファンディング
# r_ls: ロング/ショート比率  r_td: |24時間の価格変化|
# それぞれ、2点目の足を含む直近30日（15分足2,880本）の同じ値の中での順位（0〜1、同じ値は平均の順位）。
# 窓の半分（1,440本）に満たないときは入れない。
RANK_DAYS = 30
RANK_N = RANK_DAYS * 96
RANK_MIN = RANK_N // 2
RAW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "liqzone", "raw")
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "sar_log.jsonl")


def _read_raw(kind, t0, t1):
    """data/liqzone/raw/<kind>/YYYY-MM-DD.csv の [t0, t1) の行。同じ t は後の行を使う。"""
    rows = {}
    d = t0 - t0 % 86400
    while d < t1:
        p = os.path.join(RAW_DIR, kind, time.strftime("%Y-%m-%d", time.gmtime(d)) + ".csv")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    try:
                        t = int(r["t"])
                    except (KeyError, ValueError):
                        continue
                    if t0 <= t < t1:
                        rows[t] = r
        d += 86400
    return rows


def _ls_log(t0, t1):
    out = {}
    if not os.path.exists(LOG_PATH):
        return out
    with open(LOG_PATH, encoding="utf-8") as f:
        for line in f:
            if '"ls_ratio"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t, v = o.get("t"), o.get("ls_ratio")
            if v is not None and t is not None and t0 <= int(t) < t1:
                out[int(t)] = float(v)
    return out


def pct_rank(vals, x):
    """vals（x を含む）の中での x の順位を 0〜1 で。同じ値は平均の順位（pandas の rank(pct=True) と同じ）。"""
    lt = sum(1 for v in vals if v < x)
    eq = sum(1 for v in vals if v == x)
    return (lt + (eq + 1) / 2) / len(vals)


def rank_series(t_end, b15_recent, oi15_recent, fund, ls_now=None):
    """2点目の足（t_end - 900 に始まる足）までの15分足の系列を作り、順位を返す。
    過去分はこのリポジトリの data/liqzone/raw（Coinalyze の5分足）、直近は取得した15分足で上書きする。"""
    last = t_end - BAR
    first = last - (RANK_N + 16 * 7 + 8) * BAR
    o5 = _read_raw("ohlcv_5m", first, t_end)
    i5 = _read_raw("oi_5m", first, t_end)
    bars, oi = {}, {}
    grp = {}
    for t, r in o5.items():
        grp.setdefault(t - t % BAR, []).append((t, r))
    for b, xs in grp.items():
        if len(xs) != 3:
            continue
        xs.sort()
        try:
            bars[b] = {"h": max(float(r["h"]) for _, r in xs), "l": min(float(r["l"]) for _, r in xs),
                       "c": float(xs[-1][1]["c"]), "v": sum(float(r["vol_btc"]) for _, r in xs)}
        except (KeyError, ValueError):
            continue
    ogrp = {}
    for t, r in i5.items():
        ogrp.setdefault(t - t % BAR, []).append((t, r))
    for b, xs in ogrp.items():
        xs.sort()
        try:
            if b in bars:
                oi[b] = float(xs[-1][1]["oi_btc"]) * bars[b]["c"]  # ドル建て（取得した15分足のOIもドル建て）
        except (KeyError, ValueError):
            continue
    for x in b15_recent:
        t = int(x["t"])
        if first <= t <= last:
            bars[t] = {"h": float(x["h"]), "l": float(x["l"]), "c": float(x["c"]), "v": float(x.get("v") or 0)}
    for x in oi15_recent:
        t = int(x["t"])
        if first <= t <= last:
            oi[t] = float(x["c"])
    ls = _ls_log(first, t_end)
    if ls_now is not None:
        ls[last] = float(ls_now)
    fts = [(int(x["t"]), float(x["c"])) for x in fund]
    ts = list(range(first, last + BAR, BAR))
    n = len(ts)
    B = [bars.get(t) for t in ts]
    O = [oi.get(t) for t in ts]

    def chg(arr, i, k):
        if i - k < 0 or arr[i] is None or arr[i - k] is None or arr[i - k] == 0:
            return None
        return (arr[i] / arr[i - k] - 1) * 100
    C = [b["c"] if b else None for b in B]
    v16, r16 = [None] * n, [None] * n
    for i in range(15, n):
        w = B[i - 15:i + 1]
        if all(w):
            v16[i] = sum(b["v"] for b in w)
            r16[i] = max(b["h"] for b in w) - min(b["l"] for b in w)

    def ratio(arr, i):
        if arr[i] is None or i - 96 < 0:
            return None
        prev = [arr[i - 16 * k] for k in range(1, 7)]
        if any(p is None for p in prev) or sum(prev) <= 0:
            return None
        return arr[i] / (sum(prev) / 6)
    fi, fcur = 0, None
    feat = {k: [None] * n for k in ("tq", "vr", "vx", "oq", "fr", "ls", "td")}
    for i, t in enumerate(ts):
        te = t + BAR
        while fi < len(fts) and fts[fi][0] <= te:
            fcur = fts[fi][1]
            fi += 1
        x = chg(C, i, 16)
        feat["tq"][i] = abs(x) if x is not None else None
        x = chg(C, i, 96)
        feat["td"][i] = abs(x) if x is not None else None
        feat["vr"][i] = ratio(v16, i)
        feat["vx"][i] = ratio(r16, i)
        x = chg(O, i, 16)
        feat["oq"][i] = abs(x) if x is not None else None
        feat["fr"][i] = fcur
        feat["ls"][i] = ls.get(t)
    out = {}
    for k, arr in feat.items():
        x = arr[-1]
        if x is None:
            continue
        w = [v for v in arr[-RANK_N:] if v is not None]
        if len(w) >= RANK_MIN:
            out["r_" + k] = round(pct_rank(w, x), 3)
    return out


def ma200(t_end, b15_recent):
    """t_end までに閉じた足の終値で、15分足と1時間足の200本単純移動平均。
    過去分は data/liqzone/raw の5分足、直近は取得した15分足で上書きする。200本そろわない時間足は入れない。"""
    first = t_end - 200 * 3600 - 2 * 3600
    o5 = _read_raw("ohlcv_5m", first, t_end)
    c5 = {}
    for t, r in o5.items():
        try:
            c5[t] = float(r["c"])
        except (KeyError, ValueError):
            continue
    # 15分足の終値 = その15分の最後の5分足の終値（3本そろった足だけ）
    c15 = {}
    for b in range(first - first % BAR, t_end, BAR):
        if all((b + k * 300) in c5 for k in range(3)):
            c15[b] = c5[b + 600]
    for x in b15_recent:
        t = int(x["t"])
        if first <= t and t + BAR <= t_end:
            c15[t] = float(x["c"])
    out = {}
    last15 = t_end - BAR
    xs = [c15.get(last15 - k * BAR) for k in range(200)]
    if all(v is not None for v in xs):
        out["ma15"] = round(sum(xs) / 200, 1)
    # 1時間足の終値 = その1時間の最後の15分足の終値。t_end までに閉じた1時間足だけ
    last1h = t_end - t_end % 3600 - 3600
    xs = [c15.get(last1h - k * 3600 + 3 * BAR) for k in range(200)]
    if all(v is not None for v in xs):
        out["ma1h"] = round(sum(xs) / 200, 1)
    return out


def candle_bars(t_end, b15_recent, n15=40, n1h=40):
    """t_end までに閉じた15分足と1時間足（o,h,l,c）を古い順に返す。5分足は data/liqzone/raw、直近は取得した15分足で上書き。
    途中が欠けていれば、欠けた所より後ろだけを返す。"""
    first = t_end - max((n1h + 2) * 3600, (n15 + 4) * BAR)
    o5 = _read_raw("ohlcv_5m", first, t_end)
    b5 = {}
    for t, r in o5.items():
        try:
            b5[t] = {k: float(r[k]) for k in ("o", "h", "l", "c")}
        except (KeyError, ValueError):
            continue
    def agg(xs):
        return {"o": xs[0]["o"], "h": max(x["h"] for x in xs), "l": min(x["l"] for x in xs), "c": xs[-1]["c"]}
    b15 = {}
    for b in range(first - first % BAR, t_end - BAR + 1, BAR):
        xs = [b5.get(b + k * 300) for k in range(3)]
        if all(xs):
            b15[b] = agg(xs)
    for x in b15_recent:
        t = int(x["t"])
        if first <= t and t + BAR <= t_end:
            try:
                b15[t] = {k: float(x[k]) for k in ("o", "h", "l", "c")}
            except (KeyError, ValueError):
                pass
    def run(ts, src):  # ts は新しい順。新しい方から欠けるまで取り、古い順にして返す
        out = []
        for t in ts:
            if t not in src:
                break
            out.append(src[t])
        return list(reversed(out))
    last15 = t_end - BAR
    s15 = run([last15 - k * BAR for k in range(n15)], b15)
    b1h = {}
    last1h = t_end - t_end % 3600 - 3600
    for k in range(n1h):
        h0 = last1h - k * 3600
        xs = [b15.get(h0 + j * BAR) for j in range(4)]
        if all(xs):
            b1h[h0] = agg(xs)
    s1h = run([last1h - k * 3600 for k in range(n1h)], b1h)
    return s15, s1h


def candle_context(t_end, b15_recent):
    """ローソク足の型（記録用、candle_patterns の定義）。pat15/pat1h は見つかった型のビット、20本未満なら入れない。
    あとで確かめられるよう、最後の5本の足も残す（通知のリンクには入れない）。"""
    import candle_patterns as cp
    import chart_shapes as cs
    s15, s1h = candle_bars(t_end, b15_recent, n15=cs.N)
    out = {"pat_version": cp.VERSION}
    for key, bars in (("15", s15), ("1h", s1h)):
        if len(bars) >= 20:
            out["pat" + key] = cp.mask(cp.detect(bars))
            out["bars" + key + "_last5"] = [[round(b[k], 1) for k in ("o", "h", "l", "c")] for b in bars[-5:]]
    # チャートの形（直近96本の15分足の山と谷、chart_shapes の定義）。96本そろわなければ入れない
    if len(s15) >= cs.N:
        out["shp"] = cs.mask(cs.detect(s15))
        out["shp_version"] = cs.VERSION
        # 形ごとの時刻（済んだ形を抜けた順、収束中は最後）。[形, 始まりの足の開始UTC, 終わりの足の確定UTC, 済んだ=1]
        seq = cs.detect_seq(s15)
        out["shp_seq"] = [[x["k"], t_end - (cs.N - x["i0"]) * 900, t_end - (cs.N - 1 - x["i1"]) * 900, 1 if x["done"] else 0] for x in seq]
        out["shp_code"] = cs.seq_code(seq)
    return out


def market_context(dot2_bar_t, api_key, ls_ratio=None):
    """dot2_bar_t は2点目の足の開始時刻。失敗した項目は入れずに返す。"""
    t_end = dot2_bar_t + BAR
    got = {}
    for key, args in (("b15", ("ohlcv-history", "15min", t_end - 8 * 86400 - 3600)),
                      ("b4h", ("ohlcv-history", "4hour", t_end - 45 * 86400)),
                      ("oi15", ("open-interest-history", "15min", t_end - 8 * 86400, {"convert_to_usd": "true"})),
                      ("fund", ("funding-rate-history", "1hour", t_end - (RANK_DAYS + 3) * 86400))):
        try:
            path, iv, frm = args[:3]
            got[key] = _hist(path, api_key, iv, frm, t_end, args[3] if len(args) > 3 else None)
        except Exception as e:  # 1つ取れなくても他は出す
            print(f"地合いの取得に失敗({key}、処理は継続): {e}", file=sys.stderr)
            got[key] = []
        time.sleep(0.3)
    out = from_bars(got["b15"], got["b4h"], got["oi15"], got["fund"], t_end)
    if ls_ratio is not None:
        out["ls"] = round(float(ls_ratio), 4)
    try:
        out.update(rank_series(t_end, got["b15"], got["oi15"], got["fund"], ls_ratio))
    except Exception as e:  # 順位が出せなくても他は出す
        print(f"順位を出せませんでした(処理は継続): {e}", file=sys.stderr)
    try:
        out.update(ma200(t_end, got["b15"]))
    except Exception as e:  # 200MAが出せなくても他は出す
        print(f"200MAを出せませんでした(処理は継続): {e}", file=sys.stderr)
    try:
        out.update(candle_context(t_end, got["b15"]))
    except Exception as e:  # 型が出せなくても他は出す
        print(f"ローソク足の型を出せませんでした(処理は継続): {e}", file=sys.stderr)
    return out


if __name__ == "__main__":  # 手動確認: python scripts/market_context.py  （直近の確定足で計算して表示）
    import json
    import os
    now = int(time.time())
    t = now // BAR * BAR - 2 * BAR
    print(json.dumps(market_context(t, os.environ.get("COINALYZE_API_KEY", "")), ensure_ascii=False))
