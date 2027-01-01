"""ミームコインの dev ウォレットの取引を記録し、その後の値動きを後から測る（Solana）。

読むだけで、認証・発注・ウォレットへの操作はしない。通知もしない（まず記録して測る段階）。
使うのは Solana の公開 RPC（既定 https://api.mainnet-beta.solana.com）だけで、
環境変数 SOLANA_RPC_URL があればそちらを使う（Helius などに切り替えるとき用）。

考え方:
- 測るのはブロック時刻を基準にした値動きなので、記録が15分遅れても結果は変わらない。
- 監視するウォレットは data/devwatch/wallets.json に、登録した時刻（added_at）と一緒に固定する。
  測定に使うのは added_at より後の取引だけ（後から成績の良いdevを選び直すと結果が良く見えるだけになるため）。
- 値段はそのトークンの売買（取引の手数料払い主の SOL とトークンの増減）から SOL 建てで出す。

使い方:
  python scripts/devwatch.py record            # 登録ウォレットの新しい取引を events.jsonl に足す
  python scripts/devwatch.py measure           # 70分以上たった出来事の値動きを measured.jsonl に足す
  python scripts/devwatch.py probe [--n 20]    # 動作確認: pump.fun の直近の取引を読んで分類と値段を表示（保存しない）
"""
import argparse
import hashlib
import datetime as dt
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.request

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "devwatch")
WALLETS = os.path.join(ROOT, "wallets.json")
STATE = os.path.join(ROOT, "state.json")
EVENTS = os.path.join(ROOT, "events.jsonl")
MEASURED = os.path.join(ROOT, "measured.jsonl")

RPC_URL = os.environ.get("SOLANA_RPC_URL") or "https://api.mainnet-beta.solana.com"
UA = "btc-oi-recorder devwatch (public data reader)"

WSOL = "So11111111111111111111111111111111111111112"
PROGRAMS = {  # 表示用のラベル。分類は残高の増減で行うので、ここが外れても記録は壊れない
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P": "pumpfun",
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA": "pumpswap",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8": "raydium_amm",
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C": "raydium_cpmm",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4": "jupiter",
}
PUMPFUN = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"

# 測り方（変えるときは measure_version を上げ、古い結果は残す）
MEASURE = {
    "measure_version": 2,
    "entry_delays_s": [5, 15, 30, 60, 120],   # devの取引から、人が入れたと仮定する遅れ
    "horizons_s": [60, 300, 900, 3600],        # 入ってから何秒後の値段と比べるか
    "pre_s": 60,                               # 出来事の前の基準値段（devの取引の60秒前）
    "wait_s": 70 * 60,                         # この時間がたってから測る
    "price_samples": 3,
    "max_lag_s": 20,
    "dense_sigs_per_min": 30,                  # 署名がこれより多い銘柄はブロックを直接読む（1件ずつ読むと遅すぎるため）                           # 狙った時刻からこれ以上後の取引しかなければ、その時点の値段は空にする                        # 各時点で近い取引を何件読んで中央値にするか
    "sig_list_pages": 5,                       # 署名一覧をこのページ数（1ページ1000件）で読み切れなければブロックを直接読む
    "kinds": ["create", "sell", "buy", "token_out"],
}
SKIP_KINDS = {"token_in"}  # 他人から一方的に送られてくるトークン（宣伝・ゴミ送り）が多く、devの意思ではないので残さない
MIN_SOL_MOVE = 1.0  # SOLだけの送金はこのSOL以上を「sol_out / sol_in」として残す（次の発行の資金づくりの目印）


# ---------------------------------------------------------------- RPC

_last_call = [0.0]
DEADLINE = [None]  # これを過ぎたら RPC を呼ばずに止める（測定が長引いてジョブごと打ち切られないように）


class OutOfTime(Exception):
    pass
_rate_lock = threading.Lock()
MIN_INTERVAL = float(os.environ.get("DEVWATCH_MIN_INTERVAL", "0.3"))  # 公開RPCは1IPあたり10秒100回まで。少し余裕を残す


def _pace():
    with _rate_lock:
        wait = MIN_INTERVAL - (time.time() - _last_call[0])
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def rpc(method, params, tries=6):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    delay = 2.0
    for i in range(tries):
        if DEADLINE[0] and time.time() > DEADLINE[0]:
            raise OutOfTime()
        _pace()  # 公開RPCの回数制限に当たらないよう間を空ける（複数スレッドで共有）
        req = urllib.request.Request(RPC_URL, data=body, headers={"content-type": "application/json", "user-agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if i < tries - 1:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            raise
        if "error" in out:
            code = out["error"].get("code")
            if code in (-32429, -32005, 429) and i < tries - 1:
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            raise RuntimeError(f"{method}: {out['error']}")
        return out.get("result")
    raise RuntimeError(f"{method}: retries exhausted")


def get_sigs(address, before=None, until=None, limit=1000):
    opts = {"limit": limit, "commitment": "confirmed"}
    if before:
        opts["before"] = before
    if until:
        opts["until"] = until
    return rpc("getSignaturesForAddress", [address, opts]) or []


def get_tx(sig):
    return rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])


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
    return find_pda([b"bonding-curve", b58decode(mint)], PUMPFUN)[0]



# ---------------------------------------------------------------- 取引の読み方

def _keys(tx):
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def _programs(tx):
    found = set()
    msg = tx["transaction"]["message"]
    inner = (tx.get("meta") or {}).get("innerInstructions") or []
    ixs = list(msg.get("instructions") or [])
    for grp in inner:
        ixs += grp.get("instructions") or []
    for ix in ixs:
        pid = ix.get("programId")
        if pid in PROGRAMS:
            found.add(PROGRAMS[pid])
    return sorted(found)


def deltas(tx, owner):
    """owner の SOL（WSOLを含む、手数料は足し戻す）とトークンの増減。トークンは mint -> (raw増減, decimals)。"""
    meta = tx["meta"]
    keys = _keys(tx)
    sol = 0.0
    if owner in keys:
        i = keys.index(owner)
        sol = (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9
        if i == 0:
            sol += meta.get("fee", 0) / 1e9
    tok = {}
    for side, sign in (("preTokenBalances", -1), ("postTokenBalances", 1)):
        for b in meta.get(side) or []:
            if b.get("owner") != owner:
                continue
            mint = b["mint"]
            amt = int(b["uiTokenAmount"]["amount"])
            dec = b["uiTokenAmount"].get("decimals", 0)
            raw, _ = tok.get(mint, (0, dec))
            tok[mint] = (raw + sign * amt, dec)
    if WSOL in tok:
        raw, dec = tok.pop(WSOL)
        sol += raw / 10 ** dec
    tok = {m: v for m, v in tok.items() if v[0] != 0}
    return sol, tok


def _looks_like_create(tx, keys):
    """ログが無い取引でも発行を見分ける: 取引前には誰も持っていなかった mint が、その mint の bonding curve と一緒に出てくる。"""
    meta = tx["meta"]
    pre = {b["mint"] for b in meta.get("preTokenBalances") or []}
    for b in meta.get("postTokenBalances") or []:
        m = b["mint"]
        if m != WSOL and m not in pre and m in keys:
            try:
                if bonding_curve_address(m) in keys:
                    return True
            except Exception:
                pass
    return False


def classify(tx, wallet):
    """1つの取引を wallet の目線で分類する。残らないもの（小さいSOLの出入りなど）は None。"""
    if tx is None or tx.get("meta") is None or tx["meta"].get("err") is not None:
        return None
    logs = tx["meta"].get("logMessages") or []
    keys = _keys(tx)
    progs = _programs(tx)
    sol, tok = deltas(tx, wallet)
    base = {
        "t": tx.get("blockTime"),
        "slot": tx.get("slot"),
        "sig": tx["transaction"]["signatures"][0],
        "wallet": wallet,
        "programs": progs,
        "sol_delta": round(sol, 9),
    }
    # 発行の手数料を別のウォレットが払う（creator だけ指定する）発行もあるので、wallet が取引に含まれていればよい
    is_create = PUMPFUN in keys and wallet in keys and (
        any(("Instruction: Create" in l) for l in logs) or _looks_like_create(tx, keys))
    if is_create:
        mint = None
        pre = {b["mint"] for b in tx["meta"].get("preTokenBalances") or []}
        for b in tx["meta"].get("postTokenBalances") or []:
            if b["mint"] != WSOL and b["mint"] not in pre:
                mint = b["mint"]
                break
        if mint is None and tok:
            mint = max(tok, key=lambda m: tok[m][0])
        raw, dec = tok.get(mint, (0, 0))
        return {**base, "kind": "create", "mint": mint, "token_delta": raw / 10 ** dec if dec else raw}
    if tok:
        # 一番大きく動いたトークンを主役にする（ルート途中の細かい増減は無視）
        mint = max(tok, key=lambda m: abs(tok[m][0]) / 10 ** tok[m][1])
        raw, dec = tok[mint]
        amount = raw / 10 ** dec
        if amount < 0 and sol > 0:
            kind = "sell"
        elif amount > 0 and sol < 0:
            kind = "buy"
        elif amount < 0:
            kind = "token_out"
        else:
            kind = "token_in"
        out = {**base, "kind": kind, "mint": mint, "token_delta": amount}
        if kind in ("sell", "buy") and amount:
            out["price_sol"] = abs(sol) / abs(amount)
        return out
    if abs(sol) >= MIN_SOL_MOVE:
        return {**base, "kind": "sol_out" if sol < 0 else "sol_in", "mint": None, "token_delta": 0}
    return None


def _owner_price(tx, owner, mint):
    sol, tok = deltas(tx, owner)
    if mint not in tok or sol == 0 or len(tok) != 1:
        return None  # 他のトークンも動いた持ち主（ルートの途中など）はSOLの増減がこの銘柄だけのものと言えないので使わない
    raw, dec = tok[mint]
    amount = raw / 10 ** dec
    if amount == 0 or (amount > 0) == (sol > 0):  # 両方増える・両方減るのは売買ではない
        return None
    return abs(sol) / abs(amount)


def trade_price(tx, mint):
    """その取引で mint が SOL と交換されていれば、SOL建ての1トークンの値段。
    手数料払い主を先に見て、だめなら mint の残高が動いた持ち主を順に見る
    （売買した人とプール側のどちらで測っても、手数料を除けば同じ値段になる）。"""
    if tx is None or tx.get("meta") is None or tx["meta"].get("err") is not None:
        return None
    keys = _keys(tx)
    p = _owner_price(tx, keys[0], mint)
    if p:
        return p
    owners = []
    for b in (tx["meta"].get("postTokenBalances") or []) + (tx["meta"].get("preTokenBalances") or []):
        if b.get("mint") == mint and b.get("owner") and b["owner"] not in owners:
            owners.append(b["owner"])
    prices = [q for q in (_owner_price(tx, o, mint) for o in owners) if q]
    if not prices:
        return None
    prices.sort()
    return prices[len(prices) // 2]


# ---------------------------------------------------------------- 保存

def load_json(path, default):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def append_jsonl(path, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def read_jsonl(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(l) for l in f if l.strip()]


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


# ---------------------------------------------------------------- record

def cmd_record(args):
    wl = load_json(WALLETS, {"wallets": []})
    wallets = [w for w in wl.get("wallets", []) if w.get("active", True)]
    if not wallets:
        print("wallets.json に監視するウォレットがまだありません。何もしません。")
        return
    state = load_json(STATE, {"last_sig": {}})
    # 前回途中で止まったところから順に回す（全員を毎回読み切れなくても、偏りなく進む）
    start = state.get("next_index", 0) % len(wallets)
    order = wallets[start:] + wallets[:start]
    deadline = time.time() + args.minutes * 60
    DEADLINE[0] = deadline + 90  # 1人の読み取りが長引いても、ここで必ず止まる
    n_rows = n_done = 0
    for j, w in enumerate(order):
        if time.time() > deadline:
            state["next_index"] = (start + j) % len(wallets)
            break
        addr = w["address"]
        added = dt.datetime.fromisoformat(w["added_at"].replace("Z", "+00:00")).timestamp()
        last = state["last_sig"].get(addr)
        if addr in state.get("excluded", {}):
            continue
        new = []
        try:
            # 前回の続きから新しい方へ1ページだけ（1000件）。それで足りないほど取引するウォレットはbot扱いで外す
            page = get_sigs(addr, until=last)
            for sg in page:
                if sg.get("blockTime") and sg["blockTime"] < added:
                    break
                new.append(sg)
            if len(page) >= 1000 and len(new) >= 1000:
                state.setdefault("excluded", {})[addr] = {"at": iso(int(time.time())), "reason": "15分ほどで1000件超の取引（botの回転とみなす）",
                                                          "group": w.get("group"), "label": w.get("label")}
                print(f"{w.get('label') or addr[:6]}: 取引が多すぎるので記録から外す")
                save_json(STATE, state)
                continue
            new.reverse()  # 古い順に読む
            batch = new[: args.per_wallet]
            ok = [sg["signature"] for sg in batch if sg.get("err") is None]
            with ThreadPoolExecutor(max_workers=2) as ex:
                txs = dict(zip(ok, ex.map(get_tx, ok)))
            rows = []
            for sg in batch:
                tx = txs.get(sg["signature"])
                ev = classify(tx, addr) if tx else None
                if ev and ev["kind"] not in SKIP_KINDS:
                    ev.update({"label": w.get("label"), "group": w.get("group"), "t_iso": iso(ev["t"]),
                               "recorded_at": iso(int(time.time()))})
                    rows.append(ev)
            if batch:
                state["last_sig"][addr] = batch[-1]["signature"]  # 読んだところまで進める（残りは次の回）
            append_jsonl(EVENTS, rows)
            n_rows += len(rows)
            if len(new) > args.per_wallet:
                print(f"{w.get('label') or addr[:6]}: 新しい署名 {len(new)} 件のうち {args.per_wallet} 件まで読んだ（残りは次回）")
        except Exception as e:  # 1人の失敗で他を止めない
            print(f"{addr[:8]} 失敗: {e}", file=sys.stderr)
        save_json(STATE, state)
        n_done += 1
    else:
        state["next_index"] = 0
    save_json(STATE, state)
    print(f"{n_done}/{len(wallets)} 人を読み、events.jsonl に {n_rows} 件を追加")


# ---------------------------------------------------------------- measure

def mint_sigs_between(mint, t_from, t_to, max_pages):
    """mint が関わる署名のうち t_from〜t_to のもの（ブロック時刻つき、新しい順に読み古い順で返す）。"""
    out, before, complete = [], None, False
    for _ in range(max_pages):
        page = get_sigs(mint, before=before)
        if not page:
            complete = True
            break
        for s in page:
            bt = s.get("blockTime")
            if bt is None:
                continue
            if bt < t_from:
                complete = True
                break
            if bt <= t_to and s.get("err") is None:
                out.append(s)
        if complete or len(page) < 1000:
            complete = True
            break
        before = page[-1]["signature"]
    out.sort(key=lambda s: (s["blockTime"], s.get("slot", 0)))
    return out, complete


def price_at(sigs, mint, t, n, cache, max_lag):
    """時刻 t 以降 max_lag 秒以内の売買 n 件の中央値。無ければ t より前の最後の売買（売買が止まった銘柄はその値段のまま）。"""
    def read(sg):
        sig = sg["signature"]
        if sig not in cache:
            cache[sig] = trade_price(get_tx(sig), mint)
        return cache[sig]

    prices, used_t = [], None
    for sg in [x for x in sigs if t <= x["blockTime"] <= t + max_lag][: n * 15]:  # 何もしないbotの取引が多いので多めに候補を読む
        p = read(sg)
        if p:
            prices.append(p)
            used_t = used_t or sg["blockTime"]
        if len(prices) >= n:
            break
    if prices:
        prices.sort()
        return prices[len(prices) // 2], used_t
    for sg in reversed([x for x in sigs if x["blockTime"] < t][-n * 15:]):
        p = read(sg)
        if p:
            return p, sg["blockTime"]  # lag はマイナスになる
    return None, None


def _block_trade_prices(block, mint):
    """getBlock(transactionDetails=accounts) の中から mint を SOL で売買した取引の値段を全部拾う。"""
    out = []
    for t in (block or {}).get("transactions") or []:
        meta = t.get("meta")
        if not meta or meta.get("err") is not None:
            continue
        keys = t["transaction"].get("accountKeys") or []
        if not keys or not any(b.get("mint") == mint for b in (meta.get("postTokenBalances") or [])):
            continue
        tx = {"meta": meta, "transaction": {"message": {"accountKeys": keys}}}
        p = trade_price(tx, mint)
        if p:
            out.append(p)
    return out


def price_at_blocks(mint, t, ref_slot, ref_t, n, max_blocks=12):
    """時刻 t 付近のブロックを直接読んで値段を拾う（売買の多い銘柄向け。署名一覧を全部たどらずに済む）。"""
    slot = ref_slot + int(round((t - ref_t) / 0.4))
    bt = rpc("getBlockTime", [slot]) if slot > 0 else None
    if bt is not None and abs(bt - t) > 2:  # スロットの間隔のずれを1回だけ補正する
        slot += int(round((t - bt) / 0.4))
    prices, used_t = [], None
    for i in range(max_blocks):
        t_call = time.time()
        try:
            blk = rpc("getBlock", [slot + i, {"encoding": "jsonParsed", "transactionDetails": "accounts",
                                              "maxSupportedTransactionVersion": 1, "rewards": False, "commitment": "confirmed"}])
        except RuntimeError as e:  # 飛ばされたスロットなど
            if "skipped" in str(e).lower() or "-32007" in str(e) or "-32009" in str(e):
                continue
            raise
        ps = _block_trade_prices(blk, mint)
        if os.environ.get("DEVWATCH_DEBUG"):
            print(f"  block {slot + i}: {time.time() - t_call:.1f}s txs={len((blk or {}).get('transactions') or [])} trades={len(ps)}", flush=True)
        if ps:
            prices += ps
            used_t = used_t or blk.get("blockTime")
        if len(prices) >= n:
            break
    if not prices:
        return None, None
    prices.sort()
    return prices[len(prices) // 2], used_t


def measure_one(ev):
    t0 = ev["t"]
    m = MEASURE
    t_end = t0 + max(m["entry_delays_s"]) + max(m["horizons_s"]) + 30
    offsets = {-m["pre_s"], 0}
    for d in m["entry_delays_s"]:
        offsets.add(d)
        for h in m["horizons_s"]:
            offsets.add(d + h)
    # 売買の少ない銘柄は署名一覧から、多い銘柄（一覧を読み切れない）はブロックを直接読む
    sigs, complete = mint_sigs_between(ev["mint"], t0 - m["pre_s"] - 120, t_end, m["sig_list_pages"])
    span_min = max(1.0, (t_end - (t0 - m["pre_s"] - 120)) / 60)
    dense = (not complete) or len(sigs) / span_min > m["dense_sigs_per_min"]
    method = ev.get("_force_method") or ("blocks" if dense else "sig_list")
    ref_slot, ref_t = ev.get("slot"), t0
    if method == "blocks" and not ref_slot:
        ref_slot = rpc("getSlot", [{"commitment": "confirmed"}])
        ref_t = int(time.time())
    cache = {}
    points = {}
    for off in sorted(offsets):
        if method == "sig_list":
            p, used = price_at(sigs, ev["mint"], t0 + off, m["price_samples"], cache, m["max_lag_s"])
        else:
            p, used = price_at_blocks(ev["mint"], t0 + off, ref_slot, ref_t, m["price_samples"])
        lag = (used - (t0 + off)) if used else None
        if lag is not None and lag > m["max_lag_s"]:
            p = None  # 狙った時刻から離れすぎた値段は使わない
        points[str(off)] = {"p": p, "lag_s": lag}
    ret = {}
    for d in m["entry_delays_s"]:
        pe = points[str(d)]["p"]
        for h in m["horizons_s"]:
            px = points[str(d + h)]["p"]
            ret[f"d{d}_h{h}"] = round((px / pe - 1) * 100, 3) if pe and px else None
    return {
        "event_sig": ev["sig"],
        "wallet": ev["wallet"],
        "label": ev.get("label"),
        "kind": ev["kind"],
        "mint": ev["mint"],
        "t": t0,
        "t_iso": iso(t0),
        "measure_version": m["measure_version"],
        "measured_at": iso(int(time.time())),
        "price_method": method,
        "n_sigs_in_window": len(sigs) if complete else None,
        "tx_read": len(cache),
        "points": points,
        "ret_pct": ret,  # 手数料・滑りは引いていない（集計のときに引く）
    }


def cmd_measure(args):
    done = {r["event_sig"] for r in read_jsonl(MEASURED) if r.get("measure_version") == MEASURE["measure_version"]}
    now = time.time()
    todo = [e for e in read_jsonl(EVENTS)
            if e.get("kind") in MEASURE["kinds"] and e.get("mint") and e["sig"] not in done
            and e.get("t") and now - e["t"] >= MEASURE["wait_s"]]
    prio = {"create": 0, "sell": 1, "token_out": 2, "buy": 3}
    todo.sort(key=lambda e: (prio.get(e["kind"], 9), e["t"]))  # 発行と売りを先に測る
    todo = todo[: args.max]
    n_ok = 0
    DEADLINE[0] = time.time() + args.minutes * 60
    for ev in todo:
        try:
            append_jsonl(MEASURED, [measure_one(ev)])  # 1件ずつ保存（途中で止まっても測った分は残る）
            n_ok += 1
        except OutOfTime:
            print("時間切れ。途中の1件は次回に測り直す")
            break
        except Exception as e:  # 1件の失敗で他を止めない。次の回にまた試す
            print(f"measure失敗 {ev['sig'][:10]}: {e}", file=sys.stderr)
    print(f"measured.jsonl に {n_ok} 件を追加（待ち {len(todo) - n_ok} 件は次回）")


# ---------------------------------------------------------------- probe

def cmd_probe(args):
    print(f"RPC: {RPC_URL}")
    print("slot:", rpc("getSlot", []))
    sigs = get_sigs(PUMPFUN, limit=args.n)
    kinds = {}
    mints = set()
    for s in sigs:
        if s.get("err") is not None:
            continue
        tx = None
        try:
            tx = get_tx(s["signature"])
            if tx is None:
                continue
            payer = _keys(tx)[0]
        except Exception as e:
            print("読めなかった取引:", s["signature"][:12], e)
            if tx is not None and not kinds.get("_dumped"):
                kinds["_dumped"] = 1
                print("message keys:", list(tx.get("transaction", {}).get("message", {}).keys()), "version:", tx.get("version"))
            continue
        ev = classify(tx, payer)
        k = ev["kind"] if ev else None
        kinds[k] = kinds.get(k, 0) + 1
        for b in (tx.get("meta") or {}).get("postTokenBalances") or []:
            if b.get("mint", "").endswith("pump"):
                mints.add(b["mint"])
                if trade_price(tx, b["mint"]):
                    kinds["_trade_any_owner"] = kinds.get("_trade_any_owner", 0) + 1
                    break
        if ev is None and kinds[None] <= 3 and args.debug:
            meta = tx.get("meta") or {}
            keys = _keys(tx)
            owners = sorted({(b.get("owner") or "?")[:6] + ":" + b.get("mint", "?")[:6] for b in (meta.get("postTokenBalances") or [])})
            print("DEBUG version", tx.get("version"), "payer", payer[:6], "err", meta.get("err"),
                  "sol", round(deltas(tx, payer)[0], 6), "tok_owners", owners,
                  "logs", [l[:60] for l in (meta.get("logMessages") or []) if "Instruction:" in l][:6])
            print("DEBUG meta keys", sorted(meta.keys()), "msg keys", sorted(tx["transaction"]["message"].keys()),
                  "bal0", (meta.get("preBalances") or [None])[0], (meta.get("postBalances") or [None])[0], "nkeys", len(keys),
                  "nlogs", len(meta.get("logMessages") or []))
            pre = [(b.get("mint", "")[:6], b["uiTokenAmount"]["amount"]) for b in (meta.get("preTokenBalances") or []) if b.get("owner") == payer]
            post = [(b.get("mint", "")[:6], b["uiTokenAmount"]["amount"]) for b in (meta.get("postTokenBalances") or []) if b.get("owner") == payer]
            print("DEBUG payer tok pre", pre, "post", post)
        if ev:
            print(json.dumps({k2: ev.get(k2) for k2 in ("t_iso", "kind", "mint", "token_delta", "sol_delta", "price_sol", "programs")}
                             | {"t_iso": iso(ev["t"])}, ensure_ascii=False))
            if ev.get("mint"):
                mints.add(ev["mint"])
    print("分類の件数:", kinds)
    if args.measure:
        # 測定の動作確認: 読めた銘柄のうち署名が一番多いものを選び、その真ん中の時刻を仮の出来事にして短い間隔で値段を拾う
        global MEASURE
        MEASURE = {**MEASURE, "entry_delays_s": [5, 30], "horizons_s": [60, 180], "sig_list_pages": 2}
        best = None
        for mint in list(mints)[:12]:
            ss = [x for x in get_sigs(mint, limit=1000) if x.get("blockTime")]
            if len(ss) >= 20 and (best is None or len(ss) > len(best[1])):
                best = (mint, ss)
        if best is None:
            print("測定の動作確認に使える銘柄がありませんでした")
            return
        mint, ss = best
        m0 = MEASURE
        MEASURE = {**m0, "entry_delays_s": [2, 5], "horizons_s": [5, 15], "pre_s": 5}
        t_first = ss[-1]["blockTime"]
        mid = ss[len(ss) // 2]
        slot_mid = mid.get("slot")
        t0 = mid["blockTime"]
        for method in ("sig_list", "blocks"):
            fake = {"sig": "probe", "wallet": "probe", "kind": "buy", "mint": mint, "t": t0,
                    "slot": slot_mid, "_force_method": method}
            r = measure_one(fake)
            print(json.dumps({"mint": r["mint"], "sigs_seen": len(ss), "span_s": ss[0]["blockTime"] - t_first,
                              "method": r["price_method"], "tx_read": r["tx_read"],
                              "points": r["points"], "ret_pct": r["ret_pct"]}, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("record")
    pr.add_argument("--minutes", type=float, default=7, help="この分数を過ぎたら次のウォレットに進まない")
    pr.add_argument("--per-wallet", type=int, default=60, help="1人あたり1回で読む取引の上限")
    pm = sub.add_parser("measure")
    pm.add_argument("--max", type=int, default=20, help="1回で測る件数の上限")
    pm.add_argument("--minutes", type=float, default=18, help="この分数を過ぎたら次の件に進まない")
    pp = sub.add_parser("probe")
    pp.add_argument("--n", type=int, default=20)
    pp.add_argument("--measure", action="store_true")
    pp.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    {"record": cmd_record, "measure": cmd_measure, "probe": cmd_probe}[args.cmd](args)


if __name__ == "__main__":
    main()
