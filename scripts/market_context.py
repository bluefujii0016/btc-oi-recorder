"""2点目の通知に添える地合いの数値（生の値だけ。判定はしない）。

Coinalyze の Binance BTCUSDT無期限（BTCUSDT_PERP.A）から、転換後2本目の足の確定時点までに出ていた値だけを使う。
  tq: 4時間の価格変化%     td: 24時間の価格変化%     rp: 7日レンジ内の位置%
  vw: 24時間VWAPからの乖離%  vr: 直近4時間の出来高 ÷ その前24時間の4時間平均
  vx: 直近4時間の値幅 ÷ その前24時間の4時間平均     oq: 4時間のOI変化%（ドル建て）
  mh: 4時間足MACD(12,26,9)ヒストグラム（確定した4時間足）   ri: 4時間足RSI(14)（同）
  fr: 直近のファンディング（Coinalyzeの値そのまま）   ls: ロング/ショート比率（sar_tracker と同じ取得）
  bu/bm/bl: 4時間足ボリンジャーバンド(20, 2σ)の上限/中心/下限（確定した4時間足）   wh/wl: 7日の高値/安値
取れなかった値は入れない（推定で埋めない）。
"""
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


def market_context(dot2_bar_t, api_key, ls_ratio=None):
    """dot2_bar_t は2点目の足の開始時刻。失敗した項目は入れずに返す。"""
    t_end = dot2_bar_t + BAR
    got = {}
    for key, args in (("b15", ("ohlcv-history", "15min", t_end - 8 * 86400 - 3600)),
                      ("b4h", ("ohlcv-history", "4hour", t_end - 45 * 86400)),
                      ("oi15", ("open-interest-history", "15min", t_end - 6 * 3600, {"convert_to_usd": "true"})),
                      ("fund", ("funding-rate-history", "1hour", t_end - 2 * 86400))):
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
    return out


if __name__ == "__main__":  # 手動確認: python scripts/market_context.py  （直近の確定足で計算して表示）
    import json
    import os
    now = int(time.time())
    t = now // BAR * BAR - 2 * BAR
    print(json.dumps(market_context(t, os.environ.get("COINALYZE_API_KEY", "")), ensure_ascii=False))
