"""Build decision packets for pending SAR-flip candidates (paper bot, no orders).

Usage: python3 -I scripts/bot/packet.py --repo . --after FLIP_T [--max-dots 6]
Prints JSON: {"as_of": t, "pending": [...packets], "missed": [flip_t,...]}
Only data at or before the latest confirmed bar is used.
"""
import argparse, json, os, sys, csv
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import load_bars, load_dot2, trend_and_distortion, BAR

def agg(bars_list, n):
    out = []
    for i in range(0, len(bars_list) - len(bars_list) % n, n):
        ch = bars_list[i:i + n]
        out.append([ch[0]["t"], ch[0]["open"], max(b["high"] for b in ch),
                    min(b["low"] for b in ch), ch[-1]["close"]])
    return out

def hl_rows(repo):
    p = os.path.join(repo, "data/hl_positions/summary.csv")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return list(csv.DictReader(f))

def oi_rows(repo):
    p = os.path.join(repo, "data/oi_history.json")
    try:
        d = json.load(open(p))
    except Exception:
        return []
    return sorted(d, key=lambda r: r["ts"])

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=".")
    ap.add_argument("--after", type=int, default=0, help="only flips with flip_t > after")
    ap.add_argument("--max-dots", type=int, default=6)
    a = ap.parse_args()
    bars = load_bars(a.repo)
    ts = sorted(bars)
    as_of = ts[-1]
    dot2 = load_dot2(a.repo)
    hl = hl_rows(a.repo)
    oi = oi_rows(a.repo)
    pending, missed = [], []
    for r in dot2:
        ft = int(r["flip_t"])
        if ft <= a.after:
            continue
        dots_now = (as_of - ft) // BAR + 1
        if dots_now > a.max_dots:
            missed.append(ft)
            continue
        seq = [bars[t] for t in ts if t <= as_of][-96 * 4:]
        last96 = seq[-96:]
        tr, ds = trend_and_distortion(r)
        side = r.get("side")
        rel = lambda d: None if d is None else ("same" if (d == "up") == (side == "L") else "opposite")
        ctx = {k: r.get(k) for k in ("close", "tq", "td", "vw", "vr", "vx", "rp", "rp24", "mh", "ri", "oq",
                                     "fr", "ls", "r_tq", "r_td", "r_vr", "r_vx", "r_oq", "r_fr", "r_ls",
                                     "ru", "rd", "hi", "lo", "wh", "wl", "bu", "bm", "bl", "ma15", "ma1h",
                                     "pat15", "pat1h", "shp", "events")}
        ctx["pm"] = (r.get("pm") or [])[:5]
        hl_now = [h for h in hl if int(h["t"]) <= as_of + BAR]
        hl_pick = []
        if hl_now:
            last = hl_now[-1]
            ago = [h for h in hl_now if int(h["t"]) <= int(last["t"]) - 4 * 3600]
            keys = ["t_iso", "s_n_long", "s_n_short", "s_usd_net", "s_xh_usd_net",
                    "c_n_long", "c_n_short", "c_usd_net", "c_xh_usd_net"]
            hl_pick = [{k: last.get(k) for k in keys}] + ([{k: ago[-1].get(k) for k in keys}] if ago else [])
        last_bar = bars[as_of]
        pkt = {
            "flip_t": ft, "side": side, "dots_now": dots_now, "as_of": as_of,
            "fill_bar_t": as_of + BAR,
            "last_close": last_bar["close"], "sar": round(last_bar["sar"], 1),
            "sar_trend_now": last_bar.get("trend"), "sar1h_trend": last_bar.get("sar1h_trend"),
            "ls_dev_log": last_bar.get("ls_dev_log"),
            "move_since_dot2_pct": round((last_bar["close"] / r["close"] - 1) * 100, 3) if r.get("close") else None,
            "trend": tr, "trend_vs_flip": rel(tr.get("dir")),
            "distortion": ds, "distortion_vs_flip": rel(ds.get("dir")),
            "context_at_dot2": ctx,
            "bars15_last96_tohlc": [[b["t"], b["open"], b["high"], b["low"], b["close"]] for b in last96],
            "bars1h_last48": agg(seq[-(len(seq) // 4) * 4:], 4)[-48:],
            "bars4h_last24": agg(seq[-(len(seq) // 16) * 16:], 16)[-24:],
            "oi_fr_hourly_last24": [{"ts": o["ts"], "oi": o.get("oi"), "fr": o.get("funding"), "p": o.get("price")}
                                    for o in oi if o["ts"] <= _iso(as_of + BAR)][-24:],
            "hyperliquid_now_and_4h_ago": hl_pick,
        }
        pending.append(pkt)
    print(json.dumps({"as_of": as_of, "pending": pending, "missed": missed}, ensure_ascii=False))

def _iso(t):
    import datetime
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")

if __name__ == "__main__":
    main()
