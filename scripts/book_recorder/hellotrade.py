"""HelloTrade の公開マーケットデータ（WebSocket）を読む。読むだけで、認証も発注もしない。

資料: https://docs.hello.trade/developer-tools/websocket-api/market-data/
- orderbook: 段ごとに price / quantity / numberOfOrders、timeStamp はミリ秒
- ticker: markPrice / indexPrice（Stork）、lastPrice、fundingRate（毎時）など
- trades: price / quantity / timestamp(ms) / takerSide。takerSide が無い = 清算の引き取り・ADL・取消。数量が負 = 取消
- candles: from/to と combined:true で過去分をまとめて返す
"""
import json
import os
import time
import urllib.parse

import websocket

from .base import Collected, Reader

URL = "wss://marketdata.app.hello.trade/ws"
AUTH_WORDS = ("auth", "unauthor", "forbidden", "login", "api key", "apikey", "token")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _levels(xs):
    return [[_f(v.get("price")), _f(v.get("quantity")), int(_f(v.get("numberOfOrders")) or 0)] for v in xs or []]


class HelloTradeReader(Reader):
    name = "hellotrade"

    def _connect(self):
        opts = {"timeout": 20}
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        if proxy:  # Actions では通常なし。手元で試すとき用
            p = urllib.parse.urlparse(proxy)
            opts.update(http_proxy_host=p.hostname, http_proxy_port=p.port, proxy_type="http")
        return websocket.create_connection(URL, **opts)

    def collect(self, symbols, seconds, candle_minutes):
        c = Collected()
        try:
            ws = self._connect()
        except websocket.WebSocketBadStatusException as e:
            c.errors.append(f"connect: HTTP {e.status_code}")
            c.auth_required = e.status_code in (401, 403)
            return c
        except Exception as e:  # noqa: BLE001
            c.errors.append(f"connect: {type(e).__name__}: {e}")
            return c
        now = int(time.time())
        subs = [
            {"type": "subscribe", "channel": "orderbook", "symbols": symbols, "levels": 100, "orderbookInterval": 1000},
            {"type": "subscribe", "channel": "ticker", "symbols": symbols, "interval": 1000},
            {"type": "subscribe", "channel": "trades", "symbols": symbols, "limit": 500},
            {"type": "subscribe", "channel": "candles", "symbols": symbols, "timespan": "MINUTE", "multiplier": 1,
             "from": now - candle_minutes * 60, "to": now, "combined": True},
        ]
        for s in subs:
            ws.send(json.dumps(s))
        ws.settimeout(5)
        t_end = time.time() + seconds
        last_tick = {}
        while time.time() < t_end:
            try:
                raw = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            except Exception as e:  # noqa: BLE001
                c.errors.append(f"recv: {type(e).__name__}: {e}")
                break
            if not raw:
                continue
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            typ, ch, d = m.get("type"), m.get("channel"), m.get("data") or {}
            if typ == "error":
                msg = json.dumps(m, ensure_ascii=False)[:300]
                c.errors.append(msg)
                if any(w in msg.lower() for w in AUTH_WORDS):
                    c.auth_required = True
                    break
                continue
            if typ != "marketData":
                continue
            if ch == "orderbook":
                c.books.append({"t_ms": int(d.get("timeStamp") or time.time() * 1000), "symbol": d.get("symbol"),
                                "bids": _levels(d.get("bids")), "asks": _levels(d.get("asks"))})
            elif ch == "ticker":
                t = {"t_ms": int(d.get("timeStamp") or time.time() * 1000), "symbol": d.get("symbol"),
                     "mark": _f(d.get("markPrice")), "index": _f(d.get("indexPrice")), "last": _f(d.get("lastPrice")),
                     "last_t_ms": d.get("lastPriceTimestamp"), "bid": _f(d.get("bidPrice")), "ask": _f(d.get("askPrice")),
                     "funding": _f(d.get("fundingRate")), "next_funding": d.get("nextFundingTime"),
                     "vol24": _f(d.get("volume"))}
                c.tickers.append(t); last_tick[t["symbol"]] = t
            elif ch == "trades":
                q = _f(d.get("quantity"))
                if not q or not d.get("timestamp"):
                    continue  # 過去分の終わりを示す数量0の行
                c.trades.append({"t_ms": int(d["timestamp"]), "symbol": d.get("symbol"), "price": _f(d.get("price")),
                                 "qty": q, "taker": d.get("takerSide")})
            elif ch == "candles":
                rows = d.get("candles") if isinstance(d.get("candles"), list) else [d]
                for r in rows:
                    if r.get("timeStamp") is None:
                        continue
                    c.candles.append({"t": int(r["timeStamp"]), "symbol": r.get("symbol") or d.get("symbol"),
                                      "o": _f(r.get("open")), "h": _f(r.get("high")), "l": _f(r.get("low")),
                                      "c": _f(r.get("close")), "vol": _f(r.get("volume")), "vwa": _f(r.get("vwa"))})
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
        return c


def fetch_candles(symbol, t_from, t_to, wait=15):
    """過去の1分足を from〜to（unix秒）でまとめて取る。読むだけ。"""
    r = HelloTradeReader()
    ws = r._connect()
    ws.send(json.dumps({"type": "subscribe", "channel": "candles", "symbols": [symbol], "timespan": "MINUTE",
                        "multiplier": 1, "from": int(t_from), "to": int(t_to), "combined": True}))
    ws.settimeout(5)
    out, errors, t_end = {}, [], time.time() + wait
    while time.time() < t_end:
        try:
            raw = ws.recv()
        except websocket.WebSocketTimeoutException:
            if out:
                break
            continue
        try:
            m = json.loads(raw)
        except ValueError:
            continue
        if m.get("type") == "error":
            errors.append(json.dumps(m, ensure_ascii=False)[:300]); break
        if m.get("type") != "marketData" or m.get("channel") != "candles":
            continue
        d = m.get("data") or {}
        rows = d.get("candles") if isinstance(d.get("candles"), list) else [d]
        got_batch = isinstance(d.get("candles"), list)
        for x in rows:
            if x.get("timeStamp") is None:
                continue
            t = int(x["timeStamp"])
            if t_from <= t <= t_to:
                out[t] = {"t": t, "symbol": symbol, "o": _f(x.get("open")), "h": _f(x.get("high")), "l": _f(x.get("low")),
                          "c": _f(x.get("close")), "vol": _f(x.get("volume")), "vwa": _f(x.get("vwa"))}
        if got_batch:
            break
    try:
        ws.close()
    except Exception:  # noqa: BLE001
        pass
    return [out[k] for k in sorted(out)], errors
