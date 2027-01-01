"""Hyperliquid のリーダーボード上位の「稼ぎ方」を調べるための公開データ集め（読むだけ）。

認証・発注・口座への操作はしない。使うのは
  https://stats-data.hyperliquid.xyz/Mainnet/leaderboard
  https://api.hyperliquid.xyz/info （userFillsByTime, userFunding, userNonFundingLedgerUpdates,
      portfolio, userFees, userRole, clearinghouseState, spotClearinghouseState,
      userVaultEquities, delegatorSummary, candleSnapshot, fundingHistory, metaAndAssetCtxs）

サンプルは選ぶ時点のリーダーボードだけで決め、後から成績で入れ替えない。
上位だけを見ると運の良い人が混ざる（生存者バイアス）ので、無作為の群と下位の群も同じやり方で集める。

使い方（GitHub Actions の hl_study.yml から）:
  python scripts/hl_study.py select --out OUTDIR
  python scripts/hl_study.py collect --sample OUTDIR/sample.json --shard 3 --nshards 12 --out OUTDIR/shard_3
  python scripts/hl_study.py market --sample OUTDIR/sample.json --shards OUTDIR --out OUTDIR/market
"""
import argparse
import datetime as dt
import glob
import gzip
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

INFO_URL = "https://api.hyperliquid.xyz/info"
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
UA = "btc-oi-recorder (public data reader)"

FILL_DAYS = 60          # 約定は直近60日（APIは各アドレスの直近1万件までしか返さない）
FUNDING_DAYS = 30       # 資金調達の受け払いは直近30日
LEDGER_DAYS = 365       # 入出金・振替は直近1年

# サンプルの決め方（変えるときは新しい日付で選び直す）
SAMPLE_RULES = {
    "version": 1,
    "groups": {
        "top_all": "全期間損益の上位100",
        "top_month": "直近1か月損益の上位100",
        "top_week": "直近1週間損益の上位60",
        "top_roi": "残高$10,000以上かつ1か月出来高が残高以上の中で、1か月ROIの上位100",
        "rand": "残高$1,000以上かつ1か月に取引ありの中から無作為に300（種=選んだ日のYYYYMMDD）",
        "bottom_month": "直近1か月損益の下位100",
        "cohort1226": "cohort_20261226 の上手い人150（建玉の15分記録がある群）",
    },
}

WEIGHT = {"clearinghouseState": 2, "spotClearinghouseState": 2, "userRole": 60}


class Limiter:
    """1分あたりの重み（IPごと1200）を超えないように待つ。"""

    def __init__(self, per_min=900):
        self.per_min = per_min
        self.events = []

    def take(self, w):
        while True:
            now = time.time()
            self.events = [(t, x) for t, x in self.events if now - t < 60]
            used = sum(x for _, x in self.events)
            if used + w <= self.per_min:
                self.events.append((now, w))
                return
            time.sleep(1.0)

    def extra(self, w):
        self.events.append((time.time(), w))


LIM = Limiter()


def http_json(url, payload=None, timeout=60, tries=6):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers,
                                         method="POST" if payload is not None else "GET")
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                time.sleep(15 * (i + 1))
                continue
            if e.code in (500, 502, 503, 504):
                time.sleep(3 * (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(3 * (i + 1))
    raise last


def info(payload, per_item=None):
    w = WEIGHT.get(payload.get("type"), 20)
    LIM.take(w)
    res = http_json(INFO_URL, payload)
    if per_item and isinstance(res, list):
        LIM.extra(len(res) // per_item)
    return res


def fnum(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def now_ms():
    return int(time.time() * 1000)


# ---------------- select ----------------

def parse_lb(lb):
    out = []
    for r in lb.get("leaderboardRows", []):
        a = (r.get("ethAddress") or "").lower()
        if not a.startswith("0x"):
            continue
        perf = {}
        for item in r.get("windowPerformances", []):
            if isinstance(item, (list, tuple)) and len(item) == 2:
                perf[item[0]] = {k: fnum(item[1].get(k)) for k in ("pnl", "roi", "vlm")}
        out.append({"a": a, "av": fnum(r.get("accountValue")), "name": r.get("displayName"), "p": perf})
    return out


def do_select(out):
    os.makedirs(out, exist_ok=True)
    date_str = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    lb = http_json(LEADERBOARD_URL, timeout=180)
    rows = parse_lb(lb)
    if len(rows) < 1000:
        raise SystemExit(f"リーダーボードの行が少なすぎる: {len(rows)}")

    def g(r, w, k):
        return r["p"].get(w, {}).get(k, 0.0)

    groups = {}
    groups["top_all"] = [r["a"] for r in sorted(rows, key=lambda r: -g(r, "allTime", "pnl"))[:100]]
    groups["top_month"] = [r["a"] for r in sorted(rows, key=lambda r: -g(r, "month", "pnl"))[:100]]
    groups["top_week"] = [r["a"] for r in sorted(rows, key=lambda r: -g(r, "week", "pnl"))[:60]]
    roi_pool = [r for r in rows if r["av"] >= 10_000 and g(r, "month", "vlm") >= r["av"]]
    groups["top_roi"] = [r["a"] for r in sorted(roi_pool, key=lambda r: -g(r, "month", "roi"))[:100]]
    pool = sorted([r for r in rows if r["av"] >= 1_000 and g(r, "month", "vlm") > 0], key=lambda r: r["a"])
    rng = random.Random(int(date_str))
    groups["rand"] = [r["a"] for r in rng.sample(pool, min(300, len(pool)))]
    groups["bottom_month"] = [r["a"] for r in sorted(rows, key=lambda r: g(r, "month", "pnl"))[:100]]
    coh = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "hl_positions", "cohorts",
                       "cohort_20261226.json")
    if os.path.exists(coh):
        groups["cohort1226"] = [x["address"] for x in json.load(open(coh))["skilled"]]

    addrs = []
    seen = set()
    for k in ("top_all", "top_month", "top_week", "top_roi", "bottom_month", "cohort1226", "rand"):
        for a in groups.get(k, []):
            if a not in seen:
                seen.add(a)
                addrs.append(a)
    by = {r["a"]: r for r in rows}
    sample = {
        "selected_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date": date_str,
        "rules": SAMPLE_RULES,
        "pool_sizes": {"leaderboard_rows": len(rows), "rand_pool": len(pool), "roi_pool": len(roi_pool)},
        "groups": groups,
        "addresses": addrs,
        "lb": {a: by[a] for a in addrs if a in by},
    }
    with open(os.path.join(out, "sample.json"), "w") as f:
        json.dump(sample, f)
    keep = [{"a": r["a"], "av": round(r["av"], 2), "p": r["p"]} for r in rows if r["av"] >= 1_000 or
            abs(g(r, "allTime", "pnl")) >= 100_000]
    with gzip.open(os.path.join(out, f"leaderboard_{date_str}.json.gz"), "wt") as f:
        json.dump({"fetched_at": sample["selected_at"], "rows": keep}, f)
    print(f"selected {len(addrs)} addresses; groups:", {k: len(v) for k, v in groups.items()})


# ---------------- collect ----------------

DIR_CODE = {"Open Long": 1, "Close Long": 2, "Open Short": 3, "Close Short": 4, "Buy": 5, "Sell": 6,
            "Long > Short": 7, "Short > Long": 8, "Spot Dust Conversion": 9}


def fetch_fills(a):
    start = now_ms() - FILL_DAYS * 86400_000
    out, seen, pages = [], set(), 0
    while pages < 7:
        res = info({"type": "userFillsByTime", "user": a, "startTime": start, "endTime": now_ms(),
                    "aggregateByTime": False}, per_item=20)
        pages += 1
        if not isinstance(res, list) or not res:
            break
        new = 0
        for f in res:
            key = (f.get("tid"), f.get("oid"), f.get("time"))
            if key in seen:
                continue
            seen.add(key)
            new += 1
            out.append([
                int(f.get("time", 0)), f.get("coin"), fnum(f.get("px")), fnum(f.get("sz")),
                1 if f.get("side") == "B" else -1, fnum(f.get("startPosition")), fnum(f.get("closedPnl")),
                fnum(f.get("fee")), 1 if f.get("crossed") else 0, DIR_CODE.get(f.get("dir"), 0),
                1 if f.get("liquidation") else 0, f.get("oid"), fnum(f.get("builderFee")),
                1 if f.get("twapId") is not None else 0,
            ])
        last_t = max(int(f.get("time", 0)) for f in res)
        if len(res) < 2000 or new == 0:
            break
        start = last_t
    out.sort(key=lambda x: x[0])
    return out, pages


def fetch_paged(payload_base, days, tkey="time", max_pages=30, per_item=None):
    start = now_ms() - days * 86400_000
    out, seen = [], set()
    for _ in range(max_pages):
        p = dict(payload_base)
        p["startTime"] = start
        p["endTime"] = now_ms()
        res = info(p, per_item=per_item)
        if not isinstance(res, list) or not res:
            break
        new = 0
        for x in res:
            key = json.dumps(x, sort_keys=True)[:400]
            if key in seen:
                continue
            seen.add(key)
            new += 1
            out.append(x)
        last_t = max(int(x.get(tkey, 0)) for x in res)
        if new == 0 or last_t <= start:
            break
        start = last_t
        if len(res) < 100:
            break
    return out


def collect_one(a):
    rec = {"a": a, "t": now_ms(), "err": {}}

    def safe(name, fn):
        try:
            return fn()
        except Exception as e:  # noqa
            rec["err"][name] = repr(e)[:200]
            return None

    rec["role"] = safe("role", lambda: info({"type": "userRole", "user": a}))
    rec["ch"] = safe("ch", lambda: info({"type": "clearinghouseState", "user": a}))
    rec["spot"] = safe("spot", lambda: info({"type": "spotClearinghouseState", "user": a}))
    rec["fees"] = safe("fees", lambda: info({"type": "userFees", "user": a}))
    rec["portfolio"] = safe("portfolio", lambda: info({"type": "portfolio", "user": a}))
    rec["vaults"] = safe("vaults", lambda: info({"type": "userVaultEquities", "user": a}))
    rec["deleg"] = safe("deleg", lambda: info({"type": "delegatorSummary", "user": a}))
    fills = safe("fills", lambda: fetch_fills(a))
    if fills:
        rec["fills"], rec["fill_pages"] = fills
    # 資金調達: 行が多いので 銘柄×日 に足し上げて残す
    fund = safe("funding", lambda: fetch_paged({"type": "userFunding", "user": a}, FUNDING_DAYS, max_pages=40))
    if fund is not None:
        agg = {}
        for x in fund:
            d = x.get("delta", {})
            coin = d.get("coin")
            day = int(x.get("time", 0)) // 86400_000
            k = f"{coin}|{day}"
            e = agg.setdefault(k, [0.0, 0, 0.0])
            e[0] += fnum(d.get("usdc"))
            e[1] += 1
            e[2] += abs(fnum(d.get("szi")))
        rec["funding"] = agg
        rec["funding_rows"] = len(fund)
    led = safe("ledger", lambda: fetch_paged({"type": "userNonFundingLedgerUpdates", "user": a}, LEDGER_DAYS,
                                             max_pages=10))
    if led is not None:
        rec["ledger"] = [{"t": x.get("time"), "d": x.get("delta")} for x in led][-3000:]
    return rec


def do_collect(sample_path, shard, nshards, out, budget_min):
    os.makedirs(out, exist_ok=True)
    sample = json.load(open(sample_path))
    addrs = [a for i, a in enumerate(sample["addresses"]) if i % nshards == shard]
    t0 = time.time()
    done = 0
    for a in addrs:
        path = os.path.join(out, f"{a}.json.gz")
        if os.path.exists(path):
            continue
        if (time.time() - t0) / 60 > budget_min:
            print(f"時間切れ: {done}/{len(addrs)}")
            break
        rec = collect_one(a)
        with gzip.open(path, "wt") as f:
            json.dump(rec, f, separators=(",", ":"))
        done += 1
        nf = len(rec.get("fills") or [])
        print(f"[{shard}] {done}/{len(addrs)} {a} fills={nf} err={list(rec['err'])} {time.time()-t0:.0f}s", flush=True)


# ---------------- market data ----------------

def do_market(sample_path, shards_dir, out):
    os.makedirs(out, exist_ok=True)
    vol = {}
    for p in glob.glob(os.path.join(shards_dir, "**", "0x*.json.gz"), recursive=True):
        try:
            rec = json.load(gzip.open(p))
        except Exception:
            continue
        for f in rec.get("fills") or []:
            coin = f[1]
            if coin and not coin.startswith("@") and "/" not in coin:
                vol[coin] = vol.get(coin, 0.0) + f[2] * f[3]
    coins = [c for c, _ in sorted(vol.items(), key=lambda kv: -kv[1])][:60]
    for c in ("BTC", "ETH", "SOL", "HYPE"):
        if c not in coins:
            coins.append(c)
    meta = info({"type": "metaAndAssetCtxs"})
    with open(os.path.join(out, "meta.json"), "w") as f:
        json.dump(meta, f)
    end = now_ms()
    candles, funding = {}, {}
    for c in coins:
        try:
            res = info({"type": "candleSnapshot", "req": {"coin": c, "interval": "15m",
                                                          "startTime": end - 52 * 86400_000, "endTime": end}},
                       per_item=60)
            candles[c] = [[int(x["t"]), fnum(x["o"]), fnum(x["h"]), fnum(x["l"]), fnum(x["c"]), fnum(x["v"])]
                          for x in res]
        except Exception as e:  # noqa
            print("candle fail", c, e)
        try:
            fh = fetch_paged({"type": "fundingHistory", "coin": c}, 180, max_pages=12)
            funding[c] = [[int(x["time"]), fnum(x["fundingRate"]), fnum(x.get("premium"))] for x in fh]
        except Exception as e:  # noqa
            print("funding fail", c, e)
        print("market", c, len(candles.get(c, [])), len(funding.get(c, [])), flush=True)
    with gzip.open(os.path.join(out, "candles_15m.json.gz"), "wt") as f:
        json.dump(candles, f)
    with gzip.open(os.path.join(out, "funding_hist.json.gz"), "wt") as f:
        json.dump(funding, f)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--out", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--sample", required=True)
    c.add_argument("--shard", type=int, required=True)
    c.add_argument("--nshards", type=int, required=True)
    c.add_argument("--out", required=True)
    c.add_argument("--budget-min", type=float, default=150)
    m = sub.add_parser("market")
    m.add_argument("--sample", required=True)
    m.add_argument("--shards", required=True)
    m.add_argument("--out", required=True)
    a = ap.parse_args()
    if a.cmd == "select":
        do_select(a.out)
    elif a.cmd == "collect":
        do_collect(a.sample, a.shard, a.nshards, a.out, a.budget_min)
    else:
        do_market(a.sample, a.shards, a.out)


if __name__ == "__main__":
    main()
