#!/usr/bin/env python3
"""
sar_tracker.py (v3)

v3(2026-10-02): 1時間足SARのトレンド・AFと、全体ロング/ショート比率(7日中央値比)を
  ログに記録し、転換通知に参考値として表示するよう追加(判定は付けない)。

Coinalyze の /ohlcv-history から BTCUSDT_PERP.A の15分足OHLCVを取得し、
Wilder式 Parabolic SAR (AF初期値0.02 / 刻み0.02 / 上限0.20) を計算する。

v1からの変更点(重要):
  v1は毎回「直近3日分をゼロから再計算」していたため、取得ウィンドウが
  15分ずつスライドするたびに計算の起点(トレンド初期仮定)が変わり、
  転換点ちょうどの判定が実行のたびにブレる不具合があった
  (前回は"継続"と判定した足を、今回は"転換点"と判定するなど)。

  v2では sar_state.json に SAR計算の状態そのもの
  (sar値・EP・AF・トレンド方向・直近2本の高安値) を保存し、
  次回実行時はその続きから1本ずつ計算を進める「継続計算」方式に変更。
  これにより過去に確定した足の判定が実行のたびに変わることがなくなる。

  初回実行時のみ、直近3日分をまとめて計算して状態を「起動」させる
  (bootstrap)。2回目以降は前回の状態 + 新規に確定した足だけを処理する。

転換バーを新規検知したら:
  1. Discord Webhookに通知を送信
  2. sar_log.jsonl に1レコード追記(BTC_pattern_observer等での後日検証用)
  3. sar_state.json を更新(次回実行時の重複通知防止・継続計算用)

既存のOI Recorderパイプラインと同様、Binance BTCUSDT Perpのみを対象とし、
クロス取引所の混在は行わない。
"""

import os
import sys
import json
import math
import time
from datetime import datetime, timezone, timedelta

import requests

# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
COINALYZE_API_KEY = os.environ.get("COINALYZE_API_KEY", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
# 判断記録ページのURL(リポジトリ変数 DECISION_PAGE_URL)。未設定ならリンクなしで通知する
DECISION_PAGE_URL = os.environ.get("DECISION_PAGE_URL", "").strip()

SYMBOL = "BTCUSDT_PERP.A"           # Binance BTCUSDT Perp (SAR/OHLCV計算はこちらに統一)
INTERVAL = "15min"                  # Coinalyze側の interval 表記
BOOTSTRAP_LOOKBACK_SECONDS = 60 * 60 * 24 * 3  # 初回起動時のみ: 直近3日分を取得して状態を作る

# 清算データはBinanceの公開清算フィードが2021年以降「1秒あたり1件」に
# 間引かれているため、実態をより反映しやすいBybitから取得する。
# あくまで別取引所の近似値であり、SAR計算(Binance基準)とは性質が異なる点に注意。
LIQUIDATION_SYMBOL = "BTCUSDT.6"    # Bybit BTCUSDT Perp (USDT建て)

AF_START = 0.02
AF_STEP = 0.02
AF_MAX = 0.20

# 価格とSAR値の距離がこの割合(%)以内に近づいたら「接近通知」を送る(絶対距離判定)。
# n=48件のログ分析(2026-09-08時点)により0.1%に調整済み。
# 閾値0.1%: 転換直前バーの56%を捕捉、全バー中の該当率10.6%。
# 通知精度(誤報の少なさ)を優先し、中央値(0.085%)に近い値を採用。
APPROACH_THRESHOLD_PCT = 0.1

# 1本(15分)あたりの距離の縮小幅がこの値(ポイント)以上なら、
# 絶対距離が閾値に届いていなくても「急接近」として通知する(速度判定)。
# 静かに徐々に近づくケースは上記の絶対距離判定で捕捉できるが、
# 遠い位置から1本で急激に距離を詰めて転換するケース(2026-09-09に実例あり、
# 縮小幅0.48pt)は絶対距離判定だけでは捕捉できなかったため追加。
# n=657本のログ分析(2026-09-09時点)による95%タイル(0.285pt)を採用。
# なお、加速の前兆が全くないまま1本で転換ラインを飛び越えるケース
# (同日に別途確認済み)は、この速度判定でも原理的に捕捉できない。
VELOCITY_THRESHOLD_PT = 0.285

STATE_PATH = "data/sar_state.json"
LOG_PATH = "data/sar_log.jsonl"

OHLCV_URL = "https://api.coinalyze.net/v1/ohlcv-history"

# 15分足1本の秒数。Coinalyzeは取得時点で形成中の足を末尾に含めて返すため、
# 「t + BAR_SECONDS + CONFIRM_GRACE_SECONDS <= 現在時刻」を満たす足だけを確定足として扱う。
# (v2までは形成中の足を開始約30秒時点の値で確定扱いしていた不具合があった: 2026-10修正)
# CONFIRM_GRACE_SECONDS は、足が閉じた直後にCoinalyze側の値が確定しきらない
# 反映遅延がある場合のみ正の値にする(確認スクリプトで遅延が無ければ0のまま)。
BAR_SECONDS = 900
CONFIRM_GRACE_SECONDS = 0


def confirmed_bars_only(bars, now=None):
    if now is None:
        now = int(time.time())
    return [b for b in bars if b["t"] + BAR_SECONDS + CONFIRM_GRACE_SECONDS <= now]
LIQUIDATION_URL = "https://api.coinalyze.net/v1/liquidation-history"


# ---------------------------------------------------------------------------
# データ取得
# ---------------------------------------------------------------------------
def fetch_ohlcv(from_ts=None):
    now = int(time.time())
    if from_ts is None:
        from_ts = now - BOOTSTRAP_LOOKBACK_SECONDS

    params = {
        "symbols": SYMBOL,
        "interval": INTERVAL,
        "from": from_ts,
        "to": now,
    }
    headers = {"api_key": COINALYZE_API_KEY}
    resp = requests.get(OHLCV_URL, params=params, headers=headers, timeout=30)
    resp.raise_for_status()
    data = resp.json()

    if not data or "history" not in data[0]:
        raise RuntimeError(f"Coinalyzeレスポンス形式が想定と異なります: {data}")

    bars = data[0]["history"]
    bars = sorted(bars, key=lambda b: b["t"])
    return bars


# ---------------------------------------------------------------------------
# 上位足トレンド方向(参考情報・Discord通知に事実として表示)
#
# 「現在の終値」と「N時間前の終値」を比較するだけの、最も単純な定義。
# どの時間窓(8h/12h/24h)が転換の的中率と相関するかは未検証のため、
# 1つに絞らず全て計算してログに残す。窓の選定は分析セッション側で行う。
# ステートレス(state.jsonに何も持たせない)設計とし、毎回1回のAPI呼び出しで
# 必要な範囲のOHLCVを取得して都度計算する(引き継ぎ忘れによるバグを避けるため)。
# ---------------------------------------------------------------------------
TREND_WINDOWS_HOURS = [8, 12, 24]


def fetch_trend_directions(reference_t, reference_close, hours_list=TREND_WINDOWS_HOURS, tolerance=2700):
    """
    reference_t/reference_close: 基準時刻とその時点の終値
    戻り値: {"trend_8h": "up"/"down"/None, "trend_12h": ..., "trend_24h": ...}
    取得に失敗した場合、または該当時刻のデータがまだ十分に貯まっていない場合は
    該当キーをNoneにする(致命的エラーにはしない)
    """
    result = {f"trend_{h}h": None for h in hours_list}
    try:
        max_hours = max(hours_list)
        from_ts = reference_t - max_hours * 3600 - tolerance
        bars = fetch_ohlcv(from_ts=from_ts)
    except Exception as e:
        print(f"上位足トレンド取得に失敗(処理は継続): {e}", file=sys.stderr)
        return result

    if not bars:
        return result

    for h in hours_list:
        target_t = reference_t - h * 3600
        best, best_diff = None, None
        for b in bars:
            diff = abs(b["t"] - target_t)
            if diff <= tolerance and (best_diff is None or diff < best_diff):
                best, best_diff = b, diff
        if best is not None:
            result[f"trend_{h}h"] = "up" if reference_close > best["c"] else "down"

    return result


# ---------------------------------------------------------------------------
# 1時間足SAR・全体ロング/ショート比率(参考情報・Discord通知とログに値として記録)
#
# 2026-10-02の検証(探索期間)で候補として扱ったが、確認期間では効果が再現しなかった。
# 判定(見送り/エントリー候補)は付けず、値だけを表示・記録する。
# 記録した値は、前向きの検証(新しいデータ)に使う。
# どちらもステートレス(毎回APIから取得して計算)。
# ---------------------------------------------------------------------------
SAR1H_LOOKBACK_SECONDS = 60 * 60 * 24 * 7   # 1時間足SARの計算に使う過去データ(7日)
LS_URL = "https://api.coinalyze.net/v1/long-short-ratio-history"
LS_MEDIAN_BARS = 672                         # 直近7日(15分足672本)の中央値と比べる


def _wilder_series(highs, lows, af_start=AF_START, af_step=AF_STEP, af_max=AF_MAX):
    """最後の足の確定時点のトレンド("up"/"down")とAFを返す(bootstrap_psarと同じ計算)"""
    n = len(highs)
    bull = highs[1] > highs[0]
    ep = highs[0] if bull else lows[0]
    sar = lows[0] if bull else highs[0]
    af = af_start
    for i in range(1, n):
        sar = sar + af * (ep - sar)
        if bull:
            sar = min(sar, lows[i - 1], lows[max(i - 2, 0)])
            if lows[i] < sar:
                bull, sar, ep, af = False, ep, lows[i], af_start
            elif highs[i] > ep:
                ep, af = highs[i], min(af + af_step, af_max)
        else:
            sar = max(sar, highs[i - 1], highs[max(i - 2, 0)])
            if highs[i] > sar:
                bull, sar, ep, af = True, ep, highs[i], af_start
            elif lows[i] < ep:
                ep, af = lows[i], min(af + af_step, af_max)
    return ("up" if bull else "down"), af


def compute_sar_1h(bars_15m, reference_t):
    """
    15分足から1時間足(UTCの正時区切り)を組み立て、reference_tの足の確定時点で
    「直前に確定した1時間足」のSARトレンドとAFを返す。
    reference_tの足が正時の最後の足(:45開始)ならその1時間足、それ以外は1つ前の1時間足。
    戻り値: {"sar1h_trend": "up"/"down"/None, "sar1h_af": float/None}
    """
    result = {"sar1h_trend": None, "sar1h_af": None}
    last_hour = reference_t // 3600 * 3600 if reference_t % 3600 == 2700 else reference_t // 3600 * 3600 - 3600
    hours = {}
    for b in bars_15m:
        if b["t"] > reference_t:
            continue
        h = b["t"] // 3600 * 3600
        if h > last_hour:
            continue
        hb = hours.setdefault(h, {"h": b["h"], "l": b["l"], "n": 0})
        hb["h"] = max(hb["h"], b["h"]); hb["l"] = min(hb["l"], b["l"]); hb["n"] += 1
    keys = sorted(k for k, v in hours.items() if v["n"] == 4)   # 4本そろった1時間足だけを使う
    if len(keys) < 24 or keys[-1] != last_hour:
        return result
    trend, af = _wilder_series([hours[k]["h"] for k in keys], [hours[k]["l"] for k in keys])
    result["sar1h_trend"], result["sar1h_af"] = trend, round(af, 2)
    return result


def fetch_sar_1h(reference_t):
    try:
        bars = confirmed_bars_only(fetch_ohlcv(from_ts=reference_t - SAR1H_LOOKBACK_SECONDS))
        return compute_sar_1h(bars, reference_t)
    except Exception as e:
        print(f"1時間足SARの計算に失敗(処理は継続): {e}", file=sys.stderr)
        return {"sar1h_trend": None, "sar1h_af": None}


def fetch_long_short(reference_t):
    """
    Coinalyzeから全体ロング/ショート比率(Binance BTCUSDT Perp、15分)を取得し、
    reference_tの足の確定時刻以前の最新値と、直近7日の中央値からの乖離(自然対数)を返す。
    戻り値: {"ls_ratio": float/None, "ls_dev_log": float/None}
    """
    import math
    result = {"ls_ratio": None, "ls_dev_log": None}
    try:
        params = {"symbols": SYMBOL, "interval": INTERVAL,
                  "from": reference_t - LS_MEDIAN_BARS * BAR_SECONDS - 3600, "to": reference_t + BAR_SECONDS}
        resp = requests.get(LS_URL, params=params, headers={"api_key": COINALYZE_API_KEY}, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        hist = data[0]["history"] if data and "history" in data[0] else []
        vals = []
        for h in sorted(hist, key=lambda x: x["t"]):
            if h["t"] > reference_t:          # 足の確定より後に出た値は使わない
                continue
            r = h.get("r")
            if r is None and h.get("s"):
                r = h.get("l", 0) / h["s"]
            if r and r > 0:
                vals.append(r)
        if not vals:
            return result
        logs = sorted(math.log(v) for v in vals[-LS_MEDIAN_BARS:])
        m = len(logs)
        median = logs[m // 2] if m % 2 else (logs[m // 2 - 1] + logs[m // 2]) / 2
        result["ls_ratio"] = round(vals[-1], 4)
        if m >= 200:                          # 中央値の計算に十分な本数があるときだけ
            result["ls_dev_log"] = round(math.log(vals[-1]) - median, 4)
        return result
    except Exception as e:
        print(f"ロング/ショート比率の取得に失敗(処理は継続): {e}", file=sys.stderr)
        return result


def fetch_liquidations(from_ts):
    """
    /liquidation-history から、from_ts より後の清算実績を取得。
    Bybit(BTCUSDT.6)を情報源とする(Binanceは清算フィードが間引かれているため)。
    レスポンスはBTC建て数量(BASE_ASSET)で返るため、呼び出し側で価格を掛けて
    USD換算する(Coinalyze側のUSD自動変換パラメータは存在が確認できなかった
    ため使用しない)。
    戻り値: {t: {"long_btc": ロング清算量BTC, "short_btc": ショート清算量BTC}}
    取得に失敗した場合はNoneを返す(取得成功・対象時刻の記録なし、の場合は{})
    """
    now = int(time.time())
    params = {
        "symbols": LIQUIDATION_SYMBOL,
        "interval": INTERVAL,
        "from": from_ts,
        "to": now,
    }
    headers = {"api_key": COINALYZE_API_KEY}
    try:
        resp = requests.get(LIQUIDATION_URL, params=params, headers=headers, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        if not data or "history" not in data[0]:
            return {}
        return {h["t"]: {"long_btc": h.get("l", 0), "short_btc": h.get("s", 0)} for h in data[0]["history"]}
    except Exception as e:
        print(f"清算データ取得に失敗(処理は継続): {e}", file=sys.stderr)
        return None  # 取得失敗(Noneは"不明"、{}は"取得成功・対象時刻の清算実績なし")


# ---------------------------------------------------------------------------
# ローソク足パターン判定(ログ記録専用・Discord通知には出さない)
#
# 「チャートパターン言語化リファレンス.md」の第3章(ローソク足パターン)を
# 機械的に判定する。定義があいまいな項目(足数の指定がない
# Bearish Breakaway等)は誤判定を避けるため実装せず対象外とした。
#
# 前提・注意点:
#  - BTCは24時間取引のため株式のような「窓(ギャップ)」は本来存在しないが、
#    ここでは「1本前の終値と当該足の始値の差」をギャップの代理として扱う。
#    GAP_THRESHOLD_PCT未満の差は「ギャップなし」とみなす(閾値は仮設定、
#    検証で調整の余地あり)
#  - 「高値圏/安値圏」の判定は、直近LOOKBACK本の中でその足が
#    最高値/最安値を付けているかで代用する(仮の定義)
#  - トレンド方向の文脈(上昇中/下降中)は、SAR側で計算済みのtrendを流用する
# ---------------------------------------------------------------------------
GAP_THRESHOLD_PCT = 0.02  # 始値と前足終値の差が、この割合(%)以上ならギャップありとみなす
ZONE_LOOKBACK = 8         # 高値圏/安値圏判定に使う遡り本数
RECENT_BARS_MAXLEN = ZONE_LOOKBACK + 4  # パターン判定に必要な直近バー保持数(4本パターン+高値圏判定の余裕分)


def _is_bullish(bar):
    return bar["c"] > bar["o"]


def _is_bearish(bar):
    return bar["c"] < bar["o"]


def _body(bar):
    return abs(bar["c"] - bar["o"])


def _range(bar):
    return bar["h"] - bar["l"]


def _is_small_body(bar, ratio=0.3):
    r = _range(bar)
    return r > 0 and _body(bar) / r <= ratio


def detect_candlestick_patterns(recent_bars, trend):
    """
    recent_bars: 直近の足を古い順に並べたリスト(各要素は o/h/l/c を持つdict)。
                 最後の要素が「今回判定対象の足」。
    trend: 現在のSARトレンド("up"/"down") — 文脈判定の代用に使う
    戻り値: 検出されたパターン名のリスト(なければ空リスト)
    """
    patterns = []
    n = len(recent_bars)
    if n < 1:
        return patterns
    cur = recent_bars[-1]

    # --- 2本パターン ---
    if n >= 2:
        prev1 = recent_bars[-2]
        gap_up = (cur["o"] - prev1["c"]) / prev1["c"] * 100 >= GAP_THRESHOLD_PCT
        gap_down = (prev1["c"] - cur["o"]) / prev1["c"] * 100 >= GAP_THRESHOLD_PCT

        # Two Black Gapping: 下降トレンド中、窓を開けて陰線、さらに安値を更新する陰線
        if trend == "down" and _is_bearish(prev1) and _is_bearish(cur) and gap_down and cur["l"] < prev1["l"]:
            patterns.append("Two Black Gapping")

        # Matching Low: 下降トレンド中の安値圏で、終値がほぼ同水準の陰線が2本連続(下げ止まりの兆候)
        if trend == "down" and _is_bearish(prev1) and _is_bearish(cur):
            close_diff_pct = abs(cur["c"] - prev1["c"]) / prev1["c"] * 100
            if close_diff_pct <= GAP_THRESHOLD_PCT:
                patterns.append("Matching Low")

        # Inverted Hammer(天井圏、簡易確認): 上昇トレンド中、上ヒゲが長く実体が小さい足が、
        # 直近ZONE_LOOKBACK本の中で最高値を付けており、翌足が陰線で確認
        upper_wick = prev1["h"] - max(prev1["o"], prev1["c"])
        lower_wick = min(prev1["o"], prev1["c"]) - prev1["l"]
        zone_window = recent_bars[max(0, n-1-ZONE_LOOKBACK):n-1]  # prev1を含まない、それ以前の本数
        is_at_high = (not zone_window) or prev1["h"] >= max(b["h"] for b in zone_window)
        if (
            trend == "up"
            and _is_small_body(prev1)
            and upper_wick > _body(prev1) * 2
            and lower_wick < _body(prev1)
            and is_at_high
            and _is_bearish(cur)
        ):
            patterns.append("Inverted Hammer(天井圏)")

    # --- 3本パターン ---
    if n >= 3:
        b1, b2, b3 = recent_bars[-3], recent_bars[-2], recent_bars[-1]

        gap_up_2 = (b2["o"] - b1["c"]) / b1["c"] * 100 >= GAP_THRESHOLD_PCT
        gap_up_3 = (b3["o"] - b2["c"]) / b2["c"] * 100 >= GAP_THRESHOLD_PCT if _is_bullish(b1) else False

        # Evening Star: 上昇トレンド中、陽線 → 窓を開けた小さい実体 → 陽線の実体を大きく飲み込む陰線
        if (
            trend == "up"
            and _is_bullish(b1)
            and not _is_small_body(b1, ratio=0.6)
            and (b2["o"] - b1["c"]) / b1["c"] * 100 >= GAP_THRESHOLD_PCT
            and _is_small_body(b2)
            and _is_bearish(b3)
            and b3["c"] < (b1["o"] + b1["c"]) / 2
        ):
            patterns.append("Evening Star")

        # Bullish Abandoned Baby: 下降トレンド中、下降陰線 → 窓開け小実体 → 窓開け陽線
        gap1_down = (b1["c"] - b2["o"]) / b1["c"] * 100 >= GAP_THRESHOLD_PCT if b2["o"] < b1["c"] else False
        gap2_up = (b3["o"] - b2["c"]) / b2["c"] * 100 >= GAP_THRESHOLD_PCT if b3["o"] > b2["c"] else False
        if (
            trend == "down"
            and _is_bearish(b1)
            and _is_small_body(b2)
            and max(b2["o"], b2["c"]) < b1["c"]
            and _is_bullish(b3)
            and min(b3["o"], b3["c"]) > b2["c"]
        ):
            patterns.append("Bullish Abandoned Baby")

        # Upside Tasuki Gap: 上昇トレンド中の陽線 → 窓を開けて陽線 → 窓を埋めない小幅な陰線
        if (
            trend == "up"
            and _is_bullish(b1)
            and _is_bullish(b2)
            and (b2["o"] - b1["c"]) / b1["c"] * 100 >= GAP_THRESHOLD_PCT
            and _is_bearish(b3)
            and b3["o"] < b2["c"]  # b2実体内(終値より下)から始まる
            and b3["c"] > b1["c"]  # 窓(b1["c"]〜b2["o"])を埋めきっていない
        ):
            patterns.append("Upside Tasuki Gap")

        # Three Black Crows: 上昇トレンド後(反転文脈)、実体の大きい陰線が3本連続で安値切り下げ
        if (
            trend == "up"
            and _is_bearish(b1) and _is_bearish(b2) and _is_bearish(b3)
            and not _is_small_body(b1) and not _is_small_body(b2) and not _is_small_body(b3)
            and b2["c"] < b1["c"] < b2["o"]
            and b3["c"] < b2["c"] < b3["o"]
        ):
            patterns.append("Three Black Crows")

    # --- 4本パターン ---
    if n >= 4:
        b1, b2, b3, b4 = recent_bars[-4], recent_bars[-3], recent_bars[-2], recent_bars[-1]

        # Bullish Three Line Strike: 下降トレンド中、陰線3本の後に、直前3本を丸ごと飲み込む大陽線
        if (
            trend == "down"
            and _is_bearish(b1) and _is_bearish(b2) and _is_bearish(b3)
            and b2["c"] < b1["c"] and b3["c"] < b2["c"]
            and _is_bullish(b4)
            and b4["o"] <= b3["c"]
            and b4["c"] > b1["o"]
        ):
            patterns.append("Bullish Three Line Strike")

        # Bearish Three Line Strike: 上昇トレンド中、陽線3本の後に、直前3本を丸ごと飲み込む大陰線
        if (
            trend == "up"
            and _is_bullish(b1) and _is_bullish(b2) and _is_bullish(b3)
            and b2["c"] > b1["c"] and b3["c"] > b2["c"]
            and _is_bearish(b4)
            and b4["o"] >= b3["c"]
            and b4["c"] < b1["o"]
        ):
            patterns.append("Bearish Three Line Strike")

    return patterns


# ---------------------------------------------------------------------------
# Wilder式 Parabolic SAR: 初回起動用(ゼロから系列全体を計算)
# ---------------------------------------------------------------------------
def bootstrap_psar(bars, af_start=AF_START, af_step=AF_STEP, af_max=AF_MAX):
    """
    初回実行専用。bars全体からSAR系列を計算し、
    最終バー時点の「継続計算に必要な状態」を返す。
    """
    n = len(bars)
    if n < 3:
        raise RuntimeError("SAR計算には最低3本以上のバーが必要です")

    high = [b["h"] for b in bars]
    low = [b["l"] for b in bars]
    close = [b["c"] for b in bars]
    open_ = [b["o"] for b in bars]
    ts = [b["t"] for b in bars]

    bull = close[1] >= close[0]
    af = af_start
    if bull:
        sar = low[0]
        ep = high[1]
    else:
        sar = high[0]
        ep = low[1]

    dots = 1  # 系列先頭を仮の1点目として数える(起動時のみの近似値)

    for i in range(1, n):
        prev_sar = sar
        reversed_flag = False
        sar = prev_sar + af * (ep - prev_sar)

        if bull:
            sar = min(sar, low[i - 1], low[i - 2] if i >= 2 else low[i - 1])
            if low[i] < sar:
                bull = False
                reversed_flag = True
                sar = ep
                ep = low[i]
                af = af_start
            else:
                if high[i] > ep:
                    ep = high[i]
                    af = min(af + af_step, af_max)
        else:
            sar = max(sar, high[i - 1], high[i - 2] if i >= 2 else high[i - 1])
            if high[i] > sar:
                bull = True
                reversed_flag = True
                sar = ep
                ep = high[i]
                af = af_start
            else:
                if low[i] < ep:
                    ep = low[i]
                    af = min(af + af_step, af_max)

        dots = 1 if reversed_flag else dots + 1

    prev1 = {"t": ts[-1], "h": high[-1], "l": low[-1]}
    prev2 = {"t": ts[-2], "h": high[-2], "l": low[-2]}

    # パターン判定用に、直近RECENT_BARS_MAXLEN本のOHLCを保持しておく
    recent_bars = [
        {"o": open_[i], "h": high[i], "l": low[i], "c": close[i]}
        for i in range(max(0, n - RECENT_BARS_MAXLEN), n)
    ]

    state = {
        "bull": bull,
        "af": af,
        "ep": ep,
        "sar": sar,
        "prev1": prev1,
        "prev2": prev2,
        "dots_since_flip": dots,
        "last_processed_t": ts[-1],
        "last_notified_flip_t": None,
        "approach_notified": False,
        "prev_distance_pct": None,
        "recent_bars": recent_bars,
    }

    last_record = {
        "t": ts[-1],
        "close": close[-1],
        "open": open_[-1],
        "high": high[-1],
        "low": low[-1],
        "sar": sar,
        "af": af,
        "ep": ep,
        "trend": "up" if bull else "down",
        "reversed": False,  # 起動直後は転換判定を行わない(誤通知防止)
        "dots_since_flip": dots,
        "candlestick_patterns": detect_candlestick_patterns(recent_bars, "up" if bull else "down"),
    }

    return state, last_record


# ---------------------------------------------------------------------------
# Wilder式 Parabolic SAR: 2回目以降(継続計算)
# ---------------------------------------------------------------------------
def step_psar(state, bar, af_start=AF_START, af_step=AF_STEP, af_max=AF_MAX):
    """
    永続化された状態(state)を1本分だけ前進させる。
    bar: {'t':.., 'h':.., 'l':.., 'c':..}
    """
    bull = state["bull"]
    af = state["af"]
    ep = state["ep"]
    prev_sar = state["sar"]
    prev1 = state["prev1"]
    prev2 = state["prev2"]

    reversed_flag = False
    sar = prev_sar + af * (ep - prev_sar)

    if bull:
        sar = min(sar, prev1["l"], prev2["l"])
        if bar["l"] < sar:
            bull = False
            reversed_flag = True
            sar = ep
            ep = bar["l"]
            af = af_start
        else:
            if bar["h"] > ep:
                ep = bar["h"]
                af = min(af + af_step, af_max)
    else:
        sar = max(sar, prev1["h"], prev2["h"])
        if bar["h"] > sar:
            bull = True
            reversed_flag = True
            sar = ep
            ep = bar["h"]
            af = af_start
        else:
            if bar["l"] < ep:
                ep = bar["l"]
                af = min(af + af_step, af_max)

    new_dots = 1 if reversed_flag else state["dots_since_flip"] + 1

    # 直近バーのOHLC履歴を更新(パターン判定用)。RECENT_BARS_MAXLEN本を超えたら古い方を捨てる
    recent_bars = list(state.get("recent_bars", []))
    recent_bars.append({"o": bar["o"], "h": bar["h"], "l": bar["l"], "c": bar["c"]})
    recent_bars = recent_bars[-RECENT_BARS_MAXLEN:]

    new_state = {
        "bull": bull,
        "af": af,
        "ep": ep,
        "sar": sar,
        "prev1": {"t": bar["t"], "h": bar["h"], "l": bar["l"]},
        "prev2": prev1,
        "dots_since_flip": new_dots,
        "last_processed_t": bar["t"],
        "last_notified_flip_t": state.get("last_notified_flip_t"),
        "last_notified_dot2_t": state.get("last_notified_dot2_t"),
        "approach_notified": state.get("approach_notified", False),
        "prev_distance_pct": state.get("prev_distance_pct"),
        "recent_bars": recent_bars,
    }

    record = {
        "t": bar["t"],
        "close": bar["c"],
        "open": bar["o"],
        "high": bar["h"],
        "low": bar["l"],
        "sar": sar,
        "af": af,
        "ep": ep,
        "trend": "up" if bull else "down",
        "reversed": reversed_flag,
        "dots_since_flip": new_dots,
        "candlestick_patterns": detect_candlestick_patterns(recent_bars, "up" if bull else "down"),
    }

    return new_state, record


# ---------------------------------------------------------------------------
# 状態管理
# ---------------------------------------------------------------------------
def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ---------------------------------------------------------------------------
# ログ蓄積
# ---------------------------------------------------------------------------
def append_log(record):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def backfill_liquidations(liq_map):
    """
    清算データはBybit側の集計反映に数分〜数十分のタイムラグがあり、
    足確定直後に取得すると0のまま記録されてしまうことがある。
    このため、直近の複数バーの清算データを毎回広めに再取得し、
    過去に0のまま記録されていたログ行があれば、確定した値で
    自動的に上書き修正する(自己修復)。
    liq_map: {t: {"long_btc":.., "short_btc":..}} (fetch_liquidationsの戻り値)
    """
    if liq_map is None or not os.path.exists(LOG_PATH):
        return 0

    with open(LOG_PATH, "r", encoding="utf-8") as f:
        lines = [line for line in f if line.strip()]

    patched = 0
    broken = 0
    new_lines = []
    for line_no, line in enumerate(lines, start=1):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            # 手動編集などで構文が壊れた行があっても、その行はそのまま素通しし、
            # 他の行の処理・以降の実行を止めない(1行の破損で全体を止めないため)
            print(f"警告: {line_no}行目のJSON構文が不正なためスキップします: {e}", file=sys.stderr)
            new_lines.append(line.rstrip("\n"))
            broken += 1
            continue

        t = rec.get("t")
        if t in liq_map:
            new_long = liq_map[t].get("long_btc", 0) * rec.get("close", 0)
            new_short = liq_map[t].get("short_btc", 0) * rec.get("close", 0)
            old_long = rec.get("liq_long_bybit_approx") or 0
            old_short = rec.get("liq_short_bybit_approx") or 0
            # 既存が0で、再取得した値がそれより大きい場合のみ上書き(後退はさせない)
            if new_long > old_long or new_short > old_short:
                rec["liq_long_bybit_approx"] = max(new_long, old_long)
                rec["liq_short_bybit_approx"] = max(new_short, old_short)
                rec["liq_backfilled"] = True
                patched += 1
        new_lines.append(json.dumps(rec, ensure_ascii=False))

    if broken > 0:
        print(f"警告: 構文不正な行が{broken}件見つかりました。手動編集を確認してください。", file=sys.stderr)

    if patched > 0:
        with open(LOG_PATH, "w", encoding="utf-8") as f:
            f.write("\n".join(new_lines) + "\n")

    return patched



# ---------------------------------------------------------------------------
# Discord通知
# ---------------------------------------------------------------------------
def _format_trend_directions_line(record):
    labels = {"up": "上昇", "down": "下落"}
    parts = []
    for h in TREND_WINDOWS_HOURS:
        val = record.get(f"trend_{h}h")
        if val is not None:
            parts.append(f"{h}h={labels.get(val, val)}")
    if not parts:
        return ""
    return f"参考(上位足方向): {' / '.join(parts)}\n"


def _format_context_line(record):
    """1時間足SARと全体L/S比を、判定を付けずに値だけで表示する"""
    import math
    parts = []
    tr, af = record.get("sar1h_trend"), record.get("sar1h_af")
    if tr is not None:
        parts.append(f"1h SAR={'上昇' if tr == 'up' else '下落'}(AF {af:.2f})")
    r, dev = record.get("ls_ratio"), record.get("ls_dev_log")
    if r is not None:
        txt = f"全体L/S比={r:.2f}"
        if dev is not None:
            txt += f"(7日中央値比 {(math.exp(dev) - 1) * 100:+.1f}%)"
        parts.append(txt)
    if not parts:
        return ""
    return f"参考: {' / '.join(parts)}\n"


def notify_discord(record):
    if not DISCORD_WEBHOOK_URL:
        print("DISCORD_WEBHOOK_URL未設定のため通知をスキップします", file=sys.stderr)
        return

    direction_jp = "上昇" if record["trend"] == "up" else "下落"
    dt = datetime.fromtimestamp(record["t"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    range_line = ""
    high, low = record.get("high"), record.get("low")
    if high is not None and low is not None and record.get("close"):
        range_pct = (high - low) / record["close"] * 100
        range_line = f"転換足レンジ: 高値{high:.1f} / 安値{low:.1f} (幅{range_pct:.2f}%)\n"

    liq_line = ""
    liq_long = record.get("liq_long_bybit_approx")
    liq_short = record.get("liq_short_bybit_approx")
    if liq_long is not None or liq_short is not None:
        liq_line = (
            f"清算(Bybit近似・ロング/ショート、速報値): "
            f"${liq_long or 0:,.0f} / ${liq_short or 0:,.0f}\n"
        )

    trend_line = _format_trend_directions_line(record)
    context_line = _format_context_line(record)

    content = (
        f"**SAR転換検知(1点目)**\n"
        f"{trend_line}"
        f"{context_line}"
        f"方向: {direction_jp}\n"
        f"時刻: {dt}\n"
        f"価格: {record['close']:.1f}\n"
        f"SAR値: {record['sar']:.1f}\n"
        f"AF: {record['af']:.2f}\n"
        f"{range_line}"
        f"{liq_line}"
        f"✅ SAR:Binance OHLCVから継続計算(Wilder式 0.02/0.02/0.20) / 清算:Bybit近似値"
    )

    resp = requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=15)
    resp.raise_for_status()


def levels_for_dot2(record, as_dict=False):
    """2点目の通知に添える節目: 上下の1,000ドル刻みのキリ番と、直近24時間（15分足96本）の高値・安値。
    判断のための情報だけで、判定はしない。読めないときは None を返す。as_dict=True なら数値の辞書を返す。"""
    try:
        price = float(record["close"])
        t_now = record["t"]
        hi, lo = float(record.get("high", price)), float(record.get("low", price))
        if os.path.exists(LOG_PATH):
            with open(LOG_PATH, "r", encoding="utf-8") as f:
                lines = f.readlines()[-400:]
            for line in lines:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if t_now - 96 * BAR_SECONDS < r.get("t", 0) <= t_now and r.get("high") and r.get("low"):
                    hi, lo = max(hi, float(r["high"])), min(lo, float(r["low"]))
        up_round = (math.floor(price / 1000) + 1) * 1000
        dn_round = math.ceil(price / 1000) * 1000 - 1000
        if as_dict:
            return {"ru": up_round, "rd": dn_round, "hi": round(hi, 1), "lo": round(lo, 1)}
        pct = lambda x: (x / price - 1) * 100
        return (f"キリ番: 上 {up_round:,.0f}({pct(up_round):+.2f}%) / 下 {dn_round:,.0f}({pct(dn_round):+.2f}%)\n"
                f"24時間: 高値 {hi:,.1f}({pct(hi):+.2f}%) / 安値 {lo:,.1f}({pct(lo):+.2f}%)\n")
    except Exception as e:  # 節目が出せなくても通知は送る
        print(f"2点目の節目を計算できませんでした: {e}", file=sys.stderr)
        return None


CTX_KEYS = ("tq", "td", "oq", "vr", "vx", "mh", "ri", "vw", "ls", "fr", "rp", "bu", "bm", "bl", "wh", "wl")
CTX_LOG_PATH = "data/dot2_context.jsonl"
HL_SUMMARY_PATH = "data/hl_positions/summary.csv"


def hl_snapshot(t_end):
    """Hyperliquid 2群のBTC建玉の向き（data/hl_positions/summary.csv）の、t_end までで最新の1行（2026-12-27追加）。
    表示と記録だけに使い、判定には使わない。s=上手い人の群、c=みんなの群。列の意味は data/hl_positions/README.md"""
    import csv
    if not os.path.exists(HL_SUMMARY_PATH):
        return {}
    last = None
    with open(HL_SUMMARY_PATH, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                if int(r["t"]) <= t_end:
                    last = r
            except (KeyError, ValueError):
                continue
    if not last:
        return {}
    num = lambda k: None if last.get(k) in (None, "") else float(last[k])
    out = {"hl_t": int(last["t"]), "hl_cohort": last.get("cohort_id")}
    for g in ("s", "c"):
        out[f"hl_{g}_long"] = num(f"{g}_n_long")
        out[f"hl_{g}_short"] = num(f"{g}_n_short")
        out[f"hl_{g}_usd_net"] = num(f"{g}_usd_net")
        out[f"hl_{g}_exp_mean"] = num(f"{g}_exp_mean")
        out[f"hl_{g}_exp_median"] = num(f"{g}_exp_median")
        # Hyperliquid内の現物BTC（2026-12-28 23:15 JSTから。それより前の行は空 → None）
        out[f"hl_{g}_short_usd"] = num(f"{g}_short_usd")
        # ヘッジ除外版（2026-12-28 23:45 JSTから。現物がショート数量の80%以上のアドレスをその回だけ外した値）
        for k in ("xh_n_long", "xh_n_short", "xh_usd_net", "xh_exp_mean", "xh_n_hedge", "xh_hedge_short_usd", "xh_hedge_spot_usd"):
            out[f"hl_{g}_{k}"] = num(f"{g}_{k}")
        for k in ("n_spot", "spot_usd", "n_hedge", "hedge_short_usd", "hedge_spot_usd", "usd_net_incl_spot"):
            out[f"hl_{g}_{k}"] = num(f"{g}_{k}")
    return out


def dot2_context(record, flip_t, levels=None):
    """2点目の時点の地合いの数値（生の値）を取り、data/dot2_context.jsonl に1行残す。失敗しても通知は送る。"""
    try:
        from market_context import market_context
        ctx = market_context(record["t"], COINALYZE_API_KEY, record.get("ls_ratio"))
    except Exception as e:
        print(f"地合いの数値を出せませんでした(処理は継続): {e}", file=sys.stderr)
        return {}
    try:
        # 前後6時間の予定（Deribitの満期・米国の重要指標）と Polymarket の関連マーケット（記録用）
        from event_context import event_context
        ctx.update(event_context(record["t"] + BAR_SECONDS))
    except Exception as e:
        print(f"予定・Polymarketを取れませんでした(処理は継続): {e}", file=sys.stderr)
    try:
        ctx.update(hl_snapshot(record["t"] + BAR_SECONDS))
    except Exception as e:
        print(f"Hyperliquidの建玉を読めませんでした(処理は継続): {e}", file=sys.stderr)
    try:
        # レンジ内の位置（2026-12-27）: 2点目の終値が直近24時間（15分足96本）の高安のどこにあるか。0%=安値、100%=高値。
        # 7日（672本）の位置は market_context の rp。どちらも2点目の足までのデータだけで出す
        hi, lo, c = (levels or {}).get("hi"), (levels or {}).get("lo"), float(record["close"])
        if hi is not None and lo is not None and float(hi) > float(lo):
            ctx["rp24"] = round((c - float(lo)) / (float(hi) - float(lo)) * 100, 1)
    except Exception as e:
        print(f"24時間の位置を出せませんでした(処理は継続): {e}", file=sys.stderr)
    try:
        row = {"flip_t": flip_t, "side": "L" if record["trend"] == "up" else "S", "dot2_t": record["t"],
               "close": record["close"], "recorded_at": datetime.now(timezone.utc).isoformat(), **(levels or {}), **ctx}
        with open(CTX_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        print(f"地合いの記録に失敗(処理は継続): {e}", file=sys.stderr)
    return ctx


_B36 = "0123456789abcdefghijklmnopqrstuvwxyz"


def _b36(n, width, signed=False):
    """整数を固定幅の36進にする。signed は 36**width/2 を足してから。範囲外や値なしは '-' で埋める。"""
    if n is None:
        return "-" * width
    n = int(round(n)) + (36 ** width // 2 if signed else 0)
    if n < 0 or n >= 36 ** width:
        return "-" * width
    out = ""
    for _ in range(width):
        out = _B36[n % 36] + out
        n //= 36
    return out


RANK_KEYS = ("r_tq", "r_vr", "r_vx", "r_oq", "r_fr", "r_ls", "r_td")


def pack_link(record, tr1h, lv, ctx):
    """記録ページに渡す値を c1 で始まる1つの符号にする（並びと幅はページ側の unpackLink と同じ）。
    価格は整数ドル、他の価格は価格との差、％は100倍、比は100倍、FRは10万倍。"""
    p = float(record["close"])
    def d(v):
        return None if v is None else float(v) - p
    g = lambda k: ctx.get(k)
    sc = lambda k, m: None if g(k) is None else float(g(k)) * m
    parts = [
        _b36(p, 4),
        _b36(d(record.get("sar")), 3, True), _b36(d(lv.get("hi")), 3, True), _b36(d(lv.get("lo")), 3, True),
        _b36(d(g("bu")), 3, True), _b36(d(g("bm")), 3, True), _b36(d(g("bl")), 3, True),
        _b36(d(g("wh")), 3, True), _b36(d(g("wl")), 3, True),
        _b36(sc("tq", 100), 3, True), _b36(sc("td", 100), 3, True), _b36(sc("oq", 100), 3, True), _b36(sc("vw", 100), 3, True),
        _b36(sc("vr", 100), 2), _b36(sc("vx", 100), 2),
        _b36(g("mh"), 3, True), _b36(g("ri"), 2), _b36(g("rp"), 2), _b36(sc("ls", 100), 2), _b36(sc("fr", 100000), 3, True),
        {"up": "u", "down": "d"}.get(tr1h, "n"),
    ]
    # 直近30日の中での順位（0〜1を1000倍、2桁）。c2 は c1 の並びの後ろにこの7つを足したもの
    parts += [_b36(None if g(k) is None else float(g(k)) * 1000, 2) for k in RANK_KEYS]
    # c3 は c2 の後ろに、15分足と1時間足の200MA（価格との差、3桁）を足したもの
    parts += [_b36(d(g("ma15")), 3, True), _b36(d(g("ma1h")), 3, True)]
    # c4 は c3 の後ろに、ローソク足の型（15分足・1時間足、candle_patterns.PATTERNS の順のビット、各2桁）を足したもの
    parts += [_b36(g("pat15"), 2), _b36(g("pat1h"), 2)]
    # c5 は c4 の後ろに、チャートの形（15分足96本、chart_shapes.PATTERNS の順のビット、2桁）を足したもの
    parts += [_b36(g("shp"), 2)]
    # c6 は c5 の後ろに、2点目の時刻に近い予定2つ（種類1文字 w/m/q/u と、2点目からの分、符号付き3桁）を足したもの
    evs = (ctx.get("events") or [])[:2]
    for k in range(2):
        e = evs[k] if k < len(evs) else None
        parts += [(e["kind"] + _b36(e["min"], 3, True)) if e else "----"]
    # c7 は c6 の後ろに、Hyperliquid 2群の建玉（2026-12-27）: 2点目の確定からの古さ（分、2桁）、
    # 上手い人の群・みんなの群それぞれのロング人数・ショート人数（各2桁）、名目額の向き×100（符号付き2桁）、1人あたりの傾きの平均×10（符号付き2桁）
    t_end = record["t"] + BAR_SECONDS
    hl_age = None if g("hl_t") is None else max(0, (t_end - g("hl_t")) / 60)
    parts += [_b36(None if hl_age is None else min(hl_age, 36 ** 2 - 1), 2)]
    for grp in ("s", "c"):
        parts += [_b36(g(f"hl_{grp}_long"), 2), _b36(g(f"hl_{grp}_short"), 2),
                  _b36(sc(f"hl_{grp}_usd_net", 100), 2, True), _b36(sc(f"hl_{grp}_exp_mean", 10), 2, True)]
    # c8 は c7 の後ろに、Hyperliquid内の現物（2026-12-28）: 群ごとに 現物BTCを持つ人数（2桁）、現物の額（百万ドル×10、3桁）、
    # 先物ショート＋現物ありの人数（2桁）、その人たちのショート額・現物額（百万ドル×10、各3桁）、現物を足した向き×100（符号付き2桁）
    for grp in ("s", "c"):
        parts += [_b36(g(f"hl_{grp}_n_spot"), 2), _b36(sc(f"hl_{grp}_spot_usd", 1e-5), 3),
                  _b36(g(f"hl_{grp}_n_hedge"), 2), _b36(sc(f"hl_{grp}_hedge_short_usd", 1e-5), 3),
                  _b36(sc(f"hl_{grp}_hedge_spot_usd", 1e-5), 3), _b36(sc(f"hl_{grp}_usd_net_incl_spot", 100), 2, True)]
    # c9 は c8 の後ろに、群ごとのショート全体の額（百万ドル×10、3桁）を足したもの（現物カバーの分母）
    for grp in ("s", "c"):
        parts += [_b36(sc(f"hl_{grp}_short_usd", 1e-5), 3)]
    # ca（10番目）は c9 の後ろに、ヘッジ除外版（2026-12-28）: 群ごとにロング・ショート人数（各2桁）、名目額の向き×100・傾き平均×10（符号付き各2桁）、
    # 外した件数（2桁）、外したショートの額（百万ドル×10、3桁）
    for grp in ("s", "c"):
        parts += [_b36(g(f"hl_{grp}_xh_n_long"), 2), _b36(g(f"hl_{grp}_xh_n_short"), 2),
                  _b36(sc(f"hl_{grp}_xh_usd_net", 100), 2, True), _b36(sc(f"hl_{grp}_xh_exp_mean", 10), 2, True),
                  _b36(g(f"hl_{grp}_xh_n_hedge"), 2), _b36(sc(f"hl_{grp}_xh_hedge_short_usd", 1e-5), 3)]
    return "ca" + "".join(parts)


def context_line(ctx):
    """地合いの数値を1行にする（判定はしない）。値のない項目は省く。"""
    if not ctx:
        return "地合い: データなし\n"
    parts = []
    if "tq" in ctx: parts.append(f"4h価格 {ctx['tq']:+.2f}%")
    if "oq" in ctx: parts.append(f"OI 4h {ctx['oq']:+.2f}%")
    if "vr" in ctx: parts.append(f"出来高 {ctx['vr']:.2f}倍")
    if "ls" in ctx: parts.append(f"L/S {ctx['ls']:.2f}")
    if "fr" in ctx: parts.append(f"FR {ctx['fr']:+.4f}")
    line = "地合い: " + " / ".join(parts) + "\n"
    pos = []
    if "rp24" in ctx: pos.append(f"24h {ctx['rp24']:.0f}%")
    if "rp" in ctx: pos.append(f"7日 {ctx['rp']:.0f}%")
    if pos: line += "レンジ内の位置(0%=安値・100%=高値): " + " / ".join(pos) + "\n"
    line += hl_line(ctx)
    return line


def hl_line(ctx):
    """Hyperliquid 2群のBTC建玉の向きを1行に（表示だけ、判定には使わない）。"""
    if ctx.get("hl_t") is None:
        return ""
    def grp(g, name):
        l, sh, net = ctx.get(f"hl_{g}_long"), ctx.get(f"hl_{g}_short"), ctx.get(f"hl_{g}_usd_net")
        xl, xs, xnet = ctx.get(f"hl_{g}_xh_n_long"), ctx.get(f"hl_{g}_xh_n_short"), ctx.get(f"hl_{g}_xh_usd_net")
        xhn, xhs = ctx.get(f"hl_{g}_xh_n_hedge"), ctx.get(f"hl_{g}_xh_hedge_short_usd")
        if xl is not None and xs is not None:
            # 23:45 JSTからはヘッジ除外版を主に出す（元の値は dot2_context に残る）
            l, sh, net = xl, xs, xnet
        if l is None or sh is None:
            return f"{name} -"
        out = f"{name} L{l:.0f}/S{sh:.0f}" + (f"・金額{net*100:+.0f}%" if net is not None else "")
        if xl is not None and xhn is not None:
            out += f"（ヘッジ除外{xhn:.0f}件" + (f"・ショート${xhs/1e6:.1f}M" if xhn and xhs is not None else "") + "）"
        nh, hs, hp = ctx.get(f"hl_{g}_n_hedge"), ctx.get(f"hl_{g}_hedge_short_usd"), ctx.get(f"hl_{g}_hedge_spot_usd")
        st = ctx.get(f"hl_{g}_short_usd")
        if nh is not None:
            # 群のショート全体のうち、ショートしている人が持つ現物で相殺される割合（Hyperliquid内の現物だけ）。
            # 括弧は、現物も持つ人のショートだけに対する割合
            if nh and hs and hp is not None and st:
                out += (f"・ショートの現物カバー{min(100, hp / st * 100):.1f}%"
                        f"（現物${hp/1e6:.1f}M/群のショート${st/1e6:.1f}M。うち現物も持つ{nh:.0f}人のショート${hs/1e6:.1f}Mに対しては{min(100, hp / hs * 100):.0f}%）")
            else:
                out += "・ショートの現物カバー0%"
        return out
    hm = datetime.fromtimestamp(ctx["hl_t"], timezone(timedelta(hours=9))).strftime("%H:%M")
    age = (ctx.get("_now") or datetime.now(timezone.utc).timestamp()) - ctx["hl_t"]
    stale = "（1時間以上前のデータ）" if age > 3600 + 900 else ""
    return f"Hyperliquid建玉({hm}{stale}): {grp('s', '上手い人')} / {grp('c', 'みんな')}\n"


def _event_lines(ctx):
    try:
        from event_context import lines
        return lines(ctx)
    except Exception:
        return ""


def notify_dot2(record):
    """転換後2本目の足が同じ向きで確定したときの通知(判断用)。
    判定やおすすめは付けず、状態と判断記録ページへのリンクだけを送る。"""
    if not DISCORD_WEBHOOK_URL:
        print("DISCORD_WEBHOOK_URL未設定のため通知をスキップします", file=sys.stderr)
        return
    up = record["trend"] == "up"
    flip_t = record["t"] - BAR_SECONDS  # 転換した足(1点目)の開始時刻
    jst = timezone(timedelta(hours=9))
    flip_jst = datetime.fromtimestamp(flip_t, tz=jst).strftime("%H:%M")
    first_jst = datetime.fromtimestamp(flip_t + BAR_SECONDS, tz=jst).strftime("%m/%d %H:%M")  # 1点目の確定（転換した足が閉じた時刻）
    deadline_jst = datetime.fromtimestamp(flip_t + 5 * BAR_SECONDS, tz=jst).strftime("%H:%M")
    now_ts = datetime.now(timezone.utc).timestamp()
    if now_ts >= flip_t + 5 * BAR_SECONDS:
        print(f"2点目の通知は受付時間を過ぎたため送りません (flip_t={flip_t})", file=sys.stderr)
        return
    lag_min = (now_ts - (record["t"] + BAR_SECONDS)) / 60
    tr1h = record.get("sar1h_trend")
    if tr1h is None:
        h1_line = "1h SAR: 不明\n"
    else:
        h1_line = f"1h SAR: {'上昇' if tr1h == 'up' else '下落'}({'同じ向き' if (tr1h == 'up') == up else '逆向き'})\n"
    dist = abs(record["close"] - record["sar"]) / record["close"] * 100
    # 記録ページにも同じ情報を出すため、リンクの # のあとに値を付ける（ページは外のデータを読めないため）。
    # Discord→Claudeアプリの受け渡しで & や = を含む # 以降が落ちるので、_ 区切りで「キー+値」をつなぐ
    lv = levels_for_dot2(record, as_dict=True) or {}
    ctx = dot2_context(record, flip_t, lv)
    # リンクが長いと Discord→Claudeアプリ の受け渡しで # 以降が丸ごと落ちる（12/19 22:30 に確認）。
    # 値は短い固定幅の符号（pack_link）1つにまとめ、以前の短いリンクと同じくらいの長さに収める
    tail = "_" + pack_link(record, tr1h, lv, ctx)
    link = f"判断を記録: {DECISION_PAGE_URL}#f{flip_t}-{'L' if up else 'S'}{tail}\n" if DECISION_PAGE_URL else ""
    lag_line = f"⚠️ 通知が{lag_min:.0f}分遅れています\n" if lag_min >= 5 else ""
    content = (
        f"**SAR 2点目確定({'上昇転換' if up else '下落転換'})**\n"
        f"1点目確定: {first_jst} JST(足は{flip_jst}〜) / 受付は5点目確定の前({deadline_jst} JST)まで\n"
        f"{h1_line}"
        f"価格: {record['close']:.1f} / SAR: {record['sar']:.1f}(距離{dist:.2f}%)\n"
        f"{levels_for_dot2(record) or ''}"
        f"{context_line(ctx)}"
        f"{_event_lines(ctx)}"
        f"{lag_line}"
        f"{link}"
    )
    resp = requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=15)
    resp.raise_for_status()


def notify_approach(record, distance_pct, reason=None, velocity_pt=None):
    if not DISCORD_WEBHOOK_URL:
        print("DISCORD_WEBHOOK_URL未設定のため通知をスキップします", file=sys.stderr)
        return

    trend_jp = "上昇" if record["trend"] == "up" else "下落"
    dt = datetime.fromtimestamp(record["t"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    if reason == "速度":
        reason_line = f"検知理由: 急接近(1本で{velocity_pt:.2f}pt縮小、閾値{VELOCITY_THRESHOLD_PT}pt以上)\n"
    else:
        reason_line = f"検知理由: 絶対距離(閾値{APPROACH_THRESHOLD_PCT}%以内)\n"

    trend_line = _format_trend_directions_line(record)

    content = (
        f"**SAR接近通知(転換の可能性あり)**\n"
        f"{trend_line}"
        f"現在のトレンド: {trend_jp}\n"
        f"時刻: {dt}\n"
        f"価格: {record['close']:.1f}\n"
        f"SAR値: {record['sar']:.1f}\n"
        f"距離: {distance_pct:.2f}%\n"
        f"{reason_line}"
        f"dots_since_flip: {record['dots_since_flip']}\n"
        f"⚠️ 転換が確定したわけではありません。次の足で転換しない可能性もあります。"
    )

    resp = requests.post(DISCORD_WEBHOOK_URL, json={"content": content}, timeout=15)
    resp.raise_for_status()


# ---------------------------------------------------------------------------
# メイン処理
# ---------------------------------------------------------------------------
def main():
    if not COINALYZE_API_KEY:
        print("COINALYZE_API_KEY が未設定です", file=sys.stderr)
        sys.exit(1)

    state = load_state()

    # -------------------------------------------------------------
    # 初回起動(state.jsonがまだ存在しない、または旧形式の場合)
    # -------------------------------------------------------------
    if state is None or "prev1" not in state:
        bars = confirmed_bars_only(fetch_ohlcv(from_ts=None))
        state, last_record = bootstrap_psar(bars)

        liq_map = fetch_liquidations(from_ts=last_record["t"] - 1)
        if liq_map is None:
            liq_long_usd = liq_short_usd = None  # 取得失敗: 不明
        else:
            liq = liq_map.get(last_record["t"], {"long_btc": 0, "short_btc": 0})  # 取得成功・データなし=0件
            liq_long_usd = liq.get("long_btc", 0) * last_record["close"]
            liq_short_usd = liq.get("short_btc", 0) * last_record["close"]

        record = {
            "t": last_record["t"],
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "interval": INTERVAL,
            "close": last_record["close"],
            "open": last_record["open"],
            "high": last_record["high"],
            "low": last_record["low"],
            "sar": last_record["sar"],
            "af": last_record["af"],
            "ep": last_record["ep"],
            "trend": last_record["trend"],
            "dots_since_flip": last_record["dots_since_flip"],
            "bar_confirmed": True,
            "liq_long_bybit_approx": liq_long_usd,
            "liq_short_bybit_approx": liq_short_usd,
        }
        if last_record.get("candlestick_patterns"):
            record["candlestick_patterns"] = last_record["candlestick_patterns"]
        append_log(record)
        save_state(state)
        print("初回起動(bootstrap)完了。次回実行から継続計算に入ります。")
        return

    # -------------------------------------------------------------
    # 2回目以降: 前回処理済み時刻より後の足だけを取得して継続計算
    # -------------------------------------------------------------
    last_processed_t = state["last_processed_t"]
    bars = fetch_ohlcv(from_ts=last_processed_t)
    new_bars = [b for b in confirmed_bars_only(bars) if b["t"] > last_processed_t]

    if not new_bars:
        print("新規バーなし(前回実行から進捗なし)")
        return

    # 清算データはBybit側の集計反映にタイムラグがあるため、
    # 直近2時間分を広めに取得し、後段でバックフィル(自己修復)に使う
    LIQ_BACKFILL_LOOKBACK = 60 * 60 * 2
    liq_map = fetch_liquidations(from_ts=last_processed_t - LIQ_BACKFILL_LOOKBACK)

    # 上位足トレンド方向は、今回取得した最新バーの時刻・終値を基準に1回だけ計算する
    # (new_barsが複数本の巻き戻し処理でも、同一の基準値を全バーに適用する簡易実装)
    latest_bar = new_bars[-1]
    trend_directions = fetch_trend_directions(latest_bar["t"], latest_bar["c"])
    # 1時間足SAR・全体L/S比も同様に、最新バー基準で1回だけ計算する
    context_values = {}
    context_values.update(fetch_sar_1h(latest_bar["t"]))
    context_values.update(fetch_long_short(latest_bar["t"]))

    notified_any = False

    for bar in new_bars:
        state, record = step_psar(state, bar)
        record["recorded_at"] = datetime.now(timezone.utc).isoformat()
        record["interval"] = INTERVAL
        record["bar_confirmed"] = True  # 確定足のみで計算した行の目印(修正前の行には無い)

        for key, val in trend_directions.items():
            if val is not None:
                record[key] = val
        for key, val in context_values.items():
            if val is not None:
                record[key] = val

        if liq_map is None:
            record["liq_long_bybit_approx"] = None
            record["liq_short_bybit_approx"] = None
        else:
            liq = liq_map.get(bar["t"], {"long_btc": 0, "short_btc": 0})
            record["liq_long_bybit_approx"] = liq.get("long_btc", 0) * bar["c"]
            record["liq_short_bybit_approx"] = liq.get("short_btc", 0) * bar["c"]

        # 接近判定は、この行をログに書く前に確定させておく
        # (後からログだけを見て「この時点で通知が送られたか」が分かるようにするため)
        # ①絶対距離が閾値以内、②1本での縮小幅(速度)が閾値以上、のいずれかで発火
        approach_fired = False
        approach_reason = None
        if not record["reversed"]:
            distance_pct = abs(bar["c"] - record["sar"]) / bar["c"] * 100
            prev_distance_pct = state.get("prev_distance_pct")
            velocity_pt = None
            if prev_distance_pct is not None:
                velocity_pt = prev_distance_pct - distance_pct  # 正の値=縮小

            if not state.get("approach_notified", False):
                if distance_pct <= APPROACH_THRESHOLD_PCT:
                    approach_fired = True
                    approach_reason = "距離"
                elif velocity_pt is not None and velocity_pt >= VELOCITY_THRESHOLD_PT:
                    approach_fired = True
                    approach_reason = "速度"

            if approach_fired:
                record["distance_pct"] = round(distance_pct, 4)
                if velocity_pt is not None:
                    record["velocity_pt"] = round(velocity_pt, 4)
                record["approach_reason"] = approach_reason

            # 次のバーで速度を計算できるよう、今回の距離を保存しておく
            state["prev_distance_pct"] = distance_pct
        else:
            # 転換が起きたら、次のトレンドの立ち上がりであり比較対象が変わるため
            # 速度計算の基準もリセットする
            state["prev_distance_pct"] = None

        # 抑制フラグは「絶対距離が閾値以内に入ったか」だけで立てる。
        # 距離型は定義上必ず閾値以内なので毎回抑制対象になるが、
        # 速度型は「大きく動いたが、まだ距離自体は遠い」場合は抑制せず、
        # 同じトレンド中に再度の急接近があれば重ねて通知できるようにする。
        if approach_fired and not record["reversed"] and distance_pct <= APPROACH_THRESHOLD_PCT:
            state["approach_notified"] = True

        if not record.get("candlestick_patterns"):
            record.pop("candlestick_patterns", None)

        append_log({k: v for k, v in record.items() if k != "reversed"})

        is_new_flip = record["reversed"] and (state.get("last_notified_flip_t") != bar["t"])
        if is_new_flip:
            notify_discord(record)
            state["last_notified_flip_t"] = bar["t"]
            notified_any = True
            print(f"=> 転換1点目を検知し、Discordに通知しました (t={bar['t']})", file=sys.stderr)

        if record["dots_since_flip"] == 2 and state.get("last_notified_dot2_t") != bar["t"]:
            # 判断用の通知。失敗しても記録と他の通知は止めない
            try:
                notify_dot2(record)
                state["last_notified_dot2_t"] = bar["t"]
                notified_any = True
                print(f"=> 2点目の確定を通知しました (t={bar['t']})", file=sys.stderr)
            except Exception as e:
                print(f"2点目の通知に失敗(処理は継続): {e}", file=sys.stderr)

        if record["reversed"]:
            # 転換が起きたら、次のトレンドに向けて接近通知のフラグをリセット
            state["approach_notified"] = False
        elif approach_fired:
            notify_approach(record, record["distance_pct"], approach_reason, record.get("velocity_pt"))
            print(
                f"=> SAR接近を検知し、Discordに通知しました "
                f"(t={bar['t']}, 理由={approach_reason}, 距離={record['distance_pct']:.2f}%, "
                f"抑制フラグ={'ON' if state.get('approach_notified') else 'OFF(再発火あり得る)'})",
                file=sys.stderr,
            )

    # 過去ログの清算データを自己修復(タイムラグで0のまま残っていたものを補正)
    if liq_map is not None:
        try:
            patched = backfill_liquidations(liq_map)
            if patched:
                print(f"清算データのバックフィル: {patched}件を補正しました")
        except Exception as e:
            # バックフィル処理自体が失敗しても、今回の新規検知・通知・ログ追記は
            # 既に完了しているため、ここで処理を止めない
            print(f"バックフィル処理に失敗(処理は継続): {e}", file=sys.stderr)


    save_state(state)
    print(f"新規バー{len(new_bars)}件を処理しました" + ("(通知あり)" if notified_any else "(通知なし)"))


if __name__ == "__main__":
    main()
