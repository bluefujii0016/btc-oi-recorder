"""取引所の公開データを読んで data/books/<取引所>/ に残す（15分ごとに Actions から実行）。

読むだけ。発注・認証・口座への操作はしない。
  python scripts/record_books.py --exchange hellotrade --symbols BTC,ETH --seconds 60 --until 2027-01-09

保存するもの（日付は UTC）:
  <日付>/book_summary.jsonl  板1枚ごとのスプレッドと厚さ（中値から0.1/0.5/1%）、マーク・直近価格とのずれ
  <日付>/book_full.jsonl     実行ごとに銘柄1枚、100段そのまま
  <日付>/ticker.jsonl        マーク・指数・直近価格・資金調達率（1秒ごと）
  <日付>/trades.jsonl        約定（重複は除く）。taker が null = 清算の引き取り・ADL・取消
  <日付>/candles_1m.jsonl    1分足（重複は除き、同じ足は新しい方で上書き）
  status.json                最後の実行の結果
ログインが要ると分かったら status に書いて、終了コード2で止める。
"""
import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from book_recorder import READERS  # noqa: E402
from book_recorder.base import summarize_book  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def day_of(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


def append(path, rows):
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def read_jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def by_day(rows, key):
    g = {}
    for r in rows:
        g.setdefault(key(r), []).append(r)
    return g


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exchange", default="hellotrade", choices=sorted(READERS))
    ap.add_argument("--symbols", default="BTC,ETH")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--candle-minutes", type=int, default=30)
    ap.add_argument("--until", default="", help="この日（UTC）以降は何もしない。例 2027-01-08")
    ap.add_argument("--out", default=str(ROOT / "data/books"))
    a = ap.parse_args()

    if a.until and datetime.now(timezone.utc).strftime("%Y-%m-%d") >= a.until:
        print(f"{a.until} を過ぎたので記録しません"); return

    symbols = [s.strip() for s in a.symbols.split(",") if s.strip()]
    base = Path(a.out) / a.exchange
    started = datetime.now(timezone.utc)
    c = READERS[a.exchange]().collect(symbols, a.seconds, a.candle_minutes)

    status = {"run_at": started.isoformat(timespec="seconds"), "exchange": a.exchange, "symbols": symbols,
              "books": len(c.books), "tickers": len(c.tickers), "trades_read": len(c.trades),
              "candles_read": len(c.candles), "errors": c.errors[:10], "auth_required": c.auth_required}

    # 板: 全部を要約、銘柄ごとに最後の1枚はそのまま残す
    tick_at = {}
    for t in sorted(c.tickers, key=lambda x: x["t_ms"]):
        tick_at.setdefault(t["symbol"], []).append(t)

    def nearest_tick(sym, ms):
        best = None
        for t in tick_at.get(sym, []):
            if t["t_ms"] <= ms + 1500:
                best = t
        return best

    summ = [summarize_book(b, nearest_tick(b["symbol"], b["t_ms"])) for b in c.books]
    for d, rows in by_day(summ, lambda r: day_of(r["t_ms"])).items():
        append(base / d / "book_summary.jsonl", rows)
    last_full = {}
    for b in c.books:
        last_full[b["symbol"]] = b
    for d, rows in by_day(list(last_full.values()), lambda r: day_of(r["t_ms"])).items():
        append(base / d / "book_full.jsonl", rows)
    for d, rows in by_day(c.tickers, lambda r: day_of(r["t_ms"])).items():
        append(base / d / "ticker.jsonl", rows)

    # 約定: その日と前日の記録と照らして重複を除く
    new_trades = 0
    for d, rows in by_day(c.trades, lambda r: day_of(r["t_ms"])).items():
        prev_day = (datetime.strptime(d, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        seen = {(r["symbol"], r["t_ms"], r["price"], r["qty"], r.get("taker"))
                for p in (base / d / "trades.jsonl", base / prev_day / "trades.jsonl") for r in read_jsonl(p)}
        fresh, keys = [], set()
        for r in sorted(rows, key=lambda x: x["t_ms"]):
            k = (r["symbol"], r["t_ms"], r["price"], r["qty"], r.get("taker"))
            if k in seen or k in keys:
                continue
            keys.add(k); fresh.append(r)
        append(base / d / "trades.jsonl", fresh)
        new_trades += len(fresh)
    status["trades_new"] = new_trades

    # 1分足: 同じ足は新しい方で置き換える（まだ閉じていない足が後で確定するため）
    for d, rows in by_day(c.candles, lambda r: day_of(r["t"] * 1000)).items():
        p = base / d / "candles_1m.jsonl"
        cur = {(r["symbol"], r["t"]): r for r in read_jsonl(p)}
        for r in rows:
            cur[(r["symbol"], r["t"])] = r
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n"
                             for r in sorted(cur.values(), key=lambda x: (x["symbol"], x["t"]))), encoding="utf-8")

    base.mkdir(parents=True, exist_ok=True)
    (base / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(status, ensure_ascii=False))
    if c.auth_required:
        print("ログインが必要なようなので止めます"); sys.exit(2)
    if not c.books and not c.tickers and not c.trades:
        print("何も読めませんでした"); sys.exit(1)


if __name__ == "__main__":
    main()
