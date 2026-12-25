"""2点目の時点の前後にある予定と、Polymarket の関連マーケットを集める（記録用。予想や判定はしない）。

予定:
- Deribit のオプション満期: 毎週金曜 08:00 UTC。その月の最後の金曜は月末、3・6・9・12月の最後の金曜は四半期末
- 米国の重要指標: ForexFactory の今週の予定（公開のJSON）のうち、通貨USD・重要度High のもの。
  取得元は頻繁な取得を嫌うので、6時間以内に取ったものは data/events/ff_thisweek.json を使い回す
どちらも2点目の足が閉じた時刻の前後 WINDOW_H 時間にあるものだけを返す。

Polymarket（公開の検索API、認証なし）:
- PM_QUERIES の語で今開いているマーケットを検索し、次の基準で拾う:
  取引中（active かつ closed でない）、締切が今から PM_MAX_DAYS 日以内、問いが PM_KEYWORDS に当たる、
  24時間の取引額が PM_MIN_VOL24 ドル以上。24時間の取引額の多い順に PM_TOP 件
- 残す値: 問い、1つ目の答え（Yes など）の確率、24時間の確率の変化、24時間の取引額、締切
"""
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta

import requests

VERSION = 1
WINDOW_H = 6
FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
FF_CACHE = "data/events/ff_thisweek.json"
FF_MAX_AGE = 6 * 3600
PM_URL = "https://gamma-api.polymarket.com/public-search"
PM_QUERIES = ("bitcoin", "fed", "crypto")
PM_KEYWORDS = re.compile(r"bitcoin|\bbtc\b|\bfed\b|fomc|interest rate|rate cut|rate hike|powell|\bcpi\b|inflation|recession|"
                         r"crypto|\betf\b|strategic reserve|microstrategy|saylor|tariff", re.I)
PM_MIN_VOL24 = 20000
PM_MAX_DAYS = 31
PM_TOP = 5
UA = {"User-Agent": "btc-oi-recorder (research log)"}


def deribit_expiries(t_from, t_to):
    out = []
    d = datetime.fromtimestamp(t_from, tz=timezone.utc).date() - timedelta(days=1)
    end = datetime.fromtimestamp(t_to, tz=timezone.utc).date() + timedelta(days=1)
    while d <= end:
        if d.weekday() == 4:
            t = int(datetime(d.year, d.month, d.day, 8, tzinfo=timezone.utc).timestamp())
            if t_from <= t <= t_to:
                last = (d + timedelta(days=7)).month != d.month
                kind = "q" if last and d.month in (3, 6, 9, 12) else "m" if last else "w"
                name = {"q": "Deribit四半期末の満期", "m": "Deribit月末の満期", "w": "Deribit週次の満期"}[kind]
                out.append({"kind": kind, "title": name, "t": t})
        d += timedelta(days=1)
    return out


def _ff_load(now):
    try:
        with open(FF_CACHE, encoding="utf-8") as f:
            c = json.load(f)
        if now - c.get("fetched_at", 0) < FF_MAX_AGE:
            return c.get("data") or []
    except (OSError, ValueError):
        c = None
    r = requests.get(FF_URL, headers=UA, timeout=15)
    r.raise_for_status()
    data = r.json()
    os.makedirs(os.path.dirname(FF_CACHE), exist_ok=True)
    with open(FF_CACHE, "w", encoding="utf-8") as f:
        json.dump({"fetched_at": int(now), "data": data}, f, ensure_ascii=False)
    return data


def us_events(t_from, t_to, now=None):
    now = now or time.time()
    out = []
    for e in _ff_load(now):
        try:
            if str(e.get("country", "")).upper() != "USD" or str(e.get("impact", "")).lower() != "high":
                continue
            t = int(datetime.fromisoformat(str(e["date"])).timestamp())
        except (KeyError, ValueError, TypeError):
            continue
        if t_from <= t <= t_to:
            out.append({"kind": "u", "title": str(e.get("title", ""))[:60], "t": t,
                        "forecast": e.get("forecast") or None, "previous": e.get("previous") or None})
    return out


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def polymarket(now=None):
    now = now or time.time()
    seen, rows = set(), []
    for q in PM_QUERIES:
        r = requests.get(PM_URL, params={"q": q, "events_status": "active", "limit_per_type": 20, "keep_closed_markets": 0},
                         headers=UA, timeout=15)
        r.raise_for_status()
        for ev in (r.json() or {}).get("events") or []:
            for m in ev.get("markets") or []:
                mid = m.get("id") or m.get("slug")
                if not mid or mid in seen:
                    continue
                if not m.get("active") or m.get("closed"):
                    continue
                try:
                    end = datetime.fromisoformat(str(m.get("endDate")).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if not (now < end <= now + PM_MAX_DAYS * 86400):
                    continue
                question = str(m.get("question") or ev.get("title") or "")
                if not PM_KEYWORDS.search(question + " " + str(ev.get("title") or "")):
                    continue
                vol = _num(m.get("volume24hr")) or 0.0
                if vol < PM_MIN_VOL24:
                    continue
                try:
                    prices = json.loads(m.get("outcomePrices") or "[]")
                    outcomes = json.loads(m.get("outcomes") or "[]")
                except (TypeError, ValueError):
                    continue
                if not prices:
                    continue
                seen.add(mid)
                d1 = _num(m.get("oneDayPriceChange"))
                rows.append({"q": question[:120], "slug": m.get("slug"), "out": (outcomes[0] if outcomes else "Yes"),
                             "p": round(float(prices[0]) * 100, 1), "d1": None if d1 is None else round(d1 * 100, 1),
                             "vol24": round(vol), "end": int(end)})
    rows.sort(key=lambda x: -x["vol24"])
    return rows[:PM_TOP]


def event_context(t_end):
    """t_end は2点目の足が閉じた時刻。取れなかったものは *_error に理由を残して続ける。"""
    out = {"ev_version": VERSION}
    a, b = t_end - WINDOW_H * 3600, t_end + WINDOW_H * 3600
    evs = deribit_expiries(a, b)
    try:
        evs += us_events(a, b)
    except Exception as e:  # noqa: BLE001
        out["ev_error"] = f"{type(e).__name__}: {e}"[:200]
    evs.sort(key=lambda e: abs(e["t"] - t_end))
    for e in evs:
        e["min"] = round((e["t"] - t_end) / 60)
    out["events"] = evs
    try:
        out["pm"] = polymarket()
        out["pm_at"] = int(time.time())
    except Exception as e:  # noqa: BLE001
        out["pm_error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def lines(ctx):
    """Discord の通知文に足す行（値がなければ空）。"""
    jst = timezone(timedelta(hours=9))
    out = []
    for e in (ctx.get("events") or [])[:3]:
        hm = datetime.fromtimestamp(e["t"], tz=jst).strftime("%H:%M")
        rel = f"あと{e['min']}分" if e["min"] >= 0 else f"{-e['min']}分前"
        out.append(f"予定: {hm} JST {e['title']}（{rel}）")
    for m in (ctx.get("pm") or [])[:3]:
        d1 = "" if m.get("d1") is None else f"、24h {m['d1']:+.1f}pt"
        out.append(f"Polymarket: {m['q'][:60]} → {m['out']} {m['p']:.0f}%{d1}")
    return "".join(x + "\n" for x in out)
