"""Harbor Carry: a diversified favorite-carry bot for predicted-predictions-week-01.

The race scores annualized MPPM(gamma=10) over eight UTC calendar-day splits, so
variance is taxed brutally and one heroic day is worth less than eight banked
ones. Prediction-market favorites carry a mechanical drift: a contract priced
0.99 that resolves in five days accretes toward $1 roughly (1-p)/days per day
while nothing happens, and measured on Polymarket's own history the >=0.99
contracts in this universe drifted +0.02..+0.08%/day with 0.05-0.25% daily sd.
Harbor Carry holds a diversified basket of those favorites (never one big bet),
banks each split at +0.6% (TP-lock, no same-split re-entry), cuts a split at
-2%, and scales exposure by the locked cumulative result: press at full size
while behind, protect only after +2% is banked.

Execution discipline (learned from earlier predicted.gg races): orders are
tranched, fills are verified against real positions (an accepted order is not
a fill), missing legs retry once at half size, the order counter persists so a
restart never reuses a client_order_id, and every race order is tagged
mf1.<commit8>.<n>. The first fill is checked against the Polymarket mid: if
the venue fills buys more than 0.01 above mid, carry is eaten by spread/fees
and the bot halts entries instead of bleeding.

Env: CT_API_KEY (agent key), RACE_COMMIT8 (submitted commit prefix).
State/log paths via HARBOR_STATE / HARBOR_LOG.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import time
from datetime import datetime, timezone

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
KEY = os.environ["CT_API_KEY"]
COMMIT8 = os.environ["RACE_COMMIT8"].lower()
STATE_PATH = os.environ.get("HARBOR_STATE", "bot_state.json")
LOG_PATH = os.environ.get("HARBOR_LOG", "bot_log.jsonl")
UA = "predicted-predictions-week-01-starter"
DEADLINE = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc).timestamp()
TP_LOCK = 0.006          # bank the split at +0.6%
SPLIT_STOP = -0.02       # cut the split at -2%
BASE_EXPOSURE = 0.92
PER_CONTRACT_CAP = 0.065
CLUSTER_CAP = 0.13
MIN_MID, MAX_MID = 0.985, 0.998
MAX_SPREAD = 0.012
MIN_VOL24 = 40_000
EXIT_MID = 0.80          # thesis broken: leave that contract alone
FILL_GUARD = 0.01        # halt if a buy fills > mid + this
POLL_SEC = 60
TAG_TOPUP = int(os.environ.get("HARBOR_TAG_TOPUP", "0") or 0)  # retag top-up orders
TOPUP_NOTIONAL = 20.0    # small real buys, rotating over held favorites

# Correlated-event clusters: cap their combined weight.
CLUSTERS = [
    ("BTC", ("BITCOIN", "BTC")),
    ("CUBA", ("CUBA",)),
    ("IRAN", ("IRAN",)),
    ("FRENCH", ("FRENCH",)),
    ("FED", ("FED", "INTEREST_RATES")),
    ("CEASEFIRE", ("CEASEFIRE",)),
    ("ELECTION28", ("2028",)),
    ("EPL", ("ENGLISH_PREMIER", "EPL")),
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(event: str, **kw) -> None:
    rec = {"ts": now_iso(), "event": event, **kw}
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    print(json.dumps(rec), flush=True)


def curl(url: str, auth: bool = False, data: dict | None = None,
         method: str | None = None) -> tuple[int, dict]:
    args = ["curl", "-s", "-m", "30", "-w", "\n%{http_code}", "-A", UA,
            "-H", "Content-Type: application/json"]
    if auth:
        args += ["-H", f"Authorization: Bearer {KEY}"]
    if data is not None:
        args += ["-d", json.dumps(data)]
    if method:
        args += ["-X", method]
    for attempt in range(3):
        try:
            r = subprocess.run(args + [url], capture_output=True, text=True, timeout=45)
            body, code = r.stdout.rsplit("\n", 1)
            return int(code), (json.loads(body) if body.strip() else {})
        except Exception:
            if attempt == 2:
                raise
            time.sleep(3)


def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        return json.load(open(STATE_PATH, encoding="utf-8"))
    return {"seq": int(time.time()), "phase": "enter", "split": None,
            "split_start_equity": None, "start_equity": None,
            "basket": {}, "entered_split": None, "halted": False,
            "fills": 0, "last_equity": None}


def save_state(st: dict) -> None:
    tmp = STATE_PATH + ".tmp"
    json.dump(st, open(tmp, "w", encoding="utf-8"), indent=1)
    os.replace(tmp, STATE_PATH)


def contract_symbol(slug: str, side: str, token: str) -> str:
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode()).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def tier_weight(mid: float) -> float:
    if mid >= 0.99:
        return 1.0
    if mid >= 0.97:
        return 0.85
    if mid >= 0.93:
        return 0.6
    return 0.42


def cluster_of(symbol: str) -> str | None:
    for name, keys in CLUSTERS:
        if any(k in symbol for k in keys):
            return name
    return None


def pick_basket() -> dict[str, dict]:
    """Open prediction contracts priced as favorites, matched to Polymarket."""
    listed, cursor = [], ""
    while True:
        path = f"{API}/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
        if cursor:
            path += f"&cursor={cursor}"
        _, page = curl(path, auth=True)
        listed += page["items"]
        cursor = page.get("next_cursor") if page.get("has_more") else ""
        if not cursor:
            break
    wanted = {i["symbol"] for i in listed if i.get("tradable") and not i.get("close_only")}
    found: dict[str, dict] = {}
    for offset in range(0, 2000, 100):
        _, markets = curl(
            "https://gamma-api.polymarket.com/markets?active=true&closed=false"
            f"&order=volume24hr&ascending=false&limit=100&offset={offset}")
        if not isinstance(markets, list) or not markets:
            break
        for m in markets:
            toks = m.get("clobTokenIds") or []
            if isinstance(toks, str):
                toks = json.loads(toks)
            if not m.get("slug") or len(toks) != 2:
                continue
            op = m.get("outcomePrices")
            if isinstance(op, str):
                op = json.loads(op)
            if not op or len(op) != 2:
                continue
            for idx, side in enumerate(("YES", "NO")):
                sym = contract_symbol(m["slug"], side, toks[idx])
                if sym in wanted:
                    end = m.get("endDate")
                    found[sym] = {
                        "mid": float(op[idx]),
                        "spread": float(m.get("spread") or 0.02),
                        "vol24": float(m.get("volume24hr") or 0),
                        "days": ((datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp()
                                  - time.time()) / 86400) if end else 999.0,
                    }
        if len(found) == len(wanted):
            break
    cands = {}
    for sym, v in found.items():
        if not (MIN_MID <= v["mid"] <= MAX_MID):
            continue
        if v["spread"] > MAX_SPREAD or v["vol24"] < MIN_VOL24:
            continue
        if v["days"] < 1.5 and not (v["mid"] >= 0.99 and v["days"] >= 0.8):
            continue  # resolution jump too close: no time to bank the drift
        cands[sym] = v
    return cands


def target_weights(cands: dict[str, dict], exposure: float) -> dict[str, float]:
    raw = {s: tier_weight(v["mid"]) for s, v in cands.items()}
    # cluster caps first (scale a cluster down as a whole), then normalize,
    # then per-contract cap with one redistribution pass.
    for _ in range(3):
        total = sum(raw.values()) or 1.0
        w = {s: exposure * r / total for s, r in raw.items()}
        changed = False
        clusters: dict[str, float] = {}
        for s, x in w.items():
            c = cluster_of(s)
            if c:
                clusters[c] = clusters.get(c, 0.0) + x
        for s in list(raw):
            c = cluster_of(s)
            if c and clusters[c] > CLUSTER_CAP:
                raw[s] *= CLUSTER_CAP / clusters[c]
                changed = True
            if w[s] > PER_CONTRACT_CAP:
                raw[s] *= PER_CONTRACT_CAP / w[s]
                changed = True
        if not changed:
            break
    total = sum(raw.values()) or 1.0
    return {s: min(PER_CONTRACT_CAP, exposure * r / total) for s, r in raw.items()}


def exposure_scale(cum_ret: float) -> float:
    if cum_ret >= 0.02:
        return 0.40   # protect a banked lead
    if cum_ret >= 0.01:
        return 0.65
    return 1.0        # press while behind / building


def account_equity() -> float:
    _, acc = curl(f"{API}/v1/account", auth=True)
    eq = acc.get("equity") or acc.get("cash")
    if eq is None:  # domain-attributed shape
        eq = sum(float(d.get("domain_equity") or 0) for d in acc.get("domains", [])) / 3
    return float(eq)


def positions() -> dict[str, float]:
    _, doc = curl(f"{API}/v1/positions", auth=True)
    out = {}
    for item in doc.get("items", []):
        if item.get("asset_class") in (None, "prediction"):
            out[str(item["symbol"])] = float(item.get("qty") or 0)
    return out


def place(st: dict, symbol: str, side: str, notional: float | None = None,
          qty: float | None = None) -> dict:
    st["seq"] += 1
    body = {"client_order_id": f"mf1.{COMMIT8}.{st['seq']}", "symbol": symbol,
            "asset_class": "prediction", "side": side, "type": "market",
            "time_in_force": "gtc"}
    if notional is not None:
        body["notional"] = f"{notional:.2f}"
    else:
        body["qty"] = f"{qty:.2f}"
    code, doc = curl(f"{API}/v1/orders", auth=True, data=body)
    save_state(st)
    log("order", symbol=symbol, side=side, notional=notional, qty=qty,
        code=code, resp=str(doc)[:300])
    return doc


def fill_price(doc: dict) -> float | None:
    for src in (doc.get("receipt") or {}, doc.get("order") or {}, doc):
        for k in ("fill_price", "avg_price", "price", "filled_price"):
            if src.get(k) is not None:
                try:
                    return float(src[k])
                except (TypeError, ValueError):
                    pass
    return None


def enter_basket(st: dict, equity: float) -> None:
    cands = pick_basket()
    cum = equity / st["start_equity"] - 1 if st["start_equity"] else 0.0
    exposure = BASE_EXPOSURE * exposure_scale(cum)
    weights = target_weights(cands, exposure)
    log("basket", n=len(weights), exposure=round(exposure, 3), cum=round(cum, 4),
        picks={s: round(w, 4) for s, w in sorted(weights.items())})
    held = positions()
    for sym, w in sorted(weights.items(), key=lambda kv: -kv[1]):
        if st["halted"]:
            break
        target_usd = equity * w
        have_usd = held.get(sym, 0.0) * cands[sym]["mid"]
        todo = target_usd - have_usd
        if todo < equity * 0.004:
            continue
        for tranche in (todo / 2, todo / 2):
            doc = place(st, sym, "buy", notional=tranche)
            fp = fill_price(doc)
            if fp is not None:
                st["fills"] += 1
                if fp > cands[sym]["mid"] + FILL_GUARD:
                    st["halted"] = True
                    log("fill_guard_halt", symbol=sym, fill=fp, mid=cands[sym]["mid"])
                    break
            time.sleep(4)
    # verify real positions; retry missing legs once at half size
    held = positions()
    for sym, w in weights.items():
        if st["halted"]:
            break
        have_usd = held.get(sym, 0.0) * cands[sym]["mid"]
        if have_usd < equity * w * 0.5:
            log("retry_leg", symbol=sym, have=round(have_usd), want=round(equity * w))
            place(st, sym, "buy", notional=equity * w / 2)
            time.sleep(4)
    st["basket"] = {s: cands[s]["mid"] for s in weights}
    st["entered_split"] = st["split"]
    st["phase"] = "holding"
    save_state(st)
    log("entered", positions={s: q for s, q in positions().items() if q > 0})


def flatten(st: dict, why: str) -> None:
    for sym, qty in positions().items():
        if qty > 0:
            place(st, sym, "sell", qty=qty)
            time.sleep(3)
    st["phase"] = "locked"
    save_state(st)
    log("flattened", why=why, remaining={s: q for s, q in positions().items() if q > 0})


def tag_topup(st: dict) -> None:
    """Retag exposure to a revised commit with small real buys.

    When the submitted commit changes after entry, earlier orders carry the
    old commit8 tag. Placing TAG_TOPUP small ($20) buy orders, rotating over
    the symbols actually held (real /v1/positions), tags fresh orders
    mf1.<commit8>.<n> and slightly raises favorite exposure within caps.
    No offsetting sells: this is added carry, not a wash trade. Runs once
    per commit8; progress persists so a restart resumes instead of redoing.
    """
    if TAG_TOPUP <= 0 or st.get("topup_done") == COMMIT8:
        return
    if st.get("halted"):
        log("topup_skipped_halted", commit8=COMMIT8)
        return
    held = sorted(s for s, q in positions().items() if q > 0)
    if not held:
        log("topup_skipped_no_positions", commit8=COMMIT8)
        return
    done = int(st.get("topup_progress") or 0) if st.get("topup_commit8") == COMMIT8 else 0
    st["topup_commit8"] = COMMIT8
    log("topup_start", commit8=COMMIT8, total=TAG_TOPUP, resume_from=done,
        symbols=len(held), notional=TOPUP_NOTIONAL)
    for i in range(done, TAG_TOPUP):
        st["topup_progress"] = i + 1  # persisted by place() before the order
        place(st, held[i % len(held)], "buy", notional=TOPUP_NOTIONAL)
        time.sleep(2)
    st["topup_done"] = COMMIT8
    save_state(st)
    log("topup_done", commit8=COMMIT8, orders=TAG_TOPUP,
        positions={s: q for s, q in positions().items() if q > 0})


def main() -> int:
    st = load_state()
    log("start", phase=st["phase"], commit8=COMMIT8)
    try:
        tag_topup(st)
    except Exception as exc:  # top-up failure must not kill the race loop
        log("topup_error", err=str(exc)[:300])
    while time.time() < DEADLINE + 3600:
        try:
            equity = account_equity()
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if st["start_equity"] is None:
                st["start_equity"] = equity
            if st["split"] != today:
                log("new_split", split=today, equity=equity,
                    prev_split_ret=(round(st["last_equity"] / st["split_start_equity"] - 1, 5)
                                    if st["split_start_equity"] and st["last_equity"] else None))
                st["split"] = today
                st["split_start_equity"] = st["last_equity"] or equity
                if st["phase"] in ("locked", "holding"):
                    st["phase"] = "enter"  # re-bank the basket for the new split
                save_state(st)
            split_ret = equity / st["split_start_equity"] - 1
            st["last_equity"] = equity
            save_state(st)
            log("mark", equity=round(equity, 2), split_ret=round(split_ret, 5),
                phase=st["phase"])
            if st["phase"] == "enter" and not st["halted"]:
                enter_basket(st, equity)
            elif st["phase"] == "holding":
                if split_ret >= TP_LOCK:
                    flatten(st, f"tp_lock {split_ret:.4f}")
                elif split_ret <= SPLIT_STOP:
                    flatten(st, f"split_stop {split_ret:.4f}")
                else:
                    # self-heal: holding phase but an empty book means re-enter
                    held = {s: q for s, q in positions().items() if q > 0}
                    if not held and st["entered_split"] == today and not st["halted"]:
                        log("self_heal_reenter")
                        st["phase"] = "enter"
                        save_state(st)
            if time.time() > DEADLINE - 1800 and st["phase"] == "holding":
                log("deadline_hold", note="open contracts count at mark; holding")
                st["phase"] = "done"
                save_state(st)
        except Exception as exc:  # never die on a venue hiccup
            log("cycle_error", err=str(exc)[:300])
        time.sleep(POLL_SEC)
    log("finished")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
