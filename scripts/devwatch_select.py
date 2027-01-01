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
import hashlib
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
        "source": "GeckoTerminal solana / dex=pumpswap のプールを新しい順に",
        "lookback_days": 7,
        "require": "基軸でない側の銘柄が pump.fun 製（bonding curve があり complete=true）",
        "dev": "bonding curve の creator",
        "n_max": 150,
        "order": "卒業（プール作成）が新しい順、同じdevは1回だけ",
    },
    "baseline": {
        "source": "GeckoTerminal solana / dex=pump-fun のプール（bonding curve 中の銘柄）を新しい順に",
        "require": "bonding curve があり complete=false（選んだ時点で未卒業）",
        "dev": "bonding curve の creator",
        "n": 150,
        "exclude": "graduated に選んだdev",
        "sampling": "一様な無作為抽出",
        "seed": None,  # 選ぶ日の YYYYMMDD を入れる
    },
}

# ---------------------------------------------------------------- base58 と PDA

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def b58decode(s):
    n = 0
    for c in s:
        n = n * 58 + B58.index(c)
    raw = n.to_bytes((n.bit_length() + 7) // 8, "big") if n else b""
    pad = len(s) - len(s.lstrip("1"))
    return b"\x00" * pad + raw


def b58encode(b):
    n = int.from_bytes(b, "big")
    out = ""
    while n:
        n, r = divmod(n, 58)
        out = B58[r] + out
    pad = len(b) - len(b.lstrip(b"\x00"))
    return "1" * pad + out


_P = 2 ** 255 - 19
_D = (-121665 * pow(121666, _P - 2, _P)) % _P


def _on_curve(b32):
    """32バイトが ed25519 の点として展開できるか（Solana の PDA はできないものを選ぶ）。"""
    y = int.from_bytes(b32, "little") & ((1 << 255) - 1)
    y %= _P
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    if u == 0:
        return True
    x2 = u * pow(v, _P - 2, _P) % _P
    return pow(x2, (_P - 1) // 2, _P) == 1


def find_pda(seeds, program_id):
    pid = b58decode(program_id)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + pid + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h), bump
    raise ValueError("no PDA")


def bonding_curve_address(mint):
    return find_pda([b"bonding-curve", b58decode(mint)], PUMP)[0]


def read_bonding_curves(mints):
    """mint -> {"curve", "complete", "creator"}。アカウントが無い・pump.fun のものでなければ入れない。"""
    out = {}
    curves = {m: bonding_curve_address(m) for m in mints}
    items = list(curves.items())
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
            out[mint] = {"curve": curve, "complete": bool(data[48]), "creator": b58encode(data[49:81])}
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


def gt_pools(dex, since_ts, max_pages):
    """dex のプールを新しい順に since_ts まで。(pool_address, base_mint, quote_mint, created_ts) のリスト。"""
    out = []
    for page in range(1, max_pages + 1):
        js = gt(f"/networks/solana/dexes/{dex}/pools?sort=pool_created_at_desc&page={page}")
        data = js.get("data") or []
        if not data:
            break
        oldest = None
        for p in data:
            a = p.get("attributes") or {}
            rel = p.get("relationships") or {}
            base = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
            quote = ((rel.get("quote_token") or {}).get("data") or {}).get("id", "")
            created = a.get("pool_created_at")
            ts = int(dt.datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp()) if created else None
            out.append((a.get("address"), base.replace("solana_", ""), quote.replace("solana_", ""), ts))
            if ts:
                oldest = ts if oldest is None else min(oldest, ts)
        if oldest is not None and oldest < since_ts:
            break
    return [p for p in out if p[3] is None or p[3] >= since_ts]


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
    since = now - c["lookback_days"] * 86400
    grad_pools = gt_pools("pumpswap", since, args.pages)
    print(f"pumpswap プール {len(grad_pools)} 件")
    grad_mints = []
    for pool, base, quote, ts in grad_pools:
        m = meme_mint(base, quote)
        if m and m not in [x[0] for x in grad_mints]:
            grad_mints.append((m, pool, ts))
    curves = read_bonding_curves([m for m, _, _ in grad_mints])
    skilled, seen = [], set()
    for m, pool, ts in grad_mints:  # 新しい順
        info = curves.get(m)
        if not info or not info["complete"]:
            continue
        dev = info["creator"]
        if dev in seen:
            continue
        seen.add(dev)
        skilled.append({"address": dev, "group": "graduated", "mint": m, "pool": pool, "graduated_at": dw.iso(ts)})
        if len(skilled) >= c["n_max"]:
            break
    print(f"卒業銘柄のdev {len(skilled)} 件（pump.fun 製でないもの・重複を除いた後）")

    b = CRITERIA["baseline"]
    base_pools = gt_pools("pump-fun", now - 86400, args.pages)
    print(f"pump-fun プール {len(base_pools)} 件")
    base_mints = list(dict.fromkeys(meme_mint(bb, q) for _, bb, q, _ in base_pools))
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
    # 2) GeckoTerminal の dex 名とプール一覧
    js = gt("/networks/solana/dexes?page=1")
    ids = [d["id"] for d in js.get("data") or []]
    print("dex ids (1ページ目):", [i for i in ids if "pump" in i] or ids[:30])
    now = int(time.time())
    for dex in ("pumpswap", "pump-fun"):
        try:
            pools = gt_pools(dex, now - 3 * 86400, 1)
        except Exception as e:
            print(dex, "失敗:", e)
            continue
        print(dex, "件数", len(pools), "先頭", pools[:3])
        mints = [meme_mint(b, q) for _, b, q, _ in pools[:10]]
        cv = read_bonding_curves(mints)
        print(dex, "bonding curve あり", len(cv), "/", len(mints), "complete", sum(1 for v in cv.values() if v["complete"]))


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
