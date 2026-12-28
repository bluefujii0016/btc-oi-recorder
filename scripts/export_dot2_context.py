"""data/dot2_context.jsonl（2点目の通知ごとの記録）を、表計算で開けるCSVにする。
  python scripts/export_dot2_context.py > dot2_context.csv
1行が1回の通知。予定は「種類:分」を | でつなぎ、Polymarketは「問い=確率%（24h変化）」を | でつなぐ。"""
import csv
import json
import sys
from datetime import datetime, timezone, timedelta

JST = timezone(timedelta(hours=9))
HL = ["hl_t", "hl_s_long", "hl_s_short", "hl_s_usd_net", "hl_s_exp_mean", "hl_c_long", "hl_c_short", "hl_c_usd_net", "hl_c_exp_mean"] + [f"hl_{g}_{k}" for g in ("s", "c") for k in ("xh_n_long", "xh_n_short", "xh_usd_net", "xh_exp_mean", "xh_n_hedge", "xh_hedge_short_usd", "xh_hedge_spot_usd", "short_usd", "n_spot", "spot_usd", "n_hedge", "hedge_short_usd", "hedge_spot_usd", "usd_net_incl_spot")]
cols = ["flip_jst", "side", "close", "rp24", "rp7d", "pat15", "pat1h", "shp", "events", "pm"] + HL
w = csv.writer(sys.stdout)
w.writerow(cols)
for line in open("data/dot2_context.jsonl", encoding="utf-8"):
    if not line.strip():
        continue
    r = json.loads(line)
    ev = "|".join(f"{e.get('title')}:{e.get('min')}分" for e in r.get("events") or [])
    pm = "|".join(f"{m.get('q')}={m.get('p')}%({m.get('d1')})" for m in r.get("pm") or [])
    w.writerow([datetime.fromtimestamp(r["flip_t"] + 900, JST).strftime("%Y-%m-%d %H:%M"), r.get("side"), r.get("close"),
                r.get("rp24") if r.get("rp24") is not None else (round((r["close"] - r["lo"]) / (r["hi"] - r["lo"]) * 100, 1) if r.get("hi") and r.get("lo") and r["hi"] > r["lo"] else None), r.get("rp"),
                r.get("pat15"), r.get("pat1h"), r.get("shp"), ev, pm] + [r.get(k) for k in HL])
