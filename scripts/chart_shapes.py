"""チャートの形（記録用）。直近96本の15分足（24時間）の山と谷の並びから、2点目の足が閉じた時点でできている形を判定する。
窓（ギャップ）を前提にしない形だけ。予想や的中率は出さない。記録ページの説明・向きと同じ順に並べる（ビットの順）。

山と谷: 高値・安値が直前の極値から SWING 以上逆に動いたら、その極値を山（谷）として確定する（最後の未確定の極値は使わない）。
- ダブルトップ: 直近2つの山がほぼ同じ高さ（EQ 以内）で8本以上離れ、間の谷が山より DEPTH 以上低い。2つ目の山が直近 RECENT 本以内で、
  今の終値が間の谷（ネックライン）より下。ダブルボトムはその逆
- 三尊: 直近3つの山で、真ん中が両肩より HEAD 以上高く、両肩の高さの差が SHOULDER 以内。右肩が直近 RECENT 本以内で、
  今の終値が2つの谷を結んだ線（ネックライン）を今の足まで延ばした値より下。逆三尊はその逆
- 三角持ち合い: 直近の山2つが切り下がり、谷2つが切り上がり、最後の山と谷の幅が前の山と谷の幅の SHRINK 以下。最後の山か谷が直近 24本以内。
  今の終値が最後の山より上なら上抜け、最後の谷より下なら下抜け、間なら収束中
"""
VERSION = 2  # 2: detect_seq で形ごとの始まりと終わり（抜けた足）を出す。判定そのものは1と同じ
N = 96
SWING, EQ, DEPTH, HEAD, SHOULDER, SHRINK, RECENT = 0.006, 0.004, 0.01, 0.003, 0.006, 0.6, 48

PATTERNS = [
    ("double_top", "Double Top"),
    ("double_bottom", "Double Bottom"),
    ("head_shoulders", "Head and Shoulders"),
    ("inv_head_shoulders", "Inverse Head and Shoulders"),
    ("triangle", "Triangle (converging)"),
    ("triangle_up", "Triangle breakout up"),
    ("triangle_down", "Triangle breakout down"),
]


def pivots(hh, ll, th=SWING):
    """山('H')と谷('L')を (種類, 位置, 値) で古い順に返す。"""
    piv = []
    d = 0
    hi_i = lo_i = 0
    for i in range(1, len(hh)):
        if d >= 0:
            if hh[i] >= hh[hi_i]:
                hi_i = i
            if ll[i] < hh[hi_i] * (1 - th):
                piv.append(("H", hi_i, hh[hi_i]))
                d, lo_i = -1, i
                continue
        if d <= 0:
            if ll[i] <= ll[lo_i]:
                lo_i = i
            if hh[i] > ll[lo_i] * (1 + th):
                piv.append(("L", lo_i, ll[lo_i]))
                d, hi_i = 1, i
    return piv


def detect(bars):
    """bars: 古い順の15分足（o,h,l,c を持つ dict）。最後の N 本で判定する。足りなければ空。"""
    if len(bars) < N:
        return set()
    bars = bars[-N:]
    hh = [float(b["h"]) for b in bars]
    ll = [float(b["l"]) for b in bars]
    p = float(bars[-1]["c"])
    last = N - 1
    pv = pivots(hh, ll)
    Hs = [x for x in pv if x[0] == "H"]
    Ls = [x for x in pv if x[0] == "L"]
    found = set()
    if len(Hs) >= 2:
        a, b = Hs[-2], Hs[-1]
        mid = [x for x in Ls if a[1] < x[1] < b[1]]
        if mid and abs(a[2] / b[2] - 1) <= EQ and b[1] - a[1] >= 8 and last - b[1] <= RECENT:
            neck = min(x[2] for x in mid)
            if neck <= min(a[2], b[2]) * (1 - DEPTH) and p < neck:
                found.add("double_top")
    if len(Ls) >= 2:
        a, b = Ls[-2], Ls[-1]
        mid = [x for x in Hs if a[1] < x[1] < b[1]]
        if mid and abs(a[2] / b[2] - 1) <= EQ and b[1] - a[1] >= 8 and last - b[1] <= RECENT:
            neck = max(x[2] for x in mid)
            if neck >= max(a[2], b[2]) * (1 + DEPTH) and p > neck:
                found.add("double_bottom")

    def neckline(t1, t2):
        if t2[1] == t1[1]:
            return t2[2]
        return t2[2] + (t2[2] - t1[2]) / (t2[1] - t1[1]) * (last - t2[1])

    if len(Hs) >= 3:
        a, m, z = Hs[-3:]
        t1 = [x for x in Ls if a[1] < x[1] < m[1]]
        t2 = [x for x in Ls if m[1] < x[1] < z[1]]
        if (t1 and t2 and m[2] >= max(a[2], z[2]) * (1 + HEAD) and abs(a[2] / z[2] - 1) <= SHOULDER
                and last - z[1] <= RECENT):
            t1 = min(t1, key=lambda x: x[2]); t2 = min(t2, key=lambda x: x[2])
            if p < neckline(t1, t2):
                found.add("head_shoulders")
    if len(Ls) >= 3:
        a, m, z = Ls[-3:]
        t1 = [x for x in Hs if a[1] < x[1] < m[1]]
        t2 = [x for x in Hs if m[1] < x[1] < z[1]]
        if (t1 and t2 and m[2] <= min(a[2], z[2]) * (1 - HEAD) and abs(a[2] / z[2] - 1) <= SHOULDER
                and last - z[1] <= RECENT):
            t1 = max(t1, key=lambda x: x[2]); t2 = max(t2, key=lambda x: x[2])
            if p > neckline(t1, t2):
                found.add("inv_head_shoulders")
    if len(Hs) >= 2 and len(Ls) >= 2:
        h1, h2, l1, l2 = Hs[-2], Hs[-1], Ls[-2], Ls[-1]
        w0, w1 = h1[2] - l1[2], h2[2] - l2[2]
        if h2[2] < h1[2] and l2[2] > l1[2] and w0 > 0 and w1 <= SHRINK * w0 and last - max(h2[1], l2[1]) <= 24:
            found.add("triangle_up" if p > h2[2] else "triangle_down" if p < l2[2] else "triangle")
    return found


def mask(found):
    return sum(1 << i for i, (k, _) in enumerate(PATTERNS) if k in found)


def detect_seq(bars):
    """detect と同じ形を、24時間の中で起きた順に並べて返す（2027-01-01、Yuukiさんの依頼「こうなって→こうなって→今はこう」）。
    各要素は dict(k=形, i0=形の最初の山か谷の位置, i1=ネックラインや持ち合いを抜けた足の位置（収束中は最後の足）, done=済んだ形か)。
    位置は最後の N 本の中の番号（0＝一番古い、N-1＝2点目の足）。済んだ形を抜けた足の順に並べ、収束中の形を最後に置く。"""
    if len(bars) < N:
        return []
    found = detect(bars)
    if not found:
        return []
    bars = bars[-N:]
    hh = [float(b["h"]) for b in bars]
    ll = [float(b["l"]) for b in bars]
    cc = [float(b["c"]) for b in bars]
    last = N - 1
    pv = pivots(hh, ll)
    Hs = [x for x in pv if x[0] == "H"]
    Ls = [x for x in pv if x[0] == "L"]

    def first(after, cond):
        for i in range(after + 1, N):
            if cond(i):
                return i
        return last

    def line(t1, t2, i):
        if t2[1] == t1[1]:
            return t2[2]
        return t2[2] + (t2[2] - t1[2]) / (t2[1] - t1[1]) * (i - t2[1])

    out = []
    if "double_top" in found:
        a, b = Hs[-2], Hs[-1]
        neck = min(x[2] for x in Ls if a[1] < x[1] < b[1])
        out.append(dict(k="double_top", i0=a[1], i1=first(b[1], lambda i: cc[i] < neck), done=True))
    if "double_bottom" in found:
        a, b = Ls[-2], Ls[-1]
        neck = max(x[2] for x in Hs if a[1] < x[1] < b[1])
        out.append(dict(k="double_bottom", i0=a[1], i1=first(b[1], lambda i: cc[i] > neck), done=True))
    if "head_shoulders" in found:
        a, m, z = Hs[-3:]
        t1 = min([x for x in Ls if a[1] < x[1] < m[1]], key=lambda x: x[2])
        t2 = min([x for x in Ls if m[1] < x[1] < z[1]], key=lambda x: x[2])
        out.append(dict(k="head_shoulders", i0=a[1], i1=first(z[1], lambda i: cc[i] < line(t1, t2, i)), done=True))
    if "inv_head_shoulders" in found:
        a, m, z = Ls[-3:]
        t1 = max([x for x in Hs if a[1] < x[1] < m[1]], key=lambda x: x[2])
        t2 = max([x for x in Hs if m[1] < x[1] < z[1]], key=lambda x: x[2])
        out.append(dict(k="inv_head_shoulders", i0=a[1], i1=first(z[1], lambda i: cc[i] > line(t1, t2, i)), done=True))
    for k in ("triangle", "triangle_up", "triangle_down"):
        if k in found:
            h1, h2, l1, l2 = Hs[-2], Hs[-1], Ls[-2], Ls[-1]
            i0 = min(h1[1], l1[1])
            if k == "triangle":
                out.append(dict(k=k, i0=i0, i1=last, done=False))
            else:
                up = k == "triangle_up"
                out.append(dict(k=k, i0=i0, i1=first(max(h2[1], l2[1]), lambda i: cc[i] > h2[2] if up else cc[i] < l2[2]), done=True))
    out.sort(key=lambda x: (not x["done"], x["i1"], x["i0"]))
    return out


def seq_code(seq):
    """記録ページへのリンク用に、形を PATTERNS の順（ビットの順）に3つまで、始まりと終わりを各1文字（3本＝45分単位の36進、
    0＝一番古い）で並べた6文字。無い所は '--'。"""
    B = "0123456789abcdefghijklmnopqrstuvwxyz"
    order = [k for k, _ in PATTERNS]
    items = sorted(seq, key=lambda x: order.index(x["k"]))[:3]
    s = "".join(B[min(35, x["i0"] // 3)] + B[min(35, x["i1"] // 3)] for x in items)
    return s + "-" * (6 - len(s))
