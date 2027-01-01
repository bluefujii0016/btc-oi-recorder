"""各アドレスの特徴量と型の判定（hl-study-data の runs/<date>/ を読む）。
python3 -I features.py RUN_DIR OUT_CSV
"""
import bisect
import csv
import gzip
import json
import math
import os
import statistics as st
import sys
from collections import defaultdict

RUN = sys.argv[1]
OUT = sys.argv[2]
sample = json.load(open(os.path.join(RUN, "sample.json")))
meta = json.load(open(os.path.join(RUN, "market", "meta.json")))
mark = {}
for u, c in zip(meta[0]["universe"], meta[1]):
    mark[u["name"]] = float(c.get("markPx") or 0)
SPOT_ALIAS = {"UBTC": "BTC", "UETH": "ETH", "USOL": "SOL", "HYPE": "HYPE", "UFART": "FARTCOIN", "UPUMP": "PUMP"}
STABLE = {"USDC", "USDT0", "USDH", "USDE", "USDT", "FEUSD", "USOL0"}
MAJORS = {"BTC", "ETH"}

groups_of = defaultdict(list)
for g, lst in sample["groups"].items():
    for a in lst:
        groups_of[a].append(g)


def f(x, d=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return d


def portfolio_windows(p):
    out = {}
    if not isinstance(p, list):
        return out
    for item in p:
        if isinstance(item, list) and len(item) == 2:
            w, d = item
            out[w] = d
    return out


def last_minus_first(hist):
    if not hist:
        return 0.0
    return f(hist[-1][1]) - f(hist[0][1])


def episodes(fills):
    """銘柄ごとの建玉の出来事（0から建てて0に戻る/ドテンまで）。fills: 時刻順。
    戻り値: list of dict(coin, t0, t1, side, max_ntl, pnl, fee, maker_vol, vol, open_at_start, closed)"""
    eps = []
    cur = {}
    for x in fills:
        t, coin, px, sz, side, start, cpnl, fee, crossed, dcode, liq = x[:11]
        if coin is None or coin.startswith("@") or "/" in coin or dcode in (5, 6, 9):
            continue  # 現物は除く
        pos_after = start + side * sz
        e = cur.get(coin)
        if e is None:
            e = {"coin": coin, "t0": t, "side": 1 if pos_after > 0 else -1, "max_ntl": 0.0, "pnl": 0.0, "fee": 0.0,
                 "maker_vol": 0.0, "vol": 0.0, "open_at_start": abs(start) > 1e-12, "liq": 0}
            cur[coin] = e
        ntl = px * sz
        e["pnl"] += cpnl
        e["fee"] += fee
        e["vol"] += ntl
        e["liq"] |= liq
        if not crossed:
            e["maker_vol"] += ntl
        e["max_ntl"] = max(e["max_ntl"], abs(pos_after) * px)
        flipped = (start > 0 and pos_after < 0) or (start < 0 and pos_after > 0)
        if abs(pos_after) < 1e-12 or flipped:
            e["t1"] = t
            e["closed"] = True
            eps.append(e)
            del cur[coin]
            if flipped:
                cur[coin] = {"coin": coin, "t0": t, "side": 1 if pos_after > 0 else -1, "max_ntl": abs(pos_after) * px,
                             "pnl": 0.0, "fee": 0.0, "maker_vol": 0.0, "vol": 0.0, "open_at_start": False, "liq": 0}
    for coin, e in cur.items():
        e["t1"] = None
        e["closed"] = False
        eps.append(e)
    return eps


def wmedian(vals, weights):
    if not vals:
        return None
    z = sorted(zip(vals, weights))
    tot = sum(w for _, w in z)
    acc = 0
    for v, w in z:
        acc += w
        if acc >= tot / 2:
            return v
    return z[-1][0]


rows = []
acc_dir = os.path.join(RUN, "accounts")
for fn in sorted(os.listdir(acc_dir)):
    rec = json.load(gzip.open(os.path.join(acc_dir, fn)))
    a = rec["a"]
    lb = sample["lb"].get(a, {})
    p = lb.get("p", {})
    r = {"a": a, "groups": "|".join(groups_of[a]), "av_lb": lb.get("av", 0)}
    for w in ("week", "month", "allTime"):
        for k in ("pnl", "roi", "vlm"):
            r[f"{w}_{k}"] = p.get(w, {}).get(k, 0.0)
    role = rec.get("role") or {}
    r["role"] = role.get("role") if isinstance(role, dict) else None
    ch = rec.get("ch") or {}
    ms = ch.get("marginSummary", {}) if isinstance(ch, dict) else {}
    perp_av = f(ms.get("accountValue"))
    r["perp_av"] = perp_av
    r["perp_ntl"] = f(ms.get("totalNtlPos"))
    pos = ch.get("assetPositions", []) if isinstance(ch, dict) else []
    cumf = 0.0
    npos = 0
    for ap in pos:
        ps = ap.get("position", {})
        cumf += f((ps.get("cumFunding") or {}).get("sinceOpen"))
        npos += 1
    r["n_open_pos"] = npos
    r["open_pos_funding_sinceopen"] = -cumf  # cumFunding は払った額が正
    # 現物
    spot_val = 0.0
    hype_val = 0.0
    stable_val = 0.0
    sp = rec.get("spot") or {}
    for b in (sp.get("balances", []) if isinstance(sp, dict) else []):
        c = b.get("coin")
        tot = f(b.get("total"))
        if c in STABLE:
            stable_val += tot
            continue
        px = mark.get(SPOT_ALIAS.get(c, c), 0)
        v = tot * px
        spot_val += v
        if c == "HYPE":
            hype_val += v
    r["spot_val"] = spot_val
    r["spot_stable"] = stable_val
    r["spot_hype_val"] = hype_val
    vq = rec.get("vaults") or []
    r["vault_eq"] = sum(f(v.get("equity")) for v in vq) if isinstance(vq, list) else 0.0
    dl = rec.get("deleg") or {}
    staked = f(dl.get("delegated")) + f(dl.get("undelegated")) + f(dl.get("totalPendingWithdrawal"))
    r["staked_hype_val"] = staked * mark.get("HYPE", 0)
    total = perp_av + spot_val + stable_val + r["vault_eq"] + r["staked_hype_val"]
    r["total_val"] = total
    fe = rec.get("fees") or {}
    r["taker_rate"] = f(fe.get("userCrossRate"), None) if isinstance(fe, dict) else None
    r["maker_rate"] = f(fe.get("userAddRate"), None) if isinstance(fe, dict) else None
    dv = fe.get("dailyUserVlm", []) if isinstance(fe, dict) else []
    r["vlm14_cross"] = sum(f(x.get("userCross")) for x in dv)
    r["vlm14_add"] = sum(f(x.get("userAdd")) for x in dv)
    pw = portfolio_windows(rec.get("portfolio"))
    for w in ("month", "perpMonth", "allTime", "perpAllTime", "week", "perpWeek"):
        d = pw.get(w, {})
        r[f"pf_{w}_pnl"] = last_minus_first(d.get("pnlHistory", []))
        r[f"pf_{w}_vlm"] = f(d.get("vlm"))
    # 約定
    fills = rec.get("fills") or []
    r["n_fills"] = len(fills)
    r["fill_pages"] = rec.get("fill_pages")
    if fills:
        t0, t1 = fills[0][0], fills[-1][0]
        days = max((t1 - t0) / 86400_000, 1 / 24)
        r["fill_span_days"] = (t1 - t0) / 86400_000
        r["fills_per_day"] = len(fills) / days
        perp = [x for x in fills if x[1] and not x[1].startswith("@") and "/" not in x[1] and x[9] not in (5, 6, 9)]
        vol = sum(x[2] * x[3] for x in perp)
        mvol = sum(x[2] * x[3] for x in perp if not x[8])
        r["perp_vol"] = vol
        r["spot_fill_vol"] = sum(x[2] * x[3] for x in fills if (not x[1]) or x[1].startswith("@") or "/" in x[1] or x[9] in (5, 6, 9))
        r["maker_share"] = mvol / vol if vol > 0 else None
        r["closed_pnl"] = sum(x[6] for x in perp)
        r["fees_paid"] = sum(x[7] for x in perp)
        r["liq_fills"] = sum(x[10] for x in perp)
        r["twap_share"] = (sum(x[2] * x[3] for x in perp if len(x) > 13 and x[13]) / vol) if vol > 0 else 0
        bycoin = defaultdict(float)
        pnlcoin = defaultdict(float)
        for x in perp:
            bycoin[x[1]] += x[2] * x[3]
            pnlcoin[x[1]] += x[6]
        if vol > 0:
            top = sorted(bycoin.items(), key=lambda kv: -kv[1])
            r["top_coin"] = top[0][0]
            r["top_coin_share"] = top[0][1] / vol
            r["n_coins"] = len(bycoin)
            r["major_share"] = sum(v for c, v in bycoin.items() if c in MAJORS) / vol
            r["hype_share"] = bycoin.get("HYPE", 0) / vol
            r["xyz_share"] = sum(v for c, v in bycoin.items() if ":" in c) / vol  # 株・商品などのHIP-3
        eps = episodes(fills)
        closed = [e for e in eps if e["closed"] and not e["open_at_start"]]
        r["n_episodes"] = len(eps)
        if closed:
            durs = [(e["t1"] - e["t0"]) / 3600_000 for e in closed]
            wts = [max(e["max_ntl"], 1e-9) for e in closed]
            r["hold_h_median"] = st.median(durs)
            r["hold_h_wmedian"] = wmedian(durs, wts)
            pn = [e["pnl"] - e["fee"] for e in closed]
            wins = [x for x in pn if x > 0]
            losses = [x for x in pn if x < 0]
            r["win_rate"] = len(wins) / len(pn)
            r["profit_factor"] = (sum(wins) / -sum(losses)) if losses else None
            totpos = sum(wins)
            r["top3_win_share"] = (sum(sorted(wins)[-3:]) / totpos) if totpos > 0 else None
            r["long_share_eps"] = sum(w for e, w in zip(closed, wts) if e["side"] > 0) / sum(wts)
            r["liq_episodes"] = sum(e["liq"] for e in closed)
            r["avg_ep_ntl_to_av"] = (st.median(wts) / max(perp_av, 1)) if perp_av > 0 else None
    # 資金調達
    fund = rec.get("funding") or {}
    r["funding_30d"] = sum(v[0] for v in fund.values())
    fcoin = defaultdict(float)
    for k, v in fund.items():
        fcoin[k.split("|")[0]] += v[0]
    r["funding_top_coin"] = max(fcoin.items(), key=lambda kv: abs(kv[1]))[0] if fcoin else None
    # 入出金
    dep = wd = vdep = vwd = 0.0
    for e in rec.get("ledger") or []:
        d = e.get("d") or {}
        ty = d.get("type")
        if ty == "deposit":
            dep += f(d.get("usdc"))
        elif ty == "withdraw":
            wd += f(d.get("usdc"))
        elif ty == "vaultDeposit":
            vdep += f(d.get("usdc"))
        elif ty in ("vaultWithdraw", "vaultDistribution"):
            vwd += f(d.get("usdc") or d.get("netWithdrawnUsd") or d.get("requestedUsd"))
    r["dep_1y"] = dep
    r["wd_1y"] = wd
    r["vault_dep_1y"] = vdep
    r["err"] = "|".join(rec.get("err", {}).keys())
    rows.append(r)


def classify(r):
    tot = max(r.get("total_val") or 0, f(r.get("av_lb")), 1)
    mpnl = r.get("pf_month_pnl") or r.get("month_pnl") or 0
    ppnl = r.get("pf_perpMonth_pnl") or 0
    vol_m = r.get("pf_perpMonth_vlm") or r.get("month_vlm") or 0
    if r.get("role") == "vault":
        return "vault"
    nonperp = (r.get("spot_val") or 0) + (r.get("vault_eq") or 0) + (r.get("staked_hype_val") or 0)
    if vol_m < 0.5 * tot and (abs(ppnl) < 0.3 * abs(mpnl) or (nonperp > 0.5 * tot and abs(ppnl) < 0.5 * abs(mpnl))):
        if (r.get("vault_eq") or 0) > 0.5 * tot:
            return "passive_vault"
        if (r.get("spot_hype_val") or 0) + (r.get("staked_hype_val") or 0) > 0.5 * tot:
            return "passive_hype"
        if (r.get("spot_val") or 0) > 0.5 * tot:
            return "passive_spot"
        if (r.get("n_open_pos") or 0) > 0:
            return "position_hold"
        return "passive_other"
    fpd = r.get("fills_per_day") or 0
    ms = r.get("maker_share")
    hold = r.get("hold_h_wmedian")
    if ms is not None and ms >= 0.7 and fpd >= 200 and (hold is None or hold < 2):
        return "market_maker"
    if (r.get("maker_rate") is not None and r["maker_rate"] < 0) and ms is not None and ms >= 0.6:
        return "market_maker"
    fund = r.get("funding_30d") or 0
    if fund > 0 and ppnl > 0 and fund >= 0.3 * ppnl:
        return "funding_carry"
    if (r.get("n_fills") or 0) == 0:
        return "position_hold" if (r.get("n_open_pos") or 0) > 0 else "inactive"
    if fpd >= 200 and (ms is None or ms < 0.7):
        return "hf_taker"
    if hold is None:
        return "dir_unknown_hold"
    if hold < 4:
        base = "dir_intraday"
    elif hold < 72:
        base = "dir_swing"
    else:
        base = "dir_position"
    return base


for r in rows:
    r["type"] = classify(r)
    if r["type"].startswith("dir_"):
        r["focus"] = ("majors" if (r.get("major_share") or 0) >= 0.6 else
                      "hype" if (r.get("hype_share") or 0) >= 0.5 else
                      "tradfi" if (r.get("xyz_share") or 0) >= 0.5 else "alts")
        r["oneshot"] = 1 if (r.get("top3_win_share") or 0) >= 0.7 else 0

keys = []
for r in rows:
    for k in r:
        if k not in keys:
            keys.append(k)
with open(OUT, "w", newline="") as fo:
    w = csv.DictWriter(fo, fieldnames=keys)
    w.writeheader()
    w.writerows(rows)
print("rows", len(rows))
