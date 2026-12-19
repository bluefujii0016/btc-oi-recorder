"""取引所ごとの reader が返す形と、板の集計（取引所に依存しない部分）。"""
from dataclasses import dataclass, field


@dataclass
class Collected:
    """1回の実行で読んだもの。値はすべて数値に直してある。"""
    books: list = field(default_factory=list)    # {"t_ms", "symbol", "bids": [[price, qty, n]], "asks": [...]}
    tickers: list = field(default_factory=list)  # {"t_ms", "symbol", "mark", "index", "last", "last_t_ms", "bid", "ask", "funding", "next_funding", "vol24"}
    trades: list = field(default_factory=list)   # {"t_ms", "symbol", "price", "qty", "taker"}（taker が None = 清算の引き取り・ADL・取消）
    candles: list = field(default_factory=list)  # {"t", "symbol", "o", "h", "l", "c", "vol", "vwa"}（t は足の始まりの unix 秒）
    errors: list = field(default_factory=list)   # 取引所から返ったエラーや、接続の失敗
    auth_required: bool = False                  # ログインが要ると分かったら True


class Reader:
    name = "base"

    def collect(self, symbols, seconds, candle_minutes):
        """symbols の公開データを seconds 秒読む。過去 candle_minutes 分の1分足も取る。Collected を返す。"""
        raise NotImplementedError


BANDS = (0.001, 0.005, 0.01)  # 中値から 0.1%・0.5%・1% 以内


def summarize_book(b, tick=None):
    """板1枚を、スプレッドと中値からの幅ごとの厚さにまとめる。tick があればマーク・直近価格とのずれも付ける。"""
    bids, asks = b["bids"], b["asks"]
    out = {"t_ms": b["t_ms"], "symbol": b["symbol"], "n_bid": len(bids), "n_ask": len(asks)}
    if not bids or not asks:
        return out
    bb, ba = bids[0][0], asks[0][0]
    mid = (bb + ba) / 2
    out.update({"best_bid": bb, "best_ask": ba, "mid": mid, "spread_pct": (ba - bb) / mid * 100,
                "best_bid_qty": bids[0][1], "best_ask_qty": asks[0][1]})
    for w in BANDS:
        k = f"{w * 100:g}"
        bq = sum(q for p, q, _ in bids if p >= mid * (1 - w))
        aq = sum(q for p, q, _ in asks if p <= mid * (1 + w))
        out[f"bid_qty_{k}"], out[f"ask_qty_{k}"] = bq, aq
        out[f"bid_usd_{k}"], out[f"ask_usd_{k}"] = bq * mid, aq * mid
    out["bid_edge_pct"] = (mid - bids[-1][0]) / mid * 100  # 読めた一番遠い段まで
    out["ask_edge_pct"] = (asks[-1][0] - mid) / mid * 100
    if tick:
        for k in ("mark", "index", "last"):
            if tick.get(k):
                out[k] = tick[k]
                out[f"mid_vs_{k}_pct"] = (mid / tick[k] - 1) * 100
        if tick.get("last") and tick.get("mark"):
            out["last_vs_mark_pct"] = (tick["last"] / tick["mark"] - 1) * 100
        if tick.get("last"):
            out["last_outside_book"] = bool(tick["last"] < bb or tick["last"] > ba)
    return out
