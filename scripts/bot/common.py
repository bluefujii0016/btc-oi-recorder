"""Shared helpers for the LLM paper-trading bot (paper only: no orders anywhere)."""
import gzip, json, csv, os

BAR = 900

def load_bars(repo):
    """Confirmed 15m bars from data/sar_log.jsonl, keyed by bar start t (UTC sec)."""
    bars = {}
    with open(os.path.join(repo, "data/sar_log.jsonl")) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not r.get("bar_confirmed") or r.get("interval", "15min") != "15min":
                continue
            bars[int(r["t"])] = r
    return bars

def load_history_closes(repo):
    """Daily-usable 15m closes before sar_log starts (static history file)."""
    out = {}
    p = os.path.join(repo, "data/history/sar_history_BTCUSDT_15m.csv.gz")
    if not os.path.exists(p):
        return out
    with gzip.open(p, "rt") as f:
        for row in csv.DictReader(f):
            out[int(row["t"])] = float(row["close"])
    return out

def load_dot2(repo):
    rows = []
    with open(os.path.join(repo, "data/dot2_context.jsonl")) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    # keep the last record per flip
    by = {}
    for r in rows:
        by[int(r["flip_t"])] = r
    return [by[k] for k in sorted(by)]

def _sgn(x, dead=0.0):
    if x is None:
        return 0
    return 1 if x > dead else (-1 if x < -dead else 0)

def trend_and_distortion(r):
    """RANK_FORMULA.md (2026-12-21) main line: window 30d, OI included."""
    votes = [_sgn(r.get("tq"), 0.1), _sgn(r.get("mh")),
             _sgn(None if r.get("ri") is None else r["ri"] - 50), _sgn(r.get("vw"))]
    up, dn = votes.count(1), votes.count(-1)
    ranks = [r.get(k) for k in ("r_tq", "r_vr", "r_vx", "r_oq")]
    if any(v is None for v in ranks):
        trend = {"dir": None, "stage": "unknown"}
    else:
        k = sum(1 for v in ranks if v >= 0.7)
        if up == dn:
            trend = {"dir": None, "stage": "none", "votes": [up, dn], "k": k}
        else:
            d = "up" if up > dn else "down"
            nv = max(up, dn)
            stage = "strong" if (nv >= 3 and k >= 3) else ("mid" if (nv >= 3 and k == 2) else "weak")
            trend = {"dir": d, "stage": stage, "votes": [up, dn], "k": k}
    rfr, rls, rtd, rp, roq = (r.get(k) for k in ("r_fr", "r_ls", "r_td", "rp", "r_oq"))
    if None in (rfr, rls, rtd, rp, roq):
        dist = {"dir": None, "stage": "unknown"}
    else:
        dpts = (rfr >= 0.8) + (rls >= 0.8) + (rtd <= 0.3 and rp >= 70)
        upts = (rfr <= 0.2) + (rls <= 0.2) + (rtd <= 0.3 and rp <= 30)
        if roq <= 0.3 and dpts != upts:
            if dpts > upts:
                dpts += 1
            else:
                upts += 1
        if dpts == upts:
            dist = {"dir": None, "stage": "none", "pts": [int(upts), int(dpts)]}
        else:
            d = "down" if dpts > upts else "up"
            n = max(dpts, upts)
            dist = {"dir": d, "stage": "strong" if n >= 3 else ("mid" if n == 2 else "weak"),
                    "pts": [int(upts), int(dpts)]}
    return trend, dist
