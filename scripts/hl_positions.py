"""Hyperliquid の公開データから、2つのアドレス群の BTC 無期限先物の向きを記録する。

- 上手い人の群（S）: 選んだ日のリーダーボードで成績の良いアドレス
- みんなの群（C）: 同じ日のリーダーボードから、上位に限らず無作為に選んだアドレス

読むだけで、認証・発注・口座への操作はしない。使うのは
  https://stats-data.hyperliquid.xyz/Mainnet/leaderboard （選ぶ日だけ）
  https://api.hyperliquid.xyz/info （clearinghouseState と metaAndAssetCtxs）

後から成績で選び直すと結果が良く見えるだけになるので、アドレス群は選んだ日付・基準ごと
data/hl_positions/cohorts/cohort_YYYYMMDD.json に固定して保存し、上書きしない。
記録に使う群は data/hl_positions/cohorts/ACTIVE.txt に書いた1つだけ。
選んだ日（selected_at）より後の記録だけが測定に使える。

使い方:
  python scripts/hl_positions.py record          # 15分ごとの記録（群がまだ無ければ最初に選ぶ）
  python scripts/hl_positions.py select --new     # 新しい日付で選び直す（古い群は残す。ACTIVE は切り替えない）
"""
import argparse
import csv
import datetime as dt
import gzip
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "hl_positions")
COHORT_DIR = os.path.join(ROOT, "cohorts")
RAW_DIR = os.path.join(ROOT, "raw")
SUMMARY = os.path.join(ROOT, "summary.csv")
ACTIVE = os.path.join(COHORT_DIR, "ACTIVE.txt")

INFO_URL = "https://api.hyperliquid.xyz/info"
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
UA = "btc-oi-recorder (public data reader)"

# 選び方（変えるときは新しい日付の群として選び直す。古い群の基準は変えない）
CRITERIA = {
    "version": 1,
    "skilled": {
        "n": 150,
        "min_account_value": 100_000,
        "require": "allTime pnl > 0 and month pnl > 0 and month volume > 0",
        "max_month_volume_to_equity": 100,  # これを超える回転はマーケットメイカー扱いで外す（向きが意味を持たないため）
        "rank_by": "allTime pnl (desc)",
    },
    "crowd": {
        "n": 300,
        "min_account_value": 1_000,
        "require": "month volume > 0 (直近1か月に取引あり)",
        "max_month_volume_to_equity": 100,
        "exclude": "skilled に選んだアドレス",
        "sampling": "一様な無作為抽出",
        "seed": None,  # 選ぶ日の YYYYMMDD を入れる
    },
}

SLEEP_BETWEEN = 0.1  # clearinghouseState・spotClearinghouseState は各重み2、1分1200まで。450件×2回を約4〜5分に散らす

# 現物のBTCとして数えるトークン名（Hyperliquid内の現物残高。UBTC = Unit経由のBTC）
SPOT_BTC_COINS = {"UBTC", "BTC", "WBTC"}
SPOT_ADDED = "2026-12-28"  # この日の追加以降の行だけ現物の列が入る


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def http_json(url, payload=None, timeout=30, tries=4):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method="POST" if payload is not None else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(2 ** (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(2 ** (i + 1))
    raise last


def fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


# ---------- 選ぶ ----------

def parse_leaderboard(lb):
    rows = lb.get("leaderboardRows", lb if isinstance(lb, list) else [])
    out = []
    for r in rows:
        addr = (r.get("ethAddress") or "").lower()
        if not addr.startswith("0x"):
            continue
        perf = {}
        for item in r.get("windowPerformances", []):
            if isinstance(item, (list, tuple)) and len(item) == 2:
                name, p = item
                perf[name] = {k: fnum(p.get(k)) for k in ("pnl", "roi", "vlm")}
        out.append({
            "address": addr,
            "account_value": fnum(r.get("accountValue")),
            "display_name": r.get("displayName"),
            "perf": perf,
        })
    return out


def _turnover(r):
    av = r["account_value"]
    return r["perf"].get("month", {}).get("vlm", 0.0) / av if av > 0 else float("inf")


def select(rows, date_str):
    cs, cc = CRITERIA["skilled"], CRITERIA["crowd"]

    def p(r, w, k):
        return r["perf"].get(w, {}).get(k, 0.0)

    skilled_pool = [r for r in rows
                    if r["account_value"] >= cs["min_account_value"]
                    and p(r, "allTime", "pnl") > 0 and p(r, "month", "pnl") > 0 and p(r, "month", "vlm") > 0
                    and _turnover(r) <= cs["max_month_volume_to_equity"]]
    skilled_pool.sort(key=lambda r: p(r, "allTime", "pnl"), reverse=True)
    skilled = skilled_pool[:cs["n"]]
    taken = {r["address"] for r in skilled}

    crowd_pool = [r for r in rows
                  if r["account_value"] >= cc["min_account_value"]
                  and p(r, "month", "vlm") > 0
                  and _turnover(r) <= cc["max_month_volume_to_equity"]
                  and r["address"] not in taken]
    crowd_pool.sort(key=lambda r: r["address"])  # 抽出を再現できるよう順番を固定してから引く
    seed = int(date_str)
    rng = random.Random(seed)
    crowd = rng.sample(crowd_pool, min(cc["n"], len(crowd_pool)))

    def slim(r, rank=None):
        d = {"address": r["address"], "account_value": round(r["account_value"], 2)}
        for w in ("day", "week", "month", "allTime"):
            if w in r["perf"]:
                d[w] = {k: round(v, 4) for k, v in r["perf"][w].items()}
        if rank is not None:
            d["rank"] = rank
        return d

    crit = json.loads(json.dumps(CRITERIA))
    crit["crowd"]["seed"] = seed
    return {
        "cohort_id": f"cohort_{date_str}",
        "selected_at": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": LEADERBOARD_URL,
        "note": "この時点のリーダーボードだけで選んだ。selected_at より後の記録だけを測定に使う。"
                "同じ群を後から成績で選び直さないこと（選び直すときは新しい日付の群にする）。",
        "criteria": crit,
        "pool_sizes": {"leaderboard_rows": len(rows), "skilled_pool": len(skilled_pool), "crowd_pool": len(crowd_pool)},
        "skilled": [slim(r, i + 1) for i, r in enumerate(skilled)],
        "crowd": [slim(r) for r in crowd],
    }


def do_select(make_active):
    os.makedirs(COHORT_DIR, exist_ok=True)
    date_str = now_utc().strftime("%Y%m%d")
    path = os.path.join(COHORT_DIR, f"cohort_{date_str}.json")
    if os.path.exists(path):
        print(f"{path} は既にあるので上書きしない")
        return path
    lb = http_json(LEADERBOARD_URL, timeout=120)
    rows = parse_leaderboard(lb)
    if not rows:
        raise SystemExit("リーダーボードが読めなかった（形が変わった可能性）")
    cohort = select(rows, date_str)
    if len(cohort["skilled"]) < 20 or len(cohort["crowd"]) < 50:
        raise SystemExit(f"選べた数が少なすぎる: {cohort['pool_sizes']}")
    with open(path, "w") as f:
        json.dump(cohort, f, ensure_ascii=False, indent=1)
    # 選んだ時点のリーダーボード（$1,000以上の行）を、選んだ根拠として残す
    snap = os.path.join(COHORT_DIR, f"leaderboard_{date_str}.json.gz")
    keep = [{"a": r["address"], "av": round(r["account_value"], 2), "p": r["perf"]}
            for r in rows if r["account_value"] >= 1000]
    with gzip.open(snap, "wt") as f:
        json.dump({"fetched_at": cohort["selected_at"], "rows": keep}, f, separators=(",", ":"))
    if make_active:
        with open(ACTIVE, "w") as f:
            f.write(cohort["cohort_id"] + "\n")
    print(f"選んだ: {cohort['cohort_id']} skilled={len(cohort['skilled'])} crowd={len(cohort['crowd'])} pools={cohort['pool_sizes']}")
    return path


def load_active():
    if not os.path.exists(ACTIVE):
        do_select(make_active=True)
    cid = open(ACTIVE).read().strip()
    with open(os.path.join(COHORT_DIR, f"{cid}.json")) as f:
        return json.load(f)


# ---------- 記録する ----------

def btc_market():
    meta, ctxs = http_json(INFO_URL, {"type": "metaAndAssetCtxs"})
    for u, c in zip(meta["universe"], ctxs):
        if u.get("name") == "BTC":
            return {"mark": fnum(c.get("markPx")), "oi_btc": fnum(c.get("openInterest")),
                    "funding": fnum(c.get("funding"))}
    return {}


def read_position(addr):
    st = http_json(INFO_URL, {"type": "clearinghouseState", "user": addr}, timeout=20)
    av = fnum((st.get("marginSummary") or {}).get("accountValue"))
    pos = None
    for ap in st.get("assetPositions", []):
        p = ap.get("position") or {}
        if p.get("coin") == "BTC":
            pos = p
            break
    if not pos or fnum(pos.get("szi")) == 0:
        return {"av": av, "szi": 0.0}
    lev = pos.get("leverage") or {}
    return {"av": av, "szi": fnum(pos.get("szi")), "entry": fnum(pos.get("entryPx")),
            "value": fnum(pos.get("positionValue")), "lev": fnum(lev.get("value")),
            "cross": 1 if lev.get("type") == "cross" else 0,
            "upnl": fnum(pos.get("unrealizedPnl")), "liq": fnum(pos.get("liquidationPx"), None)}


SEEN_BTC_LIKE = set()  # 名前にBTCを含む現物トークン（数え漏れの確認用にログへ出す）


def read_spot_btc(addr):
    """Hyperliquid内の現物BTC残高（数量）。読めなければ例外。"""
    st = http_json(INFO_URL, {"type": "spotClearinghouseState", "user": addr}, timeout=20)
    tot = 0.0
    for b in st.get("balances", []):
        if "BTC" in str(b.get("coin", "")).upper():
            SEEN_BTC_LIKE.add(str(b.get("coin")))
        if str(b.get("coin", "")).upper() in SPOT_BTC_COINS:
            tot += fnum(b.get("total"))
    return tot


def aggregate(results, mark):
    ok = [r for r in results if r is not None]
    longs = [r for r in ok if r["szi"] > 0]
    shorts = [r for r in ok if r["szi"] < 0]

    def usd(r):
        return r.get("value") or abs(r["szi"]) * mark

    lu, su = sum(usd(r) for r in longs), sum(usd(r) for r in shorts)
    nl, ns = len(longs), len(shorts)
    # 1アドレスあたりの傾き: 符号付き名目額 ÷ 口座残高（大口に引っ張られない見方）
    exps = []
    for r in ok:
        if r["av"] > 0:
            e = (usd(r) if r["szi"] > 0 else -usd(r) if r["szi"] < 0 else 0.0) / r["av"]
            exps.append(max(-50.0, min(50.0, e)))
    exps.sort()
    med = exps[len(exps) // 2] if exps else None
    # 現物（Hyperliquid内のBTC残高）。読めた件数だけで数える
    sp = [r for r in ok if r.get("spot_btc") is not None]
    spot_holders = [r for r in sp if r["spot_btc"] > 0]
    spot_usd = sum(r["spot_btc"] for r in spot_holders) * mark
    hedged = [r for r in spot_holders if r["szi"] < 0]
    tot_incl = lu + su + spot_usd
    spot = {
        "spot_ok": len(sp), "n_spot": len(spot_holders),
        "spot_btc": round(sum(r["spot_btc"] for r in spot_holders), 6), "spot_usd": round(spot_usd),
        "n_hedge": len(hedged),
        "hedge_short_usd": round(sum(usd(r) for r in hedged)),
        "hedge_spot_usd": round(sum(r["spot_btc"] for r in hedged) * mark),
        "usd_net_incl_spot": round((lu + spot_usd - su) / tot_incl, 4) if tot_incl else None,
    }
    return {
        "n": len(results), "ok": len(ok), "n_btc": nl + ns, "n_long": nl, "n_short": ns,
        "head_net": round((nl - ns) / (nl + ns), 4) if nl + ns else None,
        "long_usd": round(lu), "short_usd": round(su),
        "usd_net": round((lu - su) / (lu + su), 4) if lu + su else None,
        "exp_mean": round(sum(exps) / len(exps), 4) if exps else None,
        "exp_median": round(med, 4) if med is not None else None,
        **spot,
        **exclude_hedged(ok, mark, usd),
    }


HEDGE_RATIO = 0.8  # 先物ショートの数量に対して、Hyperliquid内の現物BTCがこの割合以上なら「ヘッジ」とみなす


def exclude_hedged(ok, mark, usd):
    """回ごとに、ほぼ同額を現物で相殺しているショートを外した向き（2026-12-28 追加）。
    群（cohort）は変えず、その回の判定だけで外す。現物を読めなかったアドレスは外さない。"""
    def is_hedge(r):
        return r["szi"] < 0 and r.get("spot_btc") is not None and r["spot_btc"] >= HEDGE_RATIO * abs(r["szi"])
    hedges = [r for r in ok if is_hedge(r)]
    rest = [r for r in ok if not is_hedge(r)]
    longs = [r for r in rest if r["szi"] > 0]
    shorts = [r for r in rest if r["szi"] < 0]
    lu, su = sum(usd(r) for r in longs), sum(usd(r) for r in shorts)
    nl, ns = len(longs), len(shorts)
    exps = []
    for r in rest:
        if r["av"] > 0:
            e = (usd(r) if r["szi"] > 0 else -usd(r) if r["szi"] < 0 else 0.0) / r["av"]
            exps.append(max(-50.0, min(50.0, e)))
    exps.sort()
    med = exps[len(exps) // 2] if exps else None
    return {
        "xh_n_hedge": len(hedges),
        "xh_hedge_short_usd": round(sum(usd(r) for r in hedges)),
        "xh_hedge_spot_usd": round(sum(r["spot_btc"] for r in hedges) * mark),
        "xh_n": len(rest), "xh_n_long": nl, "xh_n_short": ns,
        "xh_head_net": round((nl - ns) / (nl + ns), 4) if nl + ns else None,
        "xh_long_usd": round(lu), "xh_short_usd": round(su),
        "xh_usd_net": round((lu - su) / (lu + su), 4) if lu + su else None,
        "xh_exp_mean": round(sum(exps) / len(exps), 4) if exps else None,
        "xh_exp_median": round(med, 4) if med is not None else None,
    }


SUMMARY_COLS = ["t", "t_iso", "cohort_id", "mark", "oi_btc", "funding", "elapsed_s"]
AGG_KEYS = ["n", "ok", "n_btc", "n_long", "n_short", "head_net", "long_usd", "short_usd", "usd_net", "exp_mean", "exp_median"]
# 2026-12-28 に足した現物の列（既存の列の後ろに足す。足す前の行は空）
SPOT_KEYS = ["spot_ok", "n_spot", "spot_btc", "spot_usd", "n_hedge", "hedge_short_usd", "hedge_spot_usd", "usd_net_incl_spot"]
for _p in ("s", "c"):
    SUMMARY_COLS += [f"{_p}_{k}" for k in AGG_KEYS]
for _p in ("s", "c"):
    SUMMARY_COLS += [f"{_p}_{k}" for k in SPOT_KEYS]
# 2026-12-28 に足した、ほぼ同額ヘッジを外した向きの列（さらに後ろに足す）
XH_KEYS = ["xh_n_hedge", "xh_hedge_short_usd", "xh_hedge_spot_usd", "xh_n", "xh_n_long", "xh_n_short", "xh_head_net",
           "xh_long_usd", "xh_short_usd", "xh_usd_net", "xh_exp_mean", "xh_exp_median"]
for _p in ("s", "c"):
    SUMMARY_COLS += [f"{_p}_{k}" for k in XH_KEYS]
RAW_COLS = ["t", "g", "i", "ok", "av", "szi", "entry", "lev", "cross", "upnl", "liq", "spot_btc"]


def ensure_header(path, cols):
    """列を後ろに足したとき、既存ファイルの見出し行だけを新しい列名にそろえる（古い行は後ろが空のまま）。"""
    if not os.path.exists(path):
        return True
    with open(path) as f:
        lines = f.read().split("\n")
    want = ",".join(cols)
    if lines and lines[0] != want:
        old = lines[0].split(",")
        if old != cols[:len(old)]:
            raise SystemExit(f"{path} の見出しが想定と違う: {lines[0][:80]}")
        lines[0] = want
        with open(path, "w") as f:
            f.write("\n".join(lines))
    return False


def fmt(x):
    if x is None:
        return ""
    if isinstance(x, float):
        return f"{x:.10g}"
    return str(x)


def do_record():
    cohort = load_active()
    start = now_utc()
    t = int(start.timestamp()) // 900 * 900  # 15分の区切りにそろえる（実際に読んだ時刻は elapsed_s と raw の行順で分かる）
    if os.path.exists(SUMMARY):
        with open(SUMMARY) as f:
            last = f.read().strip().splitlines()[-1].split(",")[0]
        if last == str(t):
            print(f"{t} の区切りは記録済みなので飛ばす")
            return
    market = btc_market()
    mark = market.get("mark") or 0.0

    groups = {"s": [r["address"] for r in cohort["skilled"]], "c": [r["address"] for r in cohort["crowd"]]}
    results = {"s": [], "c": []}
    errors = 0
    # 2群を交互に読み、読む時刻のずれが片方に偏らないようにする
    order = []
    for i in range(max(len(groups["s"]), len(groups["c"]))):
        for g in ("s", "c"):
            if i < len(groups[g]):
                order.append((g, i))
    raw_rows = []
    spot_errors = 0
    for g, i in order:
        try:
            r = read_position(groups[g][i])
        except Exception as e:  # 1件の失敗で全体を止めない
            r = None
            errors += 1
            if errors <= 3:
                print(f"read failed {g}{i}: {e!r}", file=sys.stderr)
        time.sleep(SLEEP_BETWEEN)
        if r is not None:
            try:
                r["spot_btc"] = read_spot_btc(groups[g][i])
            except Exception as e:
                r["spot_btc"] = None
                spot_errors += 1
                if spot_errors <= 3:
                    print(f"spot read failed {g}{i}: {e!r}", file=sys.stderr)
            time.sleep(SLEEP_BETWEEN)
        results[g].append(r)
        if r is None:
            raw_rows.append([t, g, i, 0] + [""] * 8)
        else:
            raw_rows.append([t, g, i, 1, round(r["av"], 2), r["szi"], r.get("entry"), r.get("lev"),
                             r.get("cross"), round(r["upnl"], 2) if "upnl" in r else None, r.get("liq"),
                             r.get("spot_btc")])
    elapsed = int((now_utc() - start).total_seconds())

    total_ok = sum(1 for g in results for r in results[g] if r is not None)
    if total_ok == 0:
        raise SystemExit("どのアドレスも読めなかった")

    os.makedirs(RAW_DIR, exist_ok=True)
    day = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")
    raw_path = os.path.join(RAW_DIR, f"{day}.csv")
    new = ensure_header(raw_path, RAW_COLS)
    with open(raw_path, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(RAW_COLS)
        for row in raw_rows:
            w.writerow([fmt(x) for x in row])

    row = {"t": t, "t_iso": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "cohort_id": cohort["cohort_id"], "mark": mark, "oi_btc": market.get("oi_btc"),
           "funding": market.get("funding"), "elapsed_s": elapsed}
    for g in ("s", "c"):
        for k, v in aggregate(results[g], mark).items():
            row[f"{g}_{k}"] = v
    new = ensure_header(SUMMARY, SUMMARY_COLS)
    with open(SUMMARY, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(SUMMARY_COLS)
        w.writerow([fmt(row.get(c)) for c in SUMMARY_COLS])
    print(json.dumps(row, ensure_ascii=False))
    print(f"spot: read errors={spot_errors}, BTCを含む現物トークン={sorted(SEEN_BTC_LIKE)}")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("record")
    s = sub.add_parser("select")
    s.add_argument("--new", action="store_true", help="今日の日付で新しい群を作る（ACTIVE は変えない）")
    s.add_argument("--activate", action="store_true", help="作った群を ACTIVE にする")
    a = ap.parse_args()
    if a.cmd == "record":
        do_record()
    else:
        do_select(make_active=a.activate or not os.path.exists(ACTIVE))


if __name__ == "__main__":
    main()
