"""devwatch の監視ウォレットを、決めた基準で自動に選ぶ（pump.fun の卒業銘柄を出したdev）。

読むだけで、認証・発注・ウォレットへの操作はしない。使うのは
  GeckoTerminal の公開API（キーなし）: 卒業した銘柄のプール一覧（PumpSwap）と、比べる相手の銘柄（pump.fun の bonding curve）
  Solana の公開RPC: 銘柄ごとの bonding curve アカウントから作った人（creator）を読む

後から成績で選び直すと結果が良く見えるだけになるので、選んだ群は
data/devwatch/cohorts/cohort_YYYYMMDD.json に選んだ時刻・基準ごと固定して保存し、上書きしない。
記録に使う群は data/devwatch/cohorts/ACTIVE.txt に書いた1つだけ（wallets.json をそこから作る）。

使い方:
  python scripts/devwatch_select.py probe     # 動作確認（保存しない）
  python scripts/devwatch_select.py select    # 今日の日付で群を選んで保存し、ACTIVE にする（今日の群が既にあれば何もしない）
"""
import argparse
import base64
import datetime as dt
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import devwatch as dw  # noqa: E402

ROOT = dw.ROOT
COHORT_DIR = os.path.join(ROOT, "cohorts")
ACTIVE = os.path.join(COHORT_DIR, "ACTIVE.txt")
GT = "https://api.geckoterminal.com/api/v2"
PUMP = dw.PUMPFUN

# 選び方（変えるときは新しい日付の群として選び直す。古い群の基準は変えない）
CRITERIA = {
    "version": 1,
    "graduated": {
        "source": "GeckoTerminal solana / dex=pumpswap のプールを24時間の取引数が多い順に（キーなしで取れる上限の10ページ=200件）",
        "require": "基軸でない側の銘柄が pump.fun 製（bonding curve があり complete=true）",
        "dev": "bonding curve の creator",
        "n_max": 150,
        "order": "取引数の多い順、同じdevは1回だけ",
        "note": "選んだ日に売買が活発な卒業銘柄のdev。卒業した日は問わない（graduated_at に残す）",
    },
    "baseline": {
        "source": "GeckoTerminal solana / new_pools（全dexの新しいプール、10ページ）のうち dex=pump-fun",
        "require": "bonding curve があり complete=false（選んだ時点で未卒業）",
        "dev": "bonding curve の creator",
        "n": 150,
        "exclude": "graduated に選んだdev",
        "sampling": "一様な無作為抽出",
        "seed": None,  # 選ぶ日の YYYYMMDD を入れる
    },
}


# ---------------------------------------------------------------- bonding curve

b58decode, b58encode, find_pda, bonding_curve_address = dw.b58decode, dw.b58encode, dw.find_pda, dw.bonding_curve_address


def read_bonding_curves(mints):
    """mint -> {"curve", "complete", "creator"}。アカウントが無い・pump.fun のものでなければ入れない。"""
    out = {}
    items = [(m, bonding_curve_address(m)) for m in mints if m]
    for i in range(0, len(items), 100):
        chunk = items[i:i + 100]
        res = dw.rpc("getMultipleAccounts", [[c for _, c in chunk], {"encoding": "base64", "commitment": "confirmed"}])
        for (mint, curve), acc in zip(chunk, (res or {}).get("value") or []):
            if not acc or acc.get("owner") != PUMP:
                continue
            data = base64.b64decode(acc["data"][0])
            if len(data) < 81:
                continue
            # 8(識別子) + u64×5（仮想/実トークン・SOL残高、総供給）= 48、complete(bool) 48、creator 49..81
            out[mint] = {"curve": curve, "complete": bool(data[48]), "creator": b58encode(data[49:81]), "len": len(data)}
    return out


# ---------------------------------------------------------------- GeckoTerminal

_gt_last = [0.0]


def gt(path, tries=5):
    delay = 15
    for i in range(tries):
        wait = 13 - (time.time() - _gt_last[0])  # キーなしは1分に数回まで
        if wait > 0:
            time.sleep(wait)
        _gt_last[0] = time.time()
        req = urllib.request.Request(GT + path, headers={"accept": "application/json", "user-agent": dw.UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429 and i < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("GeckoTerminal: retries exhausted")


def _pool_rows(js):
    out = []
    for p in js.get("data") or []:
        a = p.get("attributes") or {}
        rel = p.get("relationships") or {}
        rid = lambda k: (((rel.get(k) or {}).get("data") or {}).get("id") or "")
        created = a.get("pool_created_at")
        ts = int(dt.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()) if created else None
        out.append({"pool": a.get("address"), "base": rid("base_token").replace("solana_", ""),
                    "quote": rid("quote_token").replace("solana_", ""), "dex": rid("dex"), "created": ts})
    return out


def gt_top_pools(dex, max_pages):
    """dex のプールを24時間の取引数が多い順に（キーなしで取れる並び順はこれと出来高順だけ）。"""
    out = []
    for page in range(1, max_pages + 1):
        rows = _pool_rows(gt(f"/networks/solana/dexes/{dex}/pools?page={page}"))
        if not rows:
            break
        out += rows
    return out


def gt_new_pools(dex, max_pages):
    """Solana の新しいプール（全dex）から dex のものだけ。"""
    out = []
    for page in range(1, max_pages + 1):
        rows = _pool_rows(gt(f"/networks/solana/new_pools?page={page}"))
        if not rows:
            break
        out += [r for r in rows if r["dex"] == dex]
    return out


def meme_mint(base, quote):
    if base == dw.WSOL:
        return quote
    return base


# ---------------------------------------------------------------- select

def cmd_select(args):
    today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    path = os.path.join(COHORT_DIR, f"cohort_{today}.json")
    if os.path.exists(path) and not args.force_write_active:
        print(f"{path} は既にあります。何もしません。")
        return
    now = int(time.time())
    c = CRITERIA["graduated"]
    grad_pools = gt_top_pools("pumpswap", args.pages)
    print(f"pumpswap プール {len(grad_pools)} 件")
    grad, seen_m = [], set()
    for r in grad_pools:
        m = meme_mint(r["base"], r["quote"])
        if m and m not in seen_m:
            seen_m.add(m)
            grad.append((m, r))
    curves = read_bonding_curves([m for m, _ in grad])
    skilled, seen = [], set()
    for m, r in grad:
        info = curves.get(m)
        if not info or not info["complete"]:
            continue
        dev = info["creator"]
        if dev in seen:
            continue
        seen.add(dev)
        skilled.append({"address": dev, "group": "graduated", "mint": m, "pool": r["pool"], "graduated_at": dw.iso(r["created"])})
        if len(skilled) >= c["n_max"]:
            break
    print(f"卒業銘柄のdev {len(skilled)} 件（pump.fun 製でないもの・重複を除いた後）")

    b = CRITERIA["baseline"]
    base_pools = gt_new_pools("pump-fun", args.pages)
    print(f"pump-fun の新しいプール {len(base_pools)} 件")
    base_mints = list(dict.fromkeys(meme_mint(r["base"], r["quote"]) for r in base_pools))
    bcurves = read_bonding_curves(base_mints)
    pool_rows = []
    for m in base_mints:
        info = bcurves.get(m)
        if info and not info["complete"] and info["creator"] not in seen:
            pool_rows.append({"address": info["creator"], "group": "baseline", "mint": m})
    uniq = list({r["address"]: r for r in pool_rows}.values())
    rnd = random.Random(int(today))
    baseline = rnd.sample(uniq, min(b["n"], len(uniq)))
    print(f"比べる相手のdev {len(baseline)} 件（候補 {len(uniq)} 件から無作為）")
    if len(skilled) < 20:
        raise SystemExit("卒業銘柄のdevが20件に届かないので保存しません（読み方を確かめる）")

    criteria = json.loads(json.dumps(CRITERIA))
    criteria["baseline"]["seed"] = int(today)
    cohort = {
        "cohort_id": f"cohort_{today}",
        "selected_at": dw.iso(now),
        "criteria": criteria,
        "note": "測定に使えるのは selected_at より後の取引だけ。この群は上書きしない。",
        "wallets": skilled + baseline,
    }
    os.makedirs(COHORT_DIR, exist_ok=True)
    if not os.path.exists(path):
        dw.save_json(path, cohort)
    with open(ACTIVE, "w") as f:
        f.write(cohort["cohort_id"] + "\n")
    # record が読む wallets.json を ACTIVE の群から作る（added_at = selected_at）
    dw.save_json(dw.WALLETS, {
        "note": f"{cohort['cohort_id']} から自動で作ったもの。手で直さず、選び直すときは devwatch_select.py select を新しい日付で。",
        "cohort_id": cohort["cohort_id"],
        "wallets": [{"address": w["address"], "label": f"{w['group']}:{w['mint'][:6]}", "group": w["group"],
                     "added_at": cohort["selected_at"], "source": cohort["cohort_id"], "active": True} for w in cohort["wallets"]],
    })
    print(f"保存: {path}（{len(cohort['wallets'])} 件）、ACTIVE と wallets.json を更新")


# ---------------------------------------------------------------- probe

def cmd_probe(args):
    # 1) PDA と creator の読み方の確認: pump.fun の直近の Create 取引で、手数料払い主と creator が一致するか
    sigs = dw.get_sigs(PUMP, limit=200)
    checked = 0
    for s in sigs:
        if s.get("err") is not None or checked >= 5:
            continue
        tx = dw.get_tx(s["signature"])
        if not tx or not any("Instruction: Create" in l for l in (tx["meta"].get("logMessages") or [])):
            continue
        ev = dw.classify(tx, dw._keys(tx)[0])
        if not ev or ev.get("kind") != "create" or not ev.get("mint"):
            continue
        info = read_bonding_curves([ev["mint"]]).get(ev["mint"])
        print("create:", ev["mint"], "payer", ev["wallet"][:8], "->", info and {**info, "match": info["creator"] == ev["wallet"]})
        checked += 1
    print("Create 取引を確認した件数:", checked)
    # 2) GeckoTerminal のプール一覧と bonding curve
    for name, rows, want in (("pumpswap top", gt_top_pools("pumpswap", 1), True), ("pump-fun new", gt_new_pools("pump-fun", 2), False)):
        mints = [meme_mint(r["base"], r["quote"]) for r in rows[:20]]
        cv = read_bonding_curves(mints)
        print(name, "件数", len(rows), "先頭", rows[:2])
        print(name, "bonding curve あり", len(cv), "/", len(mints), "complete", sum(1 for v in cv.values() if v["complete"]),
              "creator例", [v["creator"][:8] for v in list(cv.values())[:3]], "data長", sorted({v["len"] for v in cv.values()}))
        if not want:
            # 3) creator の読み方の照合: 新しい銘柄の最初の取引の手数料払い主と比べ、その取引が create に分類されるかも見る
            n = 0
            for m in mints:
                if m not in cv or n >= 4:
                    continue
                ss = dw.get_sigs(m, limit=1000)
                if not ss or len(ss) >= 1000:
                    continue
                first = ss[-1]
                tx = dw.get_tx(first["signature"])
                if not tx:
                    continue
                payer = dw._keys(tx)[0]
                ev = dw.classify(tx, payer)
                print("照合", m[:8], "creator", cv[m]["creator"][:8], "最初の取引の払い主", payer[:8],
                      "一致" if payer == cv[m]["creator"] else "不一致", "分類", ev and ev.get("kind"), ev and (ev.get("mint") == m),
                      "logs有", bool(tx["meta"].get("logMessages")), "version", tx.get("version"))
                n += 1


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("select")
    ps.add_argument("--pages", type=int, default=10)
    ps.add_argument("--force-write-active", action="store_true", help="今日の群があっても ACTIVE と wallets.json を作り直す")
    sub.add_parser("probe")
    args = ap.parse_args()
    {"select": cmd_select, "probe": cmd_probe}[args.cmd](args)


if __name__ == "__main__":
    main()
