"""ローソク足の型の自動判定（記録用。予想や判断には使わない）。

2点目の足が閉じた時点（t_end）までに閉じた足だけを使い、「最後に閉じた足で終わる型」を判定する。
15分足と1時間足（閉じた1時間足だけ）の2つで判定し、見つかった型をビットの並び（PATTERNS の順）で返す。

共通の決まり（数値はここで固定し、変えるときは版を上げる）:
- 実体 body=|c-o|、値幅 rng=h-l。陽線 c>o、陰線 c<o
- 長い足: 実体が値幅の50%以上、かつ直前10本の実体の平均以上
- 小さい足: 実体が値幅の30%以下。十字線: 実体が値幅の10%以下
- 直前の流れ: 型の最初の足の1本前の終値と、その8本前の終値の比較（上なら上昇、下なら下落）
- 窓: 実体どうしの窓（前の足の実体と次の足の実体が、価格の0.03%より大きく離れている）。Abandoned Baby だけは定義どおり髭どうしの窓
- 同じ値: 価格の0.03%以内
暗号資産は24時間取引で、次の足の始値が前の足の終値とほぼ同じになるため、窓を使う型（Abandoned Baby、Two Black Gapping、
Breakaway、Upside Tasuki Gap）はほとんど出ない。定義をゆるめずにそのまま記録する。
"""
VERSION = 1
PATTERNS = (
    ("bull_3ls", "Bullish Three Line Strike"),
    ("bear_3ls", "Bearish Three Line Strike"),
    ("three_black_crows", "Three Black Crows"),
    ("evening_star", "Evening Star"),
    ("bull_abandoned_baby", "Bullish Abandoned Baby"),
    ("two_black_gapping", "Two Black Gapping"),
    ("inverted_hammer", "Inverted Hammer"),
    ("bear_breakaway", "Bearish Breakaway"),
    ("matching_low", "Matching Low"),
    ("upside_tasuki_gap", "Upside Tasuki Gap"),
)
LONG_BODY_RANGE, SMALL_BODY, DOJI_BODY, TREND_LOOKBACK, EQ_TOL, GAP_MIN = 0.5, 0.3, 0.1, 8, 0.0003, 0.0003


def _f(b):
    o, h, l, c = (float(b[k]) for k in ("o", "h", "l", "c"))
    body, rng = abs(c - o), max(h - l, 1e-9)
    return {"o": o, "h": h, "l": l, "c": c, "body": body, "rng": rng, "up": c > o, "dn": c < o,
            "top": max(o, c), "bot": min(o, c)}


def detect(bars):
    """bars: 古い順の足（o,h,l,c を持つ dict）。最後の足で終わる型のキーの集合を返す。足りない分は判定しない。"""
    if len(bars) < 20:
        return set()
    B = [_f(b) for b in bars]
    n = len(B)
    found = set()

    def avg_body(i):  # i 本目の直前10本の実体の平均
        w = B[max(0, i - 10):i]
        return sum(x["body"] for x in w) / len(w) if w else 0

    def long_(i):
        return B[i]["body"] >= LONG_BODY_RANGE * B[i]["rng"] and B[i]["body"] >= avg_body(i)

    def small(i):
        return B[i]["body"] <= SMALL_BODY * B[i]["rng"]

    def trend_before(i):  # 型の最初の足 i の前の流れ。+1 上昇、-1 下落、0 なし
        a, b = i - 1, i - 1 - TREND_LOOKBACK
        if b < 0:
            return 0
        d = B[a]["c"] - B[b]["c"]
        return 1 if d > 0 else -1 if d < 0 else 0

    def eq(x, y):
        return abs(x - y) <= EQ_TOL * y

    def gap_below(upper, lower):  # lower が upper より窓を空けて下にある（upper > lower）
        return upper - lower > GAP_MIN * upper

    L = n - 1
    # 1) Bullish Three Line Strike: 陰線3本（終値が順に下がる）→ 4本目の陽線が3本目の終値以下で始まり、1本目の始値より上で引ける
    a, b, c, d = B[L - 3], B[L - 2], B[L - 1], B[L]
    if a["dn"] and b["dn"] and c["dn"] and a["c"] > b["c"] > c["c"] and d["up"] and d["o"] <= c["c"] and d["c"] > a["o"]:
        found.add("bull_3ls")
    # 2) Bearish Three Line Strike: 陽線3本（終値が順に上がる）→ 4本目の陰線が3本目の終値以上で始まり、1本目の始値より下で引ける
    if a["up"] and b["up"] and c["up"] and a["c"] < b["c"] < c["c"] and d["dn"] and d["o"] >= c["c"] and d["c"] < a["o"]:
        found.add("bear_3ls")
    # 3) Three Black Crows: 上昇の後、長めの陰線3本。2・3本目は前の実体の中で始まり、終値は順に下がり、安値近く（下髭が値幅の25%以下）で引ける
    x, y, z = B[L - 2], B[L - 1], B[L]
    if (trend_before(L - 2) > 0 and all(k["dn"] and k["body"] >= LONG_BODY_RANGE * k["rng"] and (k["c"] - k["l"]) <= 0.25 * k["rng"] for k in (x, y, z))
            and x["c"] <= y["o"] <= x["o"] and y["c"] <= z["o"] <= y["o"] and x["c"] > y["c"] > z["c"]):
        found.add("three_black_crows")
    # 4) Evening Star: 上昇の後、長い陽線 → 実体が1本目の終値以上にある小さい足 → 1本目の実体の中心より下で引ける陰線
    if (trend_before(L - 2) > 0 and x["up"] and long_(L - 2) and small(L - 1) and y["bot"] >= x["c"]
            and z["dn"] and z["c"] < (x["o"] + x["c"]) / 2):
        found.add("evening_star")
    # 5) Bullish Abandoned Baby: 下落の後、長い陰線 → 髭ごと下に離れた十字線 → 髭ごと上に離れた陽線
    if (trend_before(L - 2) < 0 and x["dn"] and long_(L - 2) and y["body"] <= DOJI_BODY * y["rng"] and y["h"] < x["l"]
            and z["up"] and z["l"] > y["h"]):
        found.add("bull_abandoned_baby")
    # 6) Two Black Gapping: 上昇の後、実体の窓を空けて下に始まる陰線 → 高値も終値も下げた陰線
    if (trend_before(L - 2) > 0 and y["dn"] and gap_below(x["bot"], y["top"]) and z["dn"] and z["h"] < y["h"] and z["c"] < y["c"]):
        found.add("two_black_gapping")
    # 7) Inverted Hammer: 下落の後、小さい実体が下にあり、上髭が実体の2倍以上、下髭が値幅の10%以下
    if trend_before(L) < 0 and small(L) and (z["h"] - z["top"]) >= 2 * z["body"] and (z["bot"] - z["l"]) <= 0.1 * z["rng"]:
        found.add("inverted_hammer")
    # 8) Bearish Breakaway: 上昇の後、長い陽線 → 実体の窓を空けた陽線 → 2本続けて終値が上がる → 長い陰線が1本目の終値と2本目の実体の間（窓の中）で引ける
    if True:
        p, q, r, s, t = B[L - 4], B[L - 3], B[L - 2], B[L - 1], B[L]
        if (trend_before(L - 4) > 0 and p["up"] and long_(L - 4) and q["up"] and gap_below(q["bot"], p["c"])
                and r["c"] > q["c"] and s["c"] > r["c"] and t["dn"] and long_(L) and p["c"] < t["c"] < q["bot"]):
            found.add("bear_breakaway")
    # 9) Matching Low: 下落の後、長い陰線 → 終値がほぼ同じ陰線
    if trend_before(L - 1) < 0 and y["dn"] and long_(L - 1) and z["dn"] and eq(z["c"], y["c"]):
        found.add("matching_low")
    # 10) Upside Tasuki Gap: 上昇の中、陽線 → 実体の窓を空けた陽線 → 2本目の実体の中で始まり、窓の中で引ける陰線（窓は埋めない）
    if (trend_before(L - 2) > 0 and x["up"] and y["up"] and gap_below(y["bot"], x["c"]) and z["dn"]
            and y["bot"] <= z["o"] <= y["top"] and x["c"] < z["c"] < y["bot"]):
        found.add("upside_tasuki_gap")
    return found


def mask(found):
    return sum(1 << i for i, (k, _) in enumerate(PATTERNS) if k in found)


def names(m):
    return [nm for i, (_, nm) in enumerate(PATTERNS) if m >> i & 1]
