"""資金調達の受け取り（現物ロング＋無期限ショート、同じ名目額）を紙で前向きに記録する。お金は動かさない。

事前登録: /channel_private/research/hl_top_traders/prereg_20270102_carry_paper.md（Claudeのメモ）と
data/hl_carry_paper/README.md に同じ条件を書いた。条件は変えない。

- 開始 2027-01-02 00:00 UTC、測定 2027-02-01 00:00 UTC（720時間）に1回だけ。
- 銘柄 BTC（現物 UBTC/USDC）と HYPE（現物 HYPE/USDC）。各 $1,000 の名目額で、開始時に建てて測定時に閉じる想定。途中で調整しない。
- 費用: 建てる時と閉じる時に perp テイカー 0.045%、現物テイカー 0.07%（往復で名目額の0.23%）。
- 1時間ごとの損益 = 資金調達の受け取り（ショート側、その時点のperp名目額×率）＋ 現物の値動き − perpの値動き（ベーシスの変化）。

公開データ（https://api.hyperliquid.xyz/info の fundingHistory・candleSnapshot・spotMeta）から
開始時刻以降を毎回作り直すので、実行が飛んでも記録は欠けない。読むだけで、認証・発注はしない。

使い方: python scripts/hl_carry_paper.py build
"""
import csv
import datetime as dt
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request

INFO_URL = "https://api.hyperliquid.xyz/info"
UA = "btc-oi-recorder (public data reader)"
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "hl_carry_paper")

START_MS = int(dt.datetime(2027, 1, 2, tzinfo=dt.timezone.utc).timestamp() * 1000)
if os.environ.get("CARRY_TEST_START_MS"):  # 動作確認用（記録には使わない）
    START_MS = int(os.environ["CARRY_TEST_START_MS"])
    ROOT = os.environ.get("CARRY_TEST_OUT", "/tmp/carry_test")
MEASURE_MS = int(dt.datetime(2027, 2, 1, tzinfo=dt.timezone.utc).timestamp() * 1000)
NOTIONAL = 1000.0
PERP_TAKER = 0.00045
SPOT_TAKER = 0.0007
LEGS = {"BTC": "UBTC", "HYPE": "HYPE"}  # perp名 -> 現物トークン名（USDC建て）
H = 3600_000


def http_json(payload, tries=6):
    data = json.dumps(payload).encode()
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(INFO_URL, data=data, method="POST",
                                         headers={"User-Agent": UA, "Content-Type": "application/json",
                                                  "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(5 * (i + 1))
    raise last


def spot_pair_name(token):
    meta = http_json({"type": "spotMeta"})
    idx = {t["index"]: t["name"] for t in meta["tokens"]}
    for u in meta["universe"]:
        b, q = u["tokens"]
        if idx.get(b) == token and idx.get(q) == "USDC":
            return u["name"]  # 例 "@142"、HYPE/USDC は "@107"
    raise SystemExit(f"現物 {token}/USDC が見つからない")


def candles_1h(coin, start, end):
    out = {}
    s = start
    while s < end:
        res = http_json({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": s,
                                                           "endTime": end}})
        if not res:
            break
        for x in res:
            out[int(x["t"])] = float(x["c"])
        last = max(int(x["t"]) for x in res)
        if last + H <= s:
            break
        s = last + H
        if len(res) < 500:
            break
    return out


def funding(coin, start, end):
    out = {}
    s = start
    for _ in range(20):
        res = http_json({"type": "fundingHistory", "coin": coin, "startTime": s, "endTime": end})
        if not res:
            break
        for x in res:
            out[(int(x["time"]) // H) * H] = float(x["fundingRate"])
        last = max(int(x["time"]) for x in res)
        if last <= s or len(res) < 500:
            break
        s = last + 1
    return out


def build():
    os.makedirs(ROOT, exist_ok=True)
    now = int(time.time() * 1000)
    end = min(now, MEASURE_MS)
    if end <= START_MS:
        print("まだ開始前")
        return
    rows = []
    summary = {"start": "2027-01-02T00:00:00Z", "measure": "2027-02-01T00:00:00Z", "notional_usd": NOTIONAL,
               "built_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "coins": {}}
    for perp, tok in LEGS.items():
        spot = spot_pair_name(tok)
        pc = candles_1h(perp, START_MS - H, end)
        sc = candles_1h(spot, START_MS - H, end)
        fr = funding(perp, START_MS, end + H)
        # 足の始まり時刻 t の終値 = t+1h 時点の価格。基準は開始直前の足（START-1h）の終値
        p0 = pc.get(START_MS - H)
        s0 = sc.get(START_MS - H)
        if not p0 or not s0:
            print(perp, "開始時の価格が取れない")
            continue
        open_cost = NOTIONAL * (PERP_TAKER + SPOT_TAKER)
        cum_f = 0.0
        hours = 0
        worst_basis = 0.0
        t = START_MS
        last_p, last_s = p0, s0
        while t + H <= end:
            pe = pc.get(t)  # t〜t+1h の足の終値
            se = sc.get(t)
            if pe is None or se is None:
                t += H
                continue
            rate = fr.get(t + H, fr.get(t))  # t+1h に払われる分
            perp_ntl = NOTIONAL * pe / p0  # ショートの名目額（数量は固定）
            f_usd = (rate or 0.0) * perp_ntl
            cum_f += f_usd
            basis_pnl = NOTIONAL * (se / s0 - 1) - NOTIONAL * (pe / p0 - 1)
            worst_basis = min(worst_basis, basis_pnl)
            close_cost = NOTIONAL * SPOT_TAKER * se / s0 + perp_ntl * PERP_TAKER
            net = cum_f + basis_pnl - open_cost - close_cost
            hours += 1
            rows.append({"t": (t + H) // 1000, "t_iso": dt.datetime.fromtimestamp((t + H) / 1000, dt.timezone.utc)
                         .strftime("%Y-%m-%dT%H:%M:%SZ"), "coin": perp, "spot_pair": spot, "perp_px": pe,
                         "spot_px": se, "funding_rate": rate if rate is not None else "", "funding_usd": round(f_usd, 6),
                         "cum_funding_usd": round(cum_f, 4), "basis_pnl_usd": round(basis_pnl, 4),
                         "costs_usd": round(open_cost + close_cost, 4), "net_usd": round(net, 4)})
            last_p, last_s = pe, se
            t += H
        if hours:
            yrs = hours / (24 * 365)
            last = rows[-1]
            summary["coins"][perp] = {"spot_pair": spot, "hours": hours, "cum_funding_usd": last["cum_funding_usd"],
                                      "basis_pnl_usd": last["basis_pnl_usd"], "costs_usd": last["costs_usd"],
                                      "net_usd": last["net_usd"],
                                      "funding_apr": round(last["cum_funding_usd"] / NOTIONAL / yrs, 4),
                                      "worst_basis_usd": round(worst_basis, 4),
                                      "missing_rate_hours": sum(1 for r in rows if r["coin"] == perp and r["funding_rate"] == "")}
    rows.sort(key=lambda r: (r["t"], r["coin"]))
    with open(os.path.join(ROOT, "ledger.csv"), "w", newline="") as f:
        if rows:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    with open(os.path.join(ROOT, "summary.json"), "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=1)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "build":
        build()
    else:
        print(__doc__)
