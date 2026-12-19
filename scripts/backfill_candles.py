"""HelloTrade の過去の1分足を日ごとに取り、data/books/hellotrade/backfill/ に残す（手動実行用、読むだけ）。
  python scripts/backfill_candles.py --symbols BTC,ETH --days 8
"""
import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from book_recorder.hellotrade import fetch_candles  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbols", default="BTC,ETH")
    ap.add_argument("--days", type=int, default=8)
    a = ap.parse_args()
    now = int(time.time()) // 60 * 60
    out_dir = ROOT / "data/books/hellotrade/backfill"
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {}
    for s in [x.strip() for x in a.symbols.split(",") if x.strip()]:
        rows, errs = [], []
        for k in range(a.days, 0, -1):
            t0 = now - k * 86400
            t1 = t0 + 86400 - 60
            # 6時間ずつ取る（1回の量に上限があっても欠けにくいように）
            for h in range(4):
                a0, a1 = t0 + h * 21600, min(t0 + (h + 1) * 21600 - 60, t1)
                r, e = fetch_candles(s, a0, a1)
                rows += r; errs += e
                time.sleep(0.5)
        rows = {r["t"]: r for r in rows}
        rows = [rows[t] for t in sorted(rows)]
        day0 = datetime.fromtimestamp(now - a.days * 86400, tz=timezone.utc).strftime("%Y%m%d")
        day1 = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")
        p = out_dir / f"candles_1m_{s}_{day0}_{day1}.jsonl"
        p.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows), encoding="utf-8")
        report[s] = {"candles": len(rows), "errors": errs[:5], "file": str(p.relative_to(ROOT))}
    print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
