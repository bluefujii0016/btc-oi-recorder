#!/usr/bin/env python3
"""
長期検証用データセットの過去延長版(2019年〜2024-09-30)を作るスクリプト

既存の sar_history_BTCUSDT_15m.csv.gz(2024-10-01〜)より前の期間について、
Binance公式の過去データ(data.binance.vision)から BTCUSDT無期限の確定15分足を取得し、
稼働中の sar_tracker.py と同じ関数(bootstrap_psar / step_psar)で SAR・N・ローソク足パターンを計算する。
列の定義は既存ファイルと同じ。既存ファイルは変更しない(README 第1章のルール)。

照合: 終了日の翌日から7日分(2024-10-01〜10-07)も余分に計算し、既存ファイルと
トレンド・N・SAR が一致するかを確かめる(助走の違いが消えているかの確認)。照合分は出力しない。

  出力: data/history/sar_history_BTCUSDT_15m_2019-2024.csv.gz
        data/history/sar_history_ext_manifest.json(期間・本数・転換回数・欠損・SHA-256・照合結果)

使い方(リポジトリのルートで):
  python scripts/build_sar_history_ext.py                 # 2019-09 〜 2024-09-30
  python scripts/build_sar_history_ext.py 2020-01-01      # 開始日を指定
"""
import csv, gzip, hashlib, io, json, os, sys, time, zipfile
from datetime import date, datetime, timedelta, timezone

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sar_tracker as S  # noqa: E402

ROOT = os.path.dirname(HERE)
HIST = os.path.join(ROOT, "data", "history")
OUT = os.path.join(HIST, "sar_history_BTCUSDT_15m_2019-2024.csv.gz")
MANIFEST = os.path.join(HIST, "sar_history_ext_manifest.json")
EXISTING = os.path.join(HIST, "sar_history_BTCUSDT_15m.csv.gz")

FIRST_MONTH = date(2019, 9, 1)                    # BTCUSDT無期限の上場月
END = date(2024, 10, 1)                           # この日の00:00 UTCより前を出力(既存ファイルの開始)
CHECK_DAYS = 7                                    # 既存ファイルとの照合に使う日数
WARMUP_DAYS = 3                                   # 既存スクリプトと同じ助走
BAR = 900
BASE = "https://data.binance.vision/data/futures/um"
MONTHLY = BASE + "/monthly/klines/BTCUSDT/15m/BTCUSDT-15m-{y:04d}-{m:02d}.zip"
DAILY = BASE + "/daily/klines/BTCUSDT/15m/BTCUSDT-15m-{d}.zip"

COLS = ["t", "datetime_utc", "open", "high", "low", "close", "volume", "quote_volume", "trades",
        "taker_buy_volume", "taker_buy_quote_volume", "sar", "af", "ep", "trend", "dots_since_flip",
        "reversed", "trend_8h", "trend_12h", "trend_24h", "candlestick_patterns"]


def parse(rows):
    out = []
    for r in rows:
        if not r or not str(r[0]).strip().isdigit():
            continue                                   # ヘッダ行を飛ばす
        t = int(r[0])
        t = t // 1000 if t > 10**12 else t              # ミリ秒(念のためマイクロ秒にも対応)
        t = t // 1000 if t > 10**11 else t
        out.append({"t": t, "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                    "c": float(r[4]), "v": float(r[5]), "qv": float(r[7]), "n": int(r[8]),
                    "tbv": float(r[9]), "tbqv": float(r[10])})
    return out


def get_zip(url):
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=120)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            with zipfile.ZipFile(io.BytesIO(r.content)) as z, z.open(z.namelist()[0]) as f:
                return parse(csv.reader(io.TextIOWrapper(f, "utf-8")))
        except requests.RequestException as e:
            print(f"    再試行 {attempt + 1}/4: {e}")
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"取得に失敗しました: {url}")


def next_month(d):
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1)


def fetch_range(first_day, last_day):
    """first_day 〜 last_day(含まない)の足を、月単位のzip→無ければ日単位のzipで取得する"""
    bars, missing_days = [], []
    m = first_day.replace(day=1)
    while m < last_day:
        got = get_zip(MONTHLY.format(y=m.year, m=m.month))
        if got is not None:
            print(f"  {m:%Y-%m} : {len(got)}本(月単位)")
            bars += got
        else:
            d, cnt = m, 0
            while d < next_month(m) and d < last_day:
                g = get_zip(DAILY.format(d=d.isoformat()))
                if g is None:
                    missing_days.append(d.isoformat())
                else:
                    bars += g; cnt += len(g)
                d += timedelta(days=1)
            print(f"  {m:%Y-%m} : {cnt}本(日単位、取得できなかった日 {sum(1 for x in missing_days if x.startswith(m.strftime('%Y-%m')))}日)")
        m = next_month(m)
    lo = int(datetime(first_day.year, first_day.month, first_day.day, tzinfo=timezone.utc).timestamp())
    hi = int(datetime(last_day.year, last_day.month, last_day.day, tzinfo=timezone.utc).timestamp())
    uniq = {b["t"]: b for b in bars if lo <= b["t"] < hi}
    return [uniq[t] for t in sorted(uniq)], missing_days


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_rows(bars, start_t):
    warm = [b for b in bars if b["t"] < start_t]
    body = [b for b in bars if b["t"] >= start_t]
    state, _ = S.bootstrap_psar(warm)
    close_by_t = {b["t"]: b["c"] for b in bars}
    rows, flips = [], 0
    for b in body:
        state, rec = S.step_psar(state, b)
        flips += rec["reversed"]
        tr = {}
        for hh in S.TREND_WINDOWS_HOURS:
            ref = close_by_t.get(b["t"] - hh * 3600)
            tr[hh] = "" if ref is None else ("up" if b["c"] > ref else "down")
        rows.append([b["t"], datetime.fromtimestamp(b["t"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                     b["o"], b["h"], b["l"], b["c"], b["v"], b["qv"], b["n"], b["tbv"], b["tbqv"],
                     round(rec["sar"], 2), round(rec["af"], 2), rec["ep"], rec["trend"], rec["dots_since_flip"],
                     int(rec["reversed"]), tr[8], tr[12], tr[24], "|".join(rec.get("candlestick_patterns") or [])])
    return rows


def compare_with_existing(rows, lo_t, hi_t):
    """lo_t <= t < hi_t の範囲で、既存ファイルとトレンド・N・SARが一致するかを数える"""
    if not os.path.exists(EXISTING):
        return {"note": "既存ファイルが見つからないため照合なし"}
    ex = {}
    with gzip.open(EXISTING, "rt", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            t = int(r["t"])
            if t >= hi_t:
                break
            if t >= lo_t:
                ex[t] = r
    mine = [r for r in rows if lo_t <= r[0] < hi_t and r[0] in ex]
    if not mine:
        return {"note": "照合できる足がない"}
    same_tn = sum(1 for r in mine if ex[r[0]]["trend"] == r[14] and int(ex[r[0]]["dots_since_flip"]) == r[15])
    same_sar = sum(1 for r in mine if abs(float(ex[r[0]]["sar"]) - r[11]) < 0.011)
    same_px = sum(1 for r in mine if float(ex[r[0]]["close"]) == r[5])
    # 最初に一致し始めた足(助走の違いが消えた時点)
    first_match = next((r[1] for r in mine if ex[r[0]]["trend"] == r[14] and int(ex[r[0]]["dots_since_flip"]) == r[15]), None)
    last_mismatch = None
    for r in mine:
        if not (ex[r[0]]["trend"] == r[14] and int(ex[r[0]]["dots_since_flip"]) == r[15]):
            last_mismatch = r[1]
    return {"bars": len(mine), "trend_and_N_match": same_tn, "sar_match": same_sar, "close_match": same_px,
            "first_match_utc": first_match, "last_mismatch_utc": last_mismatch}


def main():
    start = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else FIRST_MONTH
    check_end = END + timedelta(days=CHECK_DAYS)
    print(f"Binanceの確定15分足を取得中({start} 〜 {check_end} の前日まで、うち {END} 以降は照合用)...")
    bars, missing = fetch_range(start, check_end)
    if len(bars) < 1000:
        raise RuntimeError("取得できた足が少なすぎます。data.binance.vision に接続できているか確認してください")

    first_t = bars[0]["t"]
    start_t = first_t + WARMUP_DAYS * 86400                       # 最初の足から3日分を助走にする
    start_t -= start_t % 86400                                     # 日の境目にそろえる
    start_t += 86400
    end_t = int(datetime(END.year, END.month, END.day, tzinfo=timezone.utc).timestamp())

    gaps = [(a["t"], b["t"]) for a, b in zip(bars, bars[1:]) if b["t"] - a["t"] != BAR]
    print(f"  合計 {len(bars)}本  最初の足 {datetime.fromtimestamp(first_t, tz=timezone.utc):%Y-%m-%d %H:%M} UTC  欠損箇所 {len(gaps)}")
    for a, b in gaps[:20]:
        print(f"    欠損: {datetime.fromtimestamp(a, tz=timezone.utc):%Y-%m-%d %H:%M} の次が "
              f"{datetime.fromtimestamp(b, tz=timezone.utc):%Y-%m-%d %H:%M}")

    rows = build_rows(bars, start_t)
    check = compare_with_existing(rows, end_t, end_t + CHECK_DAYS * 86400)
    out_rows = [r for r in rows if r[0] < end_t]
    flips = sum(r[16] for r in out_rows)

    os.makedirs(HIST, exist_ok=True)
    with gzip.open(OUT, "wt", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLS)
        w.writerows(out_rows)

    manifest = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        "script": "scripts/build_sar_history_ext.py",
        "source": "data.binance.vision futures/um BTCUSDT 15m klines",
        "file": os.path.relpath(OUT, ROOT),
        "sha256": sha256(OUT),
        "rows": len(out_rows),
        "range_utc": [out_rows[0][1], out_rows[-1][1]],
        "flips": flips,
        "warmup_from_utc": datetime.fromtimestamp(first_t, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
        "gaps": [[datetime.fromtimestamp(a, tz=timezone.utc).strftime("%Y-%m-%d %H:%M"),
                  datetime.fromtimestamp(b, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")] for a, b in gaps],
        "missing_daily_files": missing,
        "check_against_existing_2024_10_01_07": check,
    }
    with open(MANIFEST, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    print("\n=== 完了 ===")
    print(f"出力: {os.path.relpath(OUT, ROOT)}  {len(out_rows)}行  {out_rows[0][1]} 〜 {out_rows[-1][1]} UTC  転換 {flips}回")
    print(f"SHA-256: {manifest['sha256']}")
    print(f"既存ファイルとの照合(2024-10-01〜07): {json.dumps(check, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
