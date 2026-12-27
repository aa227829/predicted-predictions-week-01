"""Northstar Forecast -- predicted-predictions-week-01 trading bot.

Low-variance prediction-market bot for predicted.gg, driven by cron every
5 minutes (one cycle per run, no resident process). Strategy v0.5 in
strategy.md is the only strategy authority; this file implements it.

Price source (strategy v0.4, section 4.1): Polymarket public API (no key).
Primary is CLOB /price, two calls per token -- side=BUY returns the bid
(highest buy), side=SELL returns the ask (lowest sell); mid=(bid+ask)/2.
Measured 2026-12-27 12:10 CST, 12/12 calls 200: every token has
BUY < SELL (e.g. YES 0.001/0.002, NO 0.998/0.999). BUY-as-ask inverts
the book (crossed quotes, phantom 0.99 "arbitrage") -- do not swap them.
Single-token /book GET is ALIVE (200 with token_id=, verified 2026-12-27
12:32 CST) and is the verified backup price source (one call per token,
full book); /books POST batch is BANNED (timeouts even for 1 token);
data-api /book is retired (410). Gamma bestBid/bestAsk is the fallback. predicted.gg itself sends no market prices. Each cycle records
every leg's quote timestamp; if the spread across legs exceeds 60 s the
cycle's signal is void and only risk actions run.

Orders: limit only, mid +/- 0.005, GTC, asset_class "prediction".
Every order -- strategy, top-up, circuit-breaker, probe, manual -- goes
through the single place_order() function below, which stamps
client_order_id = mf1.<commit8>.<n> with n persisted in state.json.

Batching (strategy v1.0, section 5.2/5.3/6.3): each leg is built in
entry_batches (default 2, live v1.0: 5) equal batches of
leg_entry_batch_frac of equity (default leg_target/entry_batches), at
least batch_gap_min_sec apart, each batch re-checking the entry signal;
and each full exit is split into exit_batches (default 1, live v1.0: 5)
equal batches of the remaining qty, at least exit_batch_gap_min_sec
apart, locked in once the exit starts. A circuit-breaker flatten
(-2% day) and a deadline-critical close skip the exit batching and
sell the whole leg in one order. Entry/exit progress lives in
state.json ("entry_progress"/"exit_progress") so a restart never
re-buys or double-sells a batch. Total size and total fees are
unchanged by batching (fees are charged on notional, not per order).

Safety: this module never prints or reads an API key from a file in the
repo. The key comes from the environment (CT_API_KEY) at run time only.
Dry-run mode (--dry-run) simulates orders in memory and sends no POST to
predicted.gg at all; --probe only prints what it would probe.

Python 3.13 stdlib only. Run:  python3 bot.py --once [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

USER_AGENT = "northstar-forecast-predictions-week-01"
ASSET_CLASS = "prediction"
TIME_IN_FORCE = "gtc"
TAG_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.\d+$")
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
DAY_SEC = 86400
WINDOW_START = "2026-12-26T23:47:00Z"
WINDOW_END = "2027-01-02T23:47:00Z"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg: str) -> None:
    print(f"[{iso(utcnow())}] {msg}", flush=True)


def load_json_file(path: Path):
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def read_commit8(repo_dir: Path, config: dict) -> str:
    """commit8 from repo/commit8.txt; placeholder 00000000 until submitted.

    The placeholder is deliberate: no entry exists yet, so no real commit
    exists. README.md says to update commit8.txt right after the first
    submit, before the first live order. In dry-run the placeholder is
    accepted; live mode refuses to trade on the placeholder.
    """
    p = repo_dir / str(config.get("commit8_file", "commit8.txt"))
    if p.exists():
        val = p.read_text(encoding="utf-8").strip().lower()
        if COMMIT8_RE.match(val):
            return val
    return "00000000"


def default_state() -> dict:
    return {
        "prices": {},          # symbol -> [[ts_epoch, mid], ...] (<= 7 days)
        "tag_seq": 0,          # 0 = uninitialised; set to epoch seconds on first use
        "fills_count": 0,      # self-counted fills (1 per order with filled_qty>0)
        "positions": {},       # symbol -> {qty, entry_mid, entry_ts, side, theme, batch}
        "daily_pnl": {},       # YYYY-MM-DD -> pnl frac of equity
        "day_start_equity": None,
        "day_start_date": None,
        "halted_until": None,  # ISO ts; no new opens while now < halted_until
        "halt_reason": None,
        "circuit_halved_date": None,  # UTC date of the last -1% halve (sec 8.1, once/day)
        "halve_pending": {},  # sym -> {first_ts, limit_ts, market_tried, kind, ref_mid} (sec 5.1)
        "pending_clearance": [],  # legs whose halve failed; close these first (sec 5.1)
        "quote_ts": {},  # sym -> epoch of this cycle's quote (sec 4.1)
        "last_quote_span_sec": None,  # max-min quote timestamp span of the last cycle (sec 4.1, v0.5)
        "consecutive_losses": 0,
        "consecutive_rejects": 0,
        "price_fail_cycles": 0,
        "fallback_readings": {},  # symbol -> consecutive gamma-fallback readings
        "basis_log": [],       # {ts, symbol, quote_ts, spread, ref_mid, fill_price, basis, partial, simulated}
        "basis_violations": 0,
        "last_spreads": {},    # symbol -> this cycle's ask-bid spread (for the basis threshold)
        "picked": {"date": None, "core": [], "satellite": []},
        "picked_meta": {},     # symbol -> {expiry, theme, volume24h, spread}
        "topup_done": 0,
        "topup_done_2": 0,
        "topup_last_ts": None,
        "entry_progress": {},  # sym -> {batches_done, last_batch_ts, target_batches} (sec 5.2, v1.0)
        "exit_progress": {},  # sym -> {batches_done, total_batches, last_batch_ts, started_ts, kind} (sec 5.3, v1.0)
        "wind_down_done": {"half": False, "final": False, "satellite": False},
        "orders_today": [],    # {tag, commit8, symbol, side, qty, ts, status}
        "last_cycle_ts": None,
        "last_summary_date": None,
        "config_snapshot": {},
    }


class StateStore:
    """state.json lives OUTSIDE the repo (default per config); load/save."""

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            try:
                self.data = load_json_file(path)
            except Exception as exc:
                log(f"state.json unreadable ({exc}); rebuilding from defaults")
                self.data = default_state()
        else:
            self.data = default_state()
        # Fill any keys a newer/older state file is missing.
        for key, val in default_state().items():
            self.data.setdefault(key, val)

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


class CycleLock:
    """Prevents overlapping cron runs: exclusive create of <state>.lock.

    A stale lock (> 10 min old, a crashed run) is removed and re-taken;
    a fresh lock makes this process exit quietly with code 0.
    """

    def __init__(self, state_path: Path):
        self.lock_path = state_path.with_suffix(".lock")
        self.acquired = False

    def __enter__(self):
        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            self.acquired = True
            return self
        except FileExistsError:
            try:
                age = time.time() - self.lock_path.stat().st_mtime
            except OSError:
                age = 0.0
            if age > 600:
                log(f"stale lock ({age:.0f}s old), removing and re-taking")
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass
                return self.__enter__()
            log("another cycle holds the lock; exiting without trading")
            return self

    def __exit__(self, *exc):
        if self.acquired:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
        return False


def next_tag(state: dict, commit8: str) -> str:
    """Single tag source: n is monotonic and persisted before the order.

    First use initialises n to the epoch second (starter convention), so a
    restarted bot never reuses a client_order_id. Rejected orders consume
    their n (no recycling); gaps are allowed, reuse is not.
    """
    if not state.get("tag_seq"):
        state["tag_seq"] = int(time.time())
    state["tag_seq"] += 1
    tag = f"mf1.{commit8}.{state['tag_seq']}"
    assert TAG_RE.match(tag), f"bad tag generated: {tag}"
    return tag


# ---------------------------------------------------------------- prices
def http_get_json(url: str, timeout: int = 15):
    req = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def contract_symbol(slug: str, side: str, token: str) -> str:
    """predicted.gg symbol for one side of a Polymarket market.

    Rule (from the kit): slug upper-cased, non-alphanumerics -> "_", capped
    so the whole symbol fits 64 chars; over-long names get an 8-hex sha256
    suffix of "NAME:token". YES/NO suffix is _YES.POLYMARKET / _NO.POLYMARKET.
    """
    suffix = f"_{side}.POLYMARKET"
    name = re.sub(r"[^A-Z0-9]+", "_", slug.upper()).strip("_")
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[: room - 9].rstrip('_')}_{digest}"
    return name + suffix


def fetch_price_mid(clob_base: str, token: str):
    """CLOB /price, two calls per token (strategy v0.4, section 4.1).

    side=BUY returns the BID (highest buy price); side=SELL returns the
    ASK (lowest sell price) -- do not swap them. mid = (bid+ask)/2.
    Returns (mid, bid, ask, quote_ts_epoch) or None on any failure.
    Response shape is {"price": "<decimal string>"} per side.
    Real recorded values (2026-12-27 12:10 CST): YES token BUY 0.001 /
    SELL 0.002; NO token BUY 0.998 / SELL 0.999.
    Parameter name is token_id (official docs): tokenID= is rejected
    with 400 {"error":"Invalid token id"} for every token (verified
    2026-12-27 12:27 CST, 12/12 tokens, gamma + CLOB token sources).

    /book GET is alive (200 with token_id=, verified 2026-12-27 12:32 CST)
    and is the verified backup source -- a single call returns one token's
    full book; /books POST is banned (timeouts); neither is called anywhere
    in this file.
    """
    base = clob_base.rstrip("/")
    try:
        buy_doc = http_get_json(f"{base}/price?token_id={quote(token)}&side=BUY", timeout=10)
        sell_doc = http_get_json(f"{base}/price?token_id={quote(token)}&side=SELL", timeout=10)
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        log(f"CLOB /price failed for token {token[:8]}...: {exc}")
        return None
    try:
        bid = float(buy_doc["price"])
        ask = float(sell_doc["price"])
    except (KeyError, TypeError, ValueError) as exc:
        log(f"CLOB /price bad payload for token {token[:8]}...: {exc}")
        return None
    if ask <= 0 or bid <= 0 or ask < bid:
        log(f"CLOB /price crossed/invalid for token {token[:8]}...: bid={bid} ask={ask}")
        return None
    return (bid + ask) / 2.0, bid, ask, time.time()


def fetch_book_mid(clob_base: str, token: str):
    """CLOB /book GET for one token, the verified backup price source
    (strategy v0.6, section 4.1). A single call returns the token's full
    book; /books POST batch is banned (timeouts). This function is the
    backup path if /price fails in live; it is not auto-wired into
    _fetch_prices (gamma is the current automatic fallback) -- use it
    for a manual switch, and keep the regression test below in sync.

    ORDERING TRAP (measured 2026-12-27 14:41 CST, locked by regression
    test TestBookOrderingV06): /book returns bids in ASCENDING price
    order and asks in DESCENDING price order, so the first element on
    each side is the WORST price (e.g. bids[0] = 0.001, asks[0] = 0.999).
    Best bid = max(bids prices), best ask = min(asks prices). NEVER take
    [0] -- it produces garbage 0.001/0.999 quotes and fake arbitrage.
    Returns (mid, bid, ask, quote_ts_epoch) or None on any failure.
    Parameter name is token_id (official docs); tokenID= is rejected 400.
    """
    base = clob_base.rstrip("/")
    try:
        doc = http_get_json(f"{base}/book?token_id={quote(token)}", timeout=10)
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        log(f"CLOB /book failed for token {token[:8]}...: {exc}")
        return None
    try:
        bids = [float(b["price"]) for b in doc["bids"]]
        asks = [float(a["price"]) for a in doc["asks"]]
    except (KeyError, TypeError, ValueError) as exc:
        log(f"CLOB /book bad payload for token {token[:8]}...: {exc}")
        return None
    if not bids or not asks:
        log(f"CLOB /book empty side for token {token[:8]}...")
        return None
    bid, ask = max(bids), min(asks)
    if ask <= 0 or bid <= 0 or ask < bid:
        log(f"CLOB /book crossed/invalid for token {token[:8]}...: bid={bid} ask={ask}")
        return None
    return (bid + ask) / 2.0, bid, ask, time.time()


def quote_skew_exceeded(quote_ts: dict, max_skew_sec: float = 60.0) -> bool:
    """True when this cycle's leg quote timestamps span more than
    max_skew_sec (strategy v0.3, section 4.1): the cycle's signal is void
    and only risk actions (stop / circuit / wind-down) may run."""
    vals = [float(t) for t in quote_ts.values() if t]
    return bool(vals) and (max(vals) - min(vals)) > max_skew_sec


def fetch_gamma_markets(gamma_base: str, limit: int = 500):
    """Gamma markets sorted by 24h volume, for daily reselection + backfill."""
    url = (f"{gamma_base.rstrip('/')}/markets?active=true&closed=false"
           f"&order=volume24hr&ascending=false&limit={limit}&offset=0")
    try:
        return http_get_json(url, timeout=20)
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        log(f"gamma markets fetch failed: {exc}")
        return []


def gamma_tokens(market: dict):
    tokens = market.get("clobTokenIds") or market.get("positionIds") or []
    if isinstance(tokens, str):
        try:
            tokens = json.loads(tokens)
        except ValueError:
            return []
    return tokens if isinstance(tokens, list) else []


def is_sports(market: dict, keywords) -> bool:
    text = f"{market.get('question', '')} {market.get('slug', '')} {market.get('groupItemTitle', '')}"
    low = text.lower()
    for kw in keywords:
        if kw.lower() in low:
            return True
    tags = " ".join(str(t) for t in (market.get("tags") or []))
    return "sports" in tags.lower()


def theme_of(slug: str, question: str, theme_keywords: dict) -> str:
    hay = f"{slug} {question}".lower()
    for theme, kws in theme_keywords.items():
        if any(k in hay for k in kws):
            return theme
    return "other"


def backfill_history(gamma_base: str, token: str, hours: int = 6):
    """Gamma /prices-history (hourly) to seed the 6h slow MA. Returns
    [(epoch, price)] or []. Failure is fine: we wait for live readings."""
    url = (f"{gamma_base.rstrip('/')}/prices-history?market={quote(token)}"
           f"&interval=1h&fidelity=60")
    try:
        doc = http_get_json(url, timeout=15)
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        log(f"prices-history backfill failed: {exc}")
        return []
    hist = doc.get("history") or []
    out = []
    for point in hist:
        try:
            out.append((float(point["t"]), float(point["p"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out[-hours:]


def select_pool(config: dict, gamma_base: str, now: datetime):
    """Daily 00:05 UTC reselection (strategy section 3).

    Core: expiry >= 2027-01-10, price in [0.25, 0.75], volume24h >= $30k,
    gamma spread <= 0.01 (book-verified later per leg, before trading).
    Satellite: expiry before 2027-01-02 but >= 24h away, price [0.15, 0.85],
    volume24h >= $50k, spread <= 0.01. Sports excluded outright (info
    disadvantage, not preference). Sorted by round-trip cost spread/price.
    A held leg that still qualifies is kept even if it drops out of the
    top 6 -- selling is driven by signal/stop only.
    Returns (core_symbols, satellite_symbols, meta dict).
    """
    markets = fetch_gamma_markets(gamma_base, limit=500)
    core, sat = [], []
    meta = {}
    core_min_exp = parse_ts("2027-01-10T00:00:00Z")
    race_end = parse_ts(WINDOW_END)
    for m in markets:
        if is_sports(m, config["sports_keywords"]):
            continue
        tokens = gamma_tokens(m)
        if len(tokens) != 2:
            continue
        try:
            end = parse_ts(m["endDate"]) if m.get("endDate") else None
            prices = [float(x) for x in (m.get("outcomePrices") or [])]
            vol = float(m.get("volume24hr") or 0)
            spread = float(m.get("spread") or 999)
        except (ValueError, TypeError):
            continue
        if end is None or len(prices) != 2:
            continue
        theme = theme_of(str(m.get("slug", "")), str(m.get("question", "")), config["theme_keywords"])
        for side, token, price in (("YES", tokens[0], prices[0]), ("NO", tokens[1], prices[1])):
            if spread > config["max_spread"]:
                continue
            sym = contract_symbol(str(m.get("slug", "")), side, token)
            entry = (spread / price if price > 0 else 999.0, sym)
            if end >= core_min_exp and config["core_price_low"] <= price <= config["core_price_high"] and vol >= config["core_min_volume24h"]:
                core.append(entry)
                meta[sym] = {"expiry": iso(end), "theme": theme, "volume24h": vol,
                             "spread": spread, "token": token, "pool": "core"}
            elif end < race_end and (now + timedelta(hours=24)) <= end and config["satellite_price_low"] <= price <= config["satellite_price_high"] and vol >= config["satellite_min_volume24h"]:
                sat.append(entry)
                meta[sym] = {"expiry": iso(end), "theme": theme, "volume24h": vol,
                             "spread": spread, "token": token, "pool": "satellite"}
    core.sort()
    sat.sort()
    return ([s for _, s in core[: config["core_max_legs"]]],
            [s for _, s in sat[: config["satellite_max_legs"]]],
            {s: meta[s] for s in [s for _, s in core[: config["core_max_legs"]]] + [s for _, s in sat[: config["satellite_max_legs"]]]})


# ---------------------------------------------------------------- signals
def moving_avg(series, window: int):
    if len(series) < window:
        return None
    return sum(series[-window:]) / window


def signal_d(prices, fast_n: int, slow_n: int):
    """d = fast/slow - 1, or None when history is too short."""
    if len(prices) < slow_n:
        return None
    fast = moving_avg(prices, fast_n)
    slow = moving_avg(prices, slow_n)
    if fast is None or slow is None or slow <= 0:
        return None
    return fast / slow - 1.0


def confirm_count(history_d, threshold: float, direction: int) -> int:
    """Consecutive readings satisfying the threshold in one direction."""
    n = 0
    for d in reversed(history_d):
        if d is None:
            break
        if direction > 0 and d > threshold:
            n += 1
        elif direction < 0 and d < -threshold:
            n += 1
        else:
            break
    return n


def price_band_action(price: float, cfg: dict) -> str:
    """Extreme-price protection (sections 5.1 / 8.5).

    Returns 'ok' (may open/add), 'no_add' (hold only), or 'halve'
    (reduce by half immediately, regardless of signal).
    """
    if price <= cfg["halve_price_low"] or price >= cfg["halve_price_high"]:
        return "halve"
    if price <= cfg["no_add_price_low"] or price >= cfg["no_add_price_high"]:
        return "no_add"
    return "ok"


def is_frozen(instrument: dict):
    """Freeze detection (section 8.5). Fields verified live 2026-12-27.

    Any anomaly -> frozen / not tradeable: no new opens, no adds, closes
    only. Returns (frozen_bool, reason).
    """
    if instrument.get("close_only") is True:
        return True, "close_only=true"
    if instrument.get("status") not in (None, "active"):
        return True, f"status={instrument.get('status')}"
    if instrument.get("tradable") is False:
        return True, "tradable=false"
    if instrument.get("resolution_status") not in (None, "open"):
        return True, f"resolution_status={instrument.get('resolution_status')}"
    return False, ""


# ------------------------------------------------------- predicted.gg API
class PredictedClient:
    def __init__(self, base_url: str, api_key: str, dry_run: bool):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dry_run = dry_run
        self.simulated_orders = []

    def _headers(self):
        return {"Accept": "application/json", "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}"}

    def get(self, path: str):
        url = f"{self.base_url}{path}"
        req = Request(url, headers=self._headers())
        try:
            with urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} GET {path}: {body[:300]}") from exc

    def account(self):
        return self.get("/v1/account")

    def positions(self):
        return self.get("/v1/positions")

    def instruments(self):
        out, cursor = [], ""
        while True:
            path = "/v1/instruments?asset_class=prediction&resolution_status=open&limit=500"
            if cursor:
                path += f"&cursor={quote(cursor, safe='')}"
            page = self.get(path)
            out.extend(page.get("items", []))
            cursor = page.get("next_cursor") if page.get("has_more") else ""
            if not cursor:
                return out

    def orders(self):
        return self.get("/v1/orders?limit=100")


_FILL_PRICE_KEYS = ("avg_fill_price", "avg_price", "fill_price",
                    "filled_price", "execution_price")


def _extract_fill_price(order_doc, receipt_doc):
    """Fill price from a live order response, if the venue reports one.

    Checks the order object first, then the receipt, over the known
    fill-price keys. Returns None when the response carries no fill price
    -- the caller must then log it for manual review, never invent one.
    A bare "price" field is deliberately NOT read: its semantics (limit?
    mark?) are unknown, and guessing would fabricate a basis."""
    for doc in (order_doc, receipt_doc):
        if not isinstance(doc, dict):
            continue
        for key in _FILL_PRICE_KEYS:
            try:
                val = float(doc.get(key))
            except (TypeError, ValueError):
                continue
            if val > 0:
                return val
    return None


def record_basis(state, *, symbol, ref_mid, spread, fill_price,
                 threshold=0.02, spread_mult=0.75, partial=False,
                 quote_ts=None, simulated=False, halt_at=2, halt_hours=12):
    """Section 5.2 (v0.4): record one fill's basis and count violations.

    basis = fill price - reference mid, appended to state["basis_log"].
    |basis| > max(threshold, spread * spread_mult) increments the
    CONSECUTIVE-violation counter; any in-threshold fill resets it to 0.
    The moment the counter reaches halt_at the halt fires HERE, at once:
    halted_until = now + halt_hours, new opens stop, closes/stops still
    run. (The run_cycle end-of-cycle check stays as a backstop: without
    the immediate trigger, an in-threshold fill later in the same cycle
    would reset the counter before the cycle-end check ever saw it.)
    Returns the basis, or None when it cannot be computed (missing ref
    mid or fill price) -- callers log that case and never invent a basis.
    basis_log is capped at the last 200 entries."""
    if ref_mid is None or fill_price is None:
        log(f"BASIS {symbol}: cannot compute (ref_mid={ref_mid} "
            f"fill_price={fill_price}); NOT recorded, needs manual review")
        return None
    basis = float(fill_price) - float(ref_mid)
    limit = max(float(threshold), float(spread or 0.0) * float(spread_mult))
    entry = {"ts": iso(utcnow()), "symbol": symbol, "quote_ts": quote_ts,
             "spread": spread, "ref_mid": ref_mid, "fill_price": fill_price,
             "basis": round(basis, 6), "partial": bool(partial),
             "simulated": bool(simulated)}
    log_list = state.setdefault("basis_log", [])
    log_list.append(entry)
    state["basis_log"] = log_list[-200:]
    if abs(basis) > limit:
        state["basis_violations"] = state.get("basis_violations", 0) + 1
        log(f"BASIS VIOLATION {symbol}: basis={basis:+.4f} > limit {limit:.4f} "
            f"(ref_mid={ref_mid:.4f} fill={fill_price:.4f} spread={spread}); "
            f"consecutive violations={state['basis_violations']}")
        if state["basis_violations"] >= halt_at:
            state["halted_until"] = iso(utcnow() + timedelta(hours=halt_hours))
            state["halt_reason"] = "basis halt"
            state["basis_violations"] = 0
            log(f"BASIS HALT: {halt_at} consecutive violations; no new opens until "
                f"{state['halted_until']} (closes/stops still run)")
    else:
        if state.get("basis_violations"):
            log(f"BASIS {symbol}: basis={basis:+.4f} within limit {limit:.4f}; "
                f"violation counter reset to 0")
        state["basis_violations"] = 0
    return basis


def place_order(client: PredictedClient, state: dict, commit8: str, *,
                symbol: str, side: str, qty: float, limit_price: float,
                kind: str, dry_run: bool, save_fn=None,
                order_type: str = "limit", ref_mid=None, spread=None,
                basis_threshold=0.02, basis_spread_mult=0.75,
                basis_halt_consecutive=2, basis_halt_hours=12) -> dict:
    """THE single order path (section 6.2). Every order in the system --
    strategy, top-up, circuit-breaker, probe, manual -- comes through here.

    Validates asset_class, tag format, and the 25%-of-equity single-order
    cap before sending. In dry-run it logs a simulated acceptance and
    never issues a POST. A rejection consumes its tag n (no recycling)
    and is counted, never retried as the same order.

    Basis (section 5.2, v0.4): every fill -- live or simulated -- is
    recorded through record_basis() with the caller-supplied ref_mid
    (the cycle's reference mid) and spread. Dry-run fills use the
    simulated fill price (limit price for limit orders, ref_mid for
    market orders). A live fill whose response carries no fill price is
    logged for manual review and records NO basis, never an invented one.

    order_type is "limit" except for the section 5.1 halve retry and the
    section 8.4 stuck-position escape, which use a single "market" order.
    """
    tag = next_tag(state, commit8)
    if save_fn:
        save_fn()  # persist n BEFORE the order goes out
    order = {"client_order_id": tag, "symbol": symbol, "asset_class": ASSET_CLASS,
             "side": side, "type": order_type, "qty": f"{qty:.2f}",
             "time_in_force": TIME_IN_FORCE}
    if order_type == "limit":
        order["limit_price"] = f"{limit_price:.3f}"
    assert TAG_RE.match(tag)
    if dry_run:
        log(f"DRY-RUN {order_type.upper()} {kind} {side} {qty:.2f} {symbol} @ {limit_price:.3f} tag={tag}")
        rec = {"tag": tag, "commit8": commit8, "symbol": symbol, "side": side,
               "qty": f"{qty:.2f}", "ts": iso(utcnow()), "status": "simulated", "kind": kind}
        state["orders_today"].append(rec)
        state["fills_count"] = state.get("fills_count", 0) + 1  # simulated fill, counted as 1
        client.simulated_orders.append(rec)
        # Simulated fill price: a limit order is assumed filled at its
        # limit; a market order at the reference mid (no book in dry-run).
        sim_fill = ref_mid if (order_type == "market" and ref_mid is not None) else limit_price
        record_basis(state, symbol=symbol, ref_mid=ref_mid, spread=spread,
                     fill_price=sim_fill, threshold=basis_threshold,
                     spread_mult=basis_spread_mult, simulated=True,
                     halt_at=basis_halt_consecutive, halt_hours=basis_halt_hours)
        return {"order": {"id": f"dry-{tag}", "status": "accepted"}, "receipt": {},
                "filled_qty": qty, "simulated": True}
    url = f"{client.base_url}/v1/orders"
    req = Request(url, data=json.dumps(order).encode("utf-8"), method="POST",
                  headers=client._headers())
    try:
        with urlopen(req, timeout=30) as resp:
            accepted = json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        state["consecutive_rejects"] = state.get("consecutive_rejects", 0) + 1
        log(f"ORDER REJECTED {kind} {side} {symbol} tag={tag}: HTTP {exc.code} {body[:200]}")
        state["orders_today"].append({"tag": tag, "commit8": commit8, "symbol": symbol,
                                      "side": side, "qty": f"{qty:.2f}",
                                      "ts": iso(utcnow()), "status": f"rejected-{exc.code}", "kind": kind})
        if save_fn:
            save_fn()
        raise RuntimeError(f"order rejected HTTP {exc.code}: {body[:200]}") from exc
    state["consecutive_rejects"] = 0
    accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
    filled = float(accepted_order.get("filled_qty") or 0)
    if filled > 0:
        state["fills_count"] = state.get("fills_count", 0) + 1
        fill_price = _extract_fill_price(accepted_order, accepted.get("receipt", {}))
        if fill_price is None:
            log(f"BASIS {symbol}: filled {filled} but the order response carries "
                f"no fill price (tag={tag}); basis NOT recorded -- manual review, "
                f"never invented")
        else:
            record_basis(state, symbol=symbol, ref_mid=ref_mid, spread=spread,
                         fill_price=fill_price, threshold=basis_threshold,
                         spread_mult=basis_spread_mult,
                         partial=filled < qty - 1e-9,
                         halt_at=basis_halt_consecutive, halt_hours=basis_halt_hours)
    state["orders_today"].append({"tag": tag, "commit8": commit8, "symbol": symbol,
                                  "side": side, "qty": f"{qty:.2f}",
                                  "ts": iso(utcnow()),
                                  "status": accepted_order.get("status", "accepted"), "kind": kind})
    log(f"ORDER {kind} {side} {qty:.2f} {symbol} @ {limit_price:.3f} "
        f"tag={tag} status={accepted_order.get('status')} filled={filled}")
    if save_fn:
        save_fn()
    return {"order": accepted_order, "receipt": accepted.get("receipt", {}),
            "filled_qty": filled, "simulated": False}


# ------------------------------------------------------------------- cycle
def equity_and_positions(client, dry_run: bool, state: dict):
    """Equity + positions. Dry-run uses a simulated $100k / mirror positions.
    Live failure to read equity means NO trading this cycle (section 9)."""
    if dry_run:
        return 100000.0, {s: dict(v) for s, v in state.get("positions", {}).items()}
    account = client.account()
    equity = float(account.get("equity") or 0)
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError("account equity unavailable or non-positive")
    pos = {}
    for item in client.positions().get("items", []):
        # v1.0: no "batch" key on a venue leg. A venue position carries
        # no batch field, so an unknown venue leg is treated as FULLY
        # BUILT (see _entry_batches_done): the bot never adds batches
        # to a leg it did not open itself in this state file. Legs the
        # bot opened are tracked in state["entry_progress"] instead,
        # which is what lets live continuation batches fire at all
        # (the old hard-coded batch=2 blocked every continuation).
        # Grandfathered legs (§5.5) therefore get no entry batches.
        pos[str(item["symbol"])] = {"qty": float(item.get("qty") or 0),
                                     "entry_mid": float(item.get("avg_price") or 0) or None,
                                     "entry_ts": None, "side": "long",
                                     "theme": state.get("picked_meta", {}).get(str(item["symbol"]), {}).get("theme", "other")}
    return equity, pos


def day_pnl_frac(state: dict, equity: float) -> float:
    today = utcnow().strftime("%Y-%m-%d")
    if state.get("day_start_date") != today:
        state["day_start_date"] = today
        state["day_start_equity"] = equity
        return 0.0
    start = state.get("day_start_equity") or equity
    return (equity - start) / start if start else 0.0


def check_circuit_breakers(state: dict, cfg: dict, pnl: float, now: datetime) -> str:
    """Section 8.1. Returns 'ok', 'halt_new' or 'flatten'."""
    if pnl <= cfg["circuit_day_loss_2"]:
        state["halted_until"] = iso((now + timedelta(days=1)).replace(hour=0, minute=0, second=0))
        state["halt_reason"] = f"day pnl {pnl:.3%} <= -2%"
        log(f"CIRCUIT -2%: flatten all, halt until {state['halted_until']}")
        return "flatten"
    if pnl <= cfg["circuit_day_loss_1"]:
        state["halted_until"] = iso((now + timedelta(days=1)).replace(hour=0, minute=0, second=0))
        state["halt_reason"] = f"day pnl {pnl:.3%} <= -1%"
        log(f"CIRCUIT -1%: halt new opens, halve every leg until {state['halted_until']}")
        return "halt_new"
    if state.get("consecutive_losses", 0) >= 3:
        state["halted_until"] = iso(now + timedelta(hours=cfg["consecutive_loss_pause_hours"]))
        state["halt_reason"] = "3 consecutive losing trades"
        state["consecutive_losses"] = 0
        log("CIRCUIT: 3 consecutive losing trades, pausing new opens 12h")
        return "halt_new"
    if state.get("consecutive_rejects", 0) >= cfg["consecutive_reject_halt"]:
        log("CIRCUIT: 3 consecutive rejected orders, halting new opens (report to parent)")
        return "halt_new"
    return "ok"


def wind_down_action(state: dict, cfg: dict, positions: dict, now: datetime,
                     cum_pnl: float) -> str:
    """Section 5.4 conditional wind-down. Returns 'none' | 'half' | 'flat' |
    'half_or_flat' (decided per leg by the caller for the middle branch)."""
    start = parse_ts(cfg["wind_down_start"])
    if now < start:
        return "none"
    if not state["wind_down_done"]["satellite"]:
        return "satellite_only"
    if now < parse_ts(cfg["wind_down_half_by"]) and not state["wind_down_done"]["half"]:
        return "half"
    if now >= parse_ts(cfg["wind_down_decide_by"]) and not state["wind_down_done"]["final"]:
        if cum_pnl >= 0:
            return "flat"
        if cum_pnl <= -0.01:
            return "flat"
        return "half_or_flat"
    return "none"


def run_cycle(cfg: dict, state: dict, client: PredictedClient, commit8: str,
              *, dry_run: bool, probe_only: bool = False, save_fn=None) -> dict:
    """One 5-minute cycle. Returns a summary dict for logging/tests."""
    now = utcnow()
    summary = {"ts": iso(now), "actions": [], "orders": 0, "skipped": []}
    if commit8 == "00000000" and not dry_run:
        log("REFUSING live trade: commit8.txt still holds placeholder 00000000; "
            "submit once, update commit8.txt, then run live")
        summary["skipped"].append("placeholder-commit8")
        return summary
    equity, positions = equity_and_positions(client, dry_run, state)
    pnl = day_pnl_frac(state, equity)
    state["daily_pnl"][now.strftime("%Y-%m-%d")] = pnl
    log(f"cycle equity=${equity:,.2f} day_pnl={pnl:.3%} positions={len(positions)} "
        f"fills={state.get('fills_count', 0)} tag_seq={state.get('tag_seq', 0)}")

    # --- freeze map from instruments (read-only) ---
    frozen = {}
    instruments = {}
    if not dry_run:
        try:
            for inst in client.instruments():
                instruments[str(inst["symbol"])] = inst
                fz, why = is_frozen(inst)
                if fz:
                    frozen[str(inst["symbol"])] = why
        except Exception as exc:
            log(f"instruments fetch failed ({exc}); trading continues on cached freeze map only")
    else:
        frozen = {s: "dry-run-frozen-test" for s in state.get("_dry_frozen", [])}

    # --- circuit breakers ---
    breaker = check_circuit_breakers(state, cfg, pnl, now)
    halted = state.get("halted_until") and now < parse_ts(state["halted_until"])
    if breaker == "flatten":
        for sym, pos in list(positions.items()):
            if pos["qty"] > 0:
                _close_leg(cfg, state, client, commit8, sym, pos, equity, 1.0, "circuit", dry_run, summary, save_fn)
                # v1.0: a circuit flatten bypasses exit batching (sec 5.3):
                # the whole leg goes in ONE order. Any batched exit in
                # progress for this leg is superseded, not resumed.
                state.get("exit_progress", {}).pop(sym, None)
        state["wind_down_done"]["final"] = True
        if save_fn:
            save_fn()
        return summary
    if breaker == "halt_new" and pnl <= cfg["circuit_day_loss_1"]:
        # -1%: halve every held leg once per day (section 8.1,
        # circuit_halved_date flag; a failed halve retries per sec 5.1)
        if state.get("circuit_halved_date") != now.strftime("%Y-%m-%d"):
            state["circuit_halved_date"] = now.strftime("%Y-%m-%d")
            for sym, pos in _ordered_positions(positions, state):
                if pos["qty"] > 0:
                    _attempt_halve(cfg, state, client, commit8, sym, pos, equity, "circuit-halve", dry_run, summary, save_fn)

    # --- pending halve retries (section 5.1): a halve whose limit did not
    # fill is retried as a market order 2 cycles later, on every cycle
    # until it fills or is marked pending-clearance. This runs even on
    # cycles where the circuit block above does not fire (the -1% halve
    # itself is once per day; its retry is not a second halve).
    for sym, pos in _ordered_positions(positions, state):
        if sym in state.get("halve_pending", {}) and float(pos.get("qty") or 0) > 0:
            _attempt_halve(cfg, state, client, commit8, sym, pos, equity,
                           state["halve_pending"][sym].get("kind", "extreme-price-halve"),
                           dry_run, summary, save_fn)

    # Section 5.1 (v0.3): a halve still pending at 2027-01-02 18:00 UTC is
    # accepted at mark-to-market; stop retrying and clear the flags.
    if now >= parse_ts(cfg["wind_down_decide_by"]) and state.get("halve_pending"):
        for sym in list(state["halve_pending"]):
            log(f"HALVE {sym}: still unhalved at 2027-01-02 18:00 UTC; accepted at "
                f"mark-to-market (sec 5.1/8.4)")
        state["halve_pending"] = {}
        state["pending_clearance"] = []

    # --- wind-down (section 5.4) ---
    cum_pnl = (equity - 100000.0) / 100000.0 if equity else 0.0
    wd = wind_down_action(state, cfg, positions, now, cum_pnl)
    if wd == "satellite_only":
        for sym, pos in _ordered_positions(positions, state):
            if state.get("picked_meta", {}).get(sym, {}).get("pool") == "satellite" and pos["qty"] > 0:
                _close_leg(cfg, state, client, commit8, sym, pos, equity, 1.0, "winddown-satellite", dry_run, summary, save_fn)
        state["wind_down_done"]["satellite"] = True
        log("WIND-DOWN: satellite legs flattened before 2027-01-02 00:00 UTC")
    elif wd == "half":
        for sym, pos in _ordered_positions(positions, state):
            if pos["qty"] > 0:
                _close_leg(cfg, state, client, commit8, sym, pos, equity, 0.5, "winddown-half", dry_run, summary, save_fn)
        state["wind_down_done"]["half"] = True
        log(f"WIND-DOWN half done at {iso(now)} cum_pnl={cum_pnl:.3%}")
    elif wd in ("flat", "half_or_flat"):
        for sym, pos in _ordered_positions(positions, state):
            if pos["qty"] <= 0:
                continue
            if wd == "flat":
                frac, why = 1.0, "winddown-flat"
            else:
                d = _leg_d(state, sym, cfg)
                price = _last_price(state, sym)
                meta = state.get("picked_meta", {}).get(sym, {})
                # v0.3: a kept leg must settle AFTER the race cutoff
                # 2027-01-02T23:47:00Z, or keeping it is a settlement cliff,
                # not a rebound opportunity.
                keep_ok = (d is not None and d >= -cfg["signal_threshold"]
                           and price is not None and cfg["wind_down_hold_low"] <= price <= cfg["wind_down_hold_high"]
                           and meta.get("expiry") and parse_ts(meta["expiry"]) > parse_ts(WINDOW_END))
                frac, why = (0.5, "winddown-half-keep") if keep_ok else (1.0, "winddown-flat-keep-failed")
            _close_leg(cfg, state, client, commit8, sym, pos, equity, frac, why, dry_run, summary, save_fn)
        state["wind_down_done"]["final"] = True
        log(f"WIND-DOWN final branch={wd} cum_pnl={cum_pnl:.3%} at {iso(now)}")
        if save_fn:
            save_fn()
        return summary

    # --- daily reselection at 00:05 UTC ---
    today = now.strftime("%Y-%m-%d")
    if state["picked"]["date"] != today and now.hour == 0 and now.minute < 10:
        core, sat, meta = select_pool(cfg, cfg["gamma_base_url"], now)
        held = [s for s, p in positions.items() if p["qty"] > 0]
        core = list(dict.fromkeys([*held, *core]))[: cfg["core_max_legs"] + len(held)]
        state["picked"] = {"date": today, "core": core, "satellite": sat}
        state["picked_meta"].update(meta)
        log(f"RESELECT {today}: core={core} satellite={sat} (held legs kept)")

    if dry_run and not state["picked"]["core"] and not state["picked"]["satellite"]:
        # Dry-run has no gamma reselection at arbitrary hours: seed a
        # synthetic 3-leg pool so the full flow can be exercised offline.
        demo = ["DEMO_CUBA_YES.POLYMARKET", "DEMO_SATOSHI_YES.POLYMARKET",
                "DEMO_LISNARD_NO.POLYMARKET"]
        state["picked"] = {"date": today, "core": demo, "satellite": []}
        for s in demo:
            state["picked_meta"].setdefault(s, {"expiry": "2027-07-01T00:00:00Z",
                                                "theme": "other", "volume24h": 60000,
                                                "spread": 0.005, "token": "dry", "pool": "core"})
        log("DRY-RUN: seeded synthetic 3-leg pool")

    symbols = list(dict.fromkeys([*state["picked"]["core"], *state["picked"]["satellite"],
                                  *[s for s, p in positions.items() if p["qty"] > 0]]))
    # Pending-clearance legs first (section 5.1): they get the cycle's
    # order slots before any other leg.
    pending_first = [s for s in state.get("pending_clearance", []) if s in symbols]
    symbols = pending_first + [s for s in symbols if s not in pending_first]
    if not symbols:
        log("no symbols in pool yet; waiting for first reselection")
        if save_fn:
            save_fn()
        return summary

    # --- prices: CLOB /price BUY+SELL, gamma fallback ---
    mids, spreads, quote_ts = _fetch_prices(cfg, state, symbols, dry_run, summary)
    if not mids:
        state["price_fail_cycles"] = state.get("price_fail_cycles", 0) + 1
        log(f"no fresh prices this cycle (fail streak {state['price_fail_cycles']}); skipping trades")
        if save_fn:
            save_fn()
        return summary
    state["price_fail_cycles"] = 0
    # Section 4.1 (v0.3): legs quoted >60 s apart void this cycle's signal;
    # risk actions (stop / halve / circuit / wind-down) still run.
    # Section 4.1 (v0.5): log the quote timestamp span every cycle, not
    # only when it voids the signal. Readings are non-synchronous (each
    # leg is quoted at a different second; measured ~10 s across 6 legs),
    # so MA d values are computed on staggered quotes -- note it in the
    # signal log rather than pretending the readings are simultaneous.
    signal_void = quote_skew_exceeded(quote_ts, cfg.get("quote_max_skew_sec", 60))
    span = (max(quote_ts.values()) - min(quote_ts.values())) if quote_ts else 0.0
    state["last_quote_span_sec"] = round(span, 1)
    log(f"QUOTES span={span:.0f}s across {len(quote_ts)} legs; readings are "
        f"non-synchronous, MA d is computed on staggered quotes")
    if signal_void:
        log(f"QUOTE SKEW: span {span:.0f}s > "
            f"{cfg.get('quote_max_skew_sec', 60)}s; signal void this cycle, risk actions only")
    if state["price_fail_cycles"] >= cfg["price_fail_halt_cycles"]:
        pass  # streak already reset above; halt flag handled by fail count at cycle start

    # --- per-symbol decisions ---
    orders_this_cycle = 0
    for sym in symbols:
        if orders_this_cycle >= cfg["max_orders_per_cycle"]:
            break
        if sym in frozen:
            log(f"{sym} FROZEN ({frozen[sym]}): no new opens; reading excluded from MA")
            continue  # frozen readings are NOT appended to the MA series
        mid = mids.get(sym)
        if mid is None:
            continue
        series = [p for _, p in state["prices"].setdefault(sym, [])]
        series.append(mid)
        state["prices"][sym].append([time.time(), mid])
        state["prices"][sym] = state["prices"][sym][-2016:]  # keep 7 days at 5-min
        d = signal_d(series, cfg["fast_window"], cfg["slow_window"])
        pos = positions.get(sym, {"qty": 0.0})
        qty = float(pos.get("qty") or 0)
        band = price_band_action(mid, cfg)
        # history of d for confirmation (kept in-memory per cycle via state)
        d_hist = state.setdefault("d_hist", {}).setdefault(sym, [])
        d_hist.append(d)
        state["d_hist"][sym] = d_hist[-5:]
        log(f"{sym} mid={mid:.4f} d={d if d is None else round(d, 4)} band={band} qty={qty:.2f}")

        if qty > 0:
            # exits first: stop, take-half, stale, signal reversal, extreme halve
            entry = float(pos.get("entry_mid") or mid)
            # v1.0: a batched exit already in progress owns this leg for
            # the rest of its batches (locked in, sec 5.3): place the
            # next batch when the gap has elapsed, otherwise wait. No
            # other exit, halve or entry action runs for this leg while
            # its exit is unfinished -- not even if the signal that
            # started the exit has since recovered.
            prog = (state.get("exit_progress") or {}).get(sym)
            if prog is not None:
                placed, finished = _close_leg_batched(
                    cfg, state, client, commit8, sym, pos, equity,
                    str(prog.get("kind") or "signal-reversal"),
                    dry_run, summary, save_fn)
                orders_this_cycle += placed
                if finished:
                    _record_trade_result(state, mid, entry,
                                         "loss" if mid < entry else "win")
                continue
            if band == "halve":
                orders_this_cycle += _attempt_halve(cfg, state, client, commit8, sym, pos, equity, "extreme-price-halve", dry_run, summary, save_fn)
                continue
            if mid <= entry * (1 - cfg["price_stop_frac"]):
                placed, finished = _close_leg_batched(cfg, state, client, commit8, sym, pos, equity, "price-stop-8pct", dry_run, summary, save_fn)
                orders_this_cycle += placed
                if finished:
                    _record_trade_result(state, mid, entry, "loss")
                continue
            if mid >= entry * (1 + cfg["take_half_profit_frac"]) and not pos.get("took_half") and not signal_void:
                _close_leg(cfg, state, client, commit8, sym, pos, equity, 0.5, "take-half-15pct", dry_run, summary, save_fn)
                pos["took_half"] = True
                orders_this_cycle += 1
                continue
            if _is_stale(state, sym, cfg, mid) and not signal_void:
                placed, finished = _close_leg_batched(cfg, state, client, commit8, sym, pos, equity, "stale-36h", dry_run, summary, save_fn)
                orders_this_cycle += placed
                if finished:
                    _record_trade_result(state, mid, entry, "flat")
                continue
            if d is not None and not signal_void and confirm_count(d_hist, cfg["signal_threshold"], -1) >= cfg["signal_confirm_readings"]:
                placed, finished = _close_leg_batched(cfg, state, client, commit8, sym, pos, equity, "signal-reversal", dry_run, summary, save_fn)
                orders_this_cycle += placed
                if finished:
                    _record_trade_result(state, mid, entry, "loss" if mid < entry else "win")
                continue
            # satellite time stop: out >= 6h before expiry
            meta = state.get("picked_meta", {}).get(sym, {})
            if meta.get("pool") == "satellite" and meta.get("expiry"):
                if parse_ts(meta["expiry"]) - now <= timedelta(hours=cfg["satellite_exit_before_expiry_hours"]):
                    placed, finished = _close_leg_batched(cfg, state, client, commit8, sym, pos, equity, "satellite-time-stop", dry_run, summary, save_fn)
                    orders_this_cycle += placed
                    continue
            # continuation batches: only while the leg is still being
            # built (batches_done < entry_batches), the signal still
            # holds, and >= batch_gap_min_sec since the last batch.
            # v1.0: entry_batches is 5 in live config (was 2); a venue
            # leg the bot did not open counts as fully built
            # (_entry_batches_done), so grandfathered legs get no adds.
            done = _entry_batches_done(state, sym, pos, cfg)
            if done < entry_batches(cfg) and d is not None and not signal_void and d > cfg["signal_threshold"]:
                last_ts = _entry_last_batch_ts(state, sym, pos)
                if time.time() - last_ts >= cfg["batch_gap_min_sec"] and band == "ok" and not halted and breaker == "ok":
                    if _open_leg(cfg, state, client, commit8, sym, mid, equity, done + 1, dry_run, summary, positions, save_fn):
                        orders_this_cycle += 1
            continue

        # no position: entries
        if signal_void:
            continue  # skewed quotes: no new opens this cycle (sec 4.1)
        if halted or breaker != "ok":
            continue
        if now >= parse_ts(cfg["last_entry_cutoff"]):
            continue  # no new opens after 2027-01-01 12:00 UTC (sec 5.4)
        if d is None:
            continue  # history too short: never trade blind
        if state.get("fallback_readings", {}).get(sym, 0) > 3:
            log(f"{sym}: >3 consecutive gamma-fallback readings; no new opens today")
            continue
        if confirm_count(d_hist, cfg["signal_threshold"], 1) < cfg["signal_confirm_readings"]:
            continue
        if not (cfg["new_position_price_low"] <= mid <= cfg["new_position_price_high"]):
            continue
        if _portfolio_frac(positions, equity, mids) >= cfg["portfolio_max_frac"]:
            continue
        meta = state.get("picked_meta", {}).get(sym, {})
        if meta.get("expiry") and (parse_ts(meta["expiry"]) - now) <= timedelta(hours=cfg["no_new_within_expiry_hours"]):
            continue  # 48h-to-expiry ban (sec 8.5)
        if _theme_frac(positions, meta.get("theme", "other"), equity, mids) >= cfg["theme_max_frac"]:
            continue
        if _open_leg(cfg, state, client, commit8, sym, mid, equity, 1, dry_run, summary, positions, save_fn):
            orders_this_cycle += 1

    # --- fills top-up checkpoints (section 6.1) ---
    _maybe_topup(cfg, state, client, commit8, positions, equity, mids, dry_run, summary, now, save_fn,
                 signal_void=signal_void)

    # --- basis halt: 2 consecutive violations over max(0.02, spread*0.75) ---
    # Backstop only: record_basis() already halts the moment the 2nd
    # consecutive violation lands. This catches a state loaded with
    # violations >= 2 (e.g. written by hand before the wiring existed).
    if state.get("basis_violations", 0) >= cfg["basis_halt_consecutive"]:
        log("BASIS HALT: 2 consecutive basis violations; no new opens until manual review")
        state["halted_until"] = iso(now + timedelta(hours=12))
        state["halt_reason"] = "basis halt"
        state["basis_violations"] = 0

    state["last_cycle_ts"] = iso(now)
    _maybe_daily_summary(cfg, state, now)
    if save_fn:
        save_fn()
    summary["orders"] = orders_this_cycle
    return summary


# ------------------------------------------------------------- batching (v1.0)
def entry_batches(cfg: dict) -> int:
    """How many equal batches build one leg (sec 5.2). Default 2 keeps
    the pre-v1.0 behaviour (repo config.json has no such key)."""
    try:
        return max(1, int(cfg.get("entry_batches", 2)))
    except (TypeError, ValueError):
        return 2


def entry_batch_frac(cfg: dict) -> float:
    """One entry batch as a fraction of equity. Explicit
    leg_entry_batch_frac wins; otherwise leg_target/entry_batches;
    otherwise the legacy leg_batch_frac."""
    explicit = cfg.get("leg_entry_batch_frac")
    if explicit is not None:
        return float(explicit)
    target = float(cfg.get("leg_target_frac", 0.03))
    return target / entry_batches(cfg)


def exit_batches(cfg: dict) -> int:
    """How many equal batches close one leg on a full exit (sec 5.3).
    Default 1 keeps the pre-v1.0 behaviour (single full close)."""
    try:
        return max(1, int(cfg.get("exit_batches", 1)))
    except (TypeError, ValueError):
        return 1


def exit_batch_gap_sec(cfg: dict) -> int:
    """Minimum seconds between two exit batches of the same leg."""
    try:
        return max(0, int(cfg.get("exit_batch_gap_min_sec",
                                  cfg.get("batch_gap_min_sec", 1800))))
    except (TypeError, ValueError):
        return 1800


def _entry_batches_done(state: dict, sym: str, pos: dict, cfg: dict) -> int:
    """Batches already built for this leg. The state mirror's batch
    wins (dry-run / simulated legs); otherwise the entry_progress
    record (live legs the bot opened -- the venue position carries no
    batch field); an unknown venue leg counts as fully built, so the
    bot never adds to a leg it did not open (grandfathered legs,
    sec 5.5, and any leg opened before this state file existed)."""
    n = entry_batches(cfg)
    mirror = (state.get("positions") or {}).get(sym)
    if mirror is not None and mirror.get("batch") is not None:
        try:
            return int(mirror["batch"])
        except (TypeError, ValueError):
            return n
    prog = (state.get("entry_progress") or {}).get(sym)
    if prog is not None:
        try:
            return int(prog.get("batches_done", n))
        except (TypeError, ValueError):
            return n
    return n


def _entry_last_batch_ts(state: dict, sym: str, pos: dict) -> float:
    """Epoch of the last entry batch placed for this leg (gap check)."""
    mirror = (state.get("positions") or {}).get(sym)
    if mirror is not None and mirror.get("entry_ts"):
        return float(mirror["entry_ts"])
    prog = (state.get("entry_progress") or {}).get(sym)
    if prog is not None and prog.get("last_batch_ts"):
        return float(prog["last_batch_ts"])
    return float(pos.get("entry_ts") or 0)


def _close_leg_batched(cfg, state, client, commit8, sym, pos, equity, kind,
                       dry_run, summary, save_fn=None,
                       order_type: str = "limit"):
    """Sell one exit batch of a leg (sec 5.3, v1.0). Returns
    (orders_placed, exit_finished): orders_placed is 0 or 1 this call,
    exit_finished is True only when the LAST batch order went out.

    Rules: the first call starts state["exit_progress"][sym] (kind,
    total, started_ts); later calls keep selling remaining_qty /
    remaining_batches until the leg is gone, at least
    exit_batch_gap_min_sec after the previous batch -- the exit is
    LOCKED IN once started, later signal recovery does not abort the
    remaining batches (that is what makes the tag count in sec 6.3
    predictable; the cost is up to ~2h of residual exposure, sec 6.3).
    A batch that fails (rejected / unfilled) consumes no progress and
    is retried next cycle. Deadline collapse: if the leg's expiry is
    sooner than the remaining batches would take (span + 10 min), the
    rest is sold in ONE full order instead of batched -- a settlement
    cliff beats tag counting. Callers that must bypass batching
    entirely (circuit flatten, wind-down) call _close_leg directly.
    With exit_batches == 1 this is exactly the old single full close
    (same kind string, so old tests and the run_live gate are unaffected).
    """
    total = exit_batches(cfg)
    if total <= 1:
        ok = _close_leg(cfg, state, client, commit8, sym, pos, equity, 1.0,
                        kind, dry_run, summary, save_fn,
                        order_type=order_type)
        return (1 if ok else 0), bool(ok)
    now_ts = time.time()
    prog = (state.setdefault("exit_progress", {})).get(sym)
    if prog is None:
        prog = {"batches_done": 0, "total_batches": total,
                "last_batch_ts": 0, "started_ts": now_ts, "kind": kind}
        state["exit_progress"][sym] = prog
    done = int(prog.get("batches_done", 0))
    if done >= total:
        state["exit_progress"].pop(sym, None)
        return 0, True
    if done > 0 and now_ts - float(prog.get("last_batch_ts") or 0) < exit_batch_gap_sec(cfg):
        return 0, False
    # Deadline collapse (sec 5.3): satellite legs must be out before
    # expiry; if the remaining batches no longer fit, sell the rest now.
    meta = (state.get("picked_meta") or {}).get(sym, {})
    expiry = meta.get("expiry")
    if expiry:
        try:
            seconds_left = (parse_ts(expiry) - utcnow()).total_seconds()
            span_left = (total - done - 1) * exit_batch_gap_sec(cfg)
            if seconds_left < span_left + 600:
                log(f"EXIT {sym}: expiry in {seconds_left:.0f}s, remaining "
                    f"batches need ~{span_left}s; collapsing to one full close")
                ok = _close_leg(cfg, state, client, commit8, sym, pos, equity,
                                1.0, kind, dry_run, summary, save_fn,
                                order_type=order_type)
                if ok:
                    state["exit_progress"].pop(sym, None)
                return (1 if ok else 0), bool(ok)
        except Exception:
            pass
    qty_held = float(pos.get("qty") or 0)
    if qty_held <= 0:
        state["exit_progress"].pop(sym, None)
        return 0, True
    frac = 1.0 / (total - done)
    batch_kind = f"{kind}-exit-batch{done + 1}"
    ok = _close_leg(cfg, state, client, commit8, sym, pos, equity, frac,
                    batch_kind, dry_run, summary, save_fn,
                    order_type=order_type)
    if not ok:
        return 0, False
    prog["batches_done"] = done + 1
    prog["last_batch_ts"] = now_ts
    if done + 1 >= total:
        state["exit_progress"].pop(sym, None)
        return 1, True
    return 1, False


# ------------------------------------------------------------- order helpers
def _open_leg(cfg, state, client, commit8, sym, mid, equity, batch, dry_run, summary, positions, save_fn=None):
    """Buy one batch (entry_batch_frac of equity). Returns True if an order went out."""
    qty = entry_batch_frac(cfg) * equity / mid if mid > 0 else 0.0
    if qty <= 0 or qty * mid > cfg["max_order_frac"] * equity:
        return False
    limit = mid + cfg["limit_offset"]
    try:
        res = place_order(client, state, commit8, symbol=sym, side="buy", qty=qty,
                          limit_price=limit, kind=f"open-batch{batch}", dry_run=dry_run, save_fn=save_fn,
                          ref_mid=mid, spread=(state.get("last_spreads") or {}).get(sym),
                          basis_threshold=cfg.get("basis_halt_threshold", 0.02),
                          basis_spread_mult=cfg.get("basis_halt_spread_mult", 0.75),
                          basis_halt_consecutive=cfg.get("basis_halt_consecutive", 2),
                          basis_halt_hours=cfg.get("basis_halt_hours", 12))
    except RuntimeError:
        return False
    # The order is OUT (accepted, or simulated-filled in dry-run):
    # record the batch in entry_progress BEFORE looking at filled_qty.
    # Live fills land ~0.5 s after the POST, so filled_qty is 0 on the
    # response even for a good order -- progress must count the placed
    # batch, not the filled one, or live continuation batches could
    # never fire (v1.0, sec 5.2). A rejected order raises above and
    # records nothing, so its tag is consumed but the batch is not.
    state.setdefault("entry_progress", {})[sym] = {
        "batches_done": batch, "last_batch_ts": time.time(),
        "target_batches": entry_batches(cfg)}
    filled = res.get("filled_qty", 0) or 0
    if filled <= 0:
        return False
    pos = state["positions"].setdefault(sym, {"qty": 0.0, "entry_mid": mid, "entry_ts": time.time(),
                                              "side": "long", "theme": state.get("picked_meta", {}).get(sym, {}).get("theme", "other"), "batch": batch})
    pos["qty"] = float(pos.get("qty") or 0) + float(filled)
    pos["entry_mid"] = mid
    pos["entry_ts"] = time.time()
    pos["batch"] = batch
    positions[sym] = dict(pos)
    summary["actions"].append(f"open {sym} batch{batch} qty={filled:.2f} @ {limit:.3f}")
    return True


def _close_leg(cfg, state, client, commit8, sym, pos, equity, frac, kind, dry_run, summary, save_fn=None,
               order_type: str = "limit"):
    """Sell frac of a leg at mid - 0.005 (limit) or at market (order_type
    "market": only the section 5.1 halve retry / section 8.4 escape).
    Partial fills update the mirror from the ACTUAL filled qty, never the
    requested qty (section 8.3)."""
    qty_held = float(pos.get("qty") or 0)
    if qty_held <= 0:
        return False
    mid = _last_price(state, sym)
    if mid is None:
        log(f"{sym}: no price to close against; leaving position, will retry next cycle")
        return False
    # Reference mid for basis (sec 5.2): only a FRESH (<15 min) reading
    # counts. A stale mid would fabricate a basis, so a stale one means
    # no basis is recorded for this fill (place_order logs it).
    rows = state.get("prices", {}).get(sym) or []
    ref_mid = mid if (rows and time.time() - rows[-1][0] <= cfg.get("price_stale_sec", 900)) else None
    qty = qty_held if frac >= 1.0 else qty_held * frac
    limit = max(0.001, mid - cfg["limit_offset"])
    try:
        res = place_order(client, state, commit8, symbol=sym, side="sell", qty=qty,
                          limit_price=limit, kind=kind, dry_run=dry_run, save_fn=save_fn,
                          order_type=order_type, ref_mid=ref_mid,
                          spread=(state.get("last_spreads") or {}).get(sym),
                          basis_threshold=cfg.get("basis_halt_threshold", 0.02),
                          basis_spread_mult=cfg.get("basis_halt_spread_mult", 0.75),
                          basis_halt_consecutive=cfg.get("basis_halt_consecutive", 2),
                          basis_halt_hours=cfg.get("basis_halt_hours", 12))
    except RuntimeError:
        return False
    filled = res.get("filled_qty", 0) or 0
    if filled <= 0:
        return False
    remaining = max(0.0, qty_held - float(filled))
    if remaining <= 0.005:
        state["positions"].pop(sym, None)
        # Leg fully closed: its batching progress is done, never reused
        # for a later re-open (a fresh open starts new progress).
        state.get("entry_progress", {}).pop(sym, None)
        state.get("exit_progress", {}).pop(sym, None)
    else:
        state["positions"][sym]["qty"] = remaining
    summary["actions"].append(f"close {sym} {kind} qty={filled:.2f} @ {limit:.3f}")
    return True


def _ordered_positions(positions, state):
    """Positions with pending-clearance legs first (section 5.1): a leg
    whose halve failed is closed before any other leg at the next exit."""
    pending = set(state.get("pending_clearance", []) or [])
    items = list(positions.items())
    items.sort(key=lambda kv: 0 if kv[0] in pending else 1)
    return items


def _attempt_halve(cfg, state, client, commit8, sym, pos, equity, kind, dry_run, summary, save_fn=None) -> int:
    """Halve one leg with the section 5.1 (v0.3) failure fallback.

    First try: limit at mid - 0.005. If it does not fill within 2 cycles
    (10 min, cfg halve_retry_after_sec), retry once as a market order. If
    that also fails, log and mark the leg pending-clearance: it is closed
    first at the next signal close / stop / wind-down, and if it is still
    unhalved at 2027-01-02 18:00 UTC it is accepted at mark-to-market.
    A halve failure NEVER triggers a circuit breaker and NEVER halts the
    book -- it only affects this one leg. Returns orders placed (0 or 1).

    Market retry slippage cap (section 5.1, v0.5, v0.6): a market order in
    thin depth can execute far below the reference mid and turn a halve
    into a liquidation price, so the retry is NOT unconditional. Before
    firing it, check the current mid against the mid when the halve
    started (ref_mid, stored in the pending record). The cap is in PRICE
    POINTS, not a bare relative % (v0.6, 乌萨奇): the adverse move in
    points must not exceed max(halve_market_max_slippage_rel * ref_mid,
    halve_market_min_slippage_pp) = max(3% of ref_mid, 0.005 points).
    The relative base keeps the worst-case realized loss on the retry
    bounded (~3% of the half-leg notional) at normal prices; the 0.005
    point floor (5 ticks at the 0.001 tick, half the 0.01 minimum spread
    gate) stops the cap collapsing below market noise at extreme prices
    (at ref_mid 0.05 the old relative-only cap was 0.0015 points and the
    retry was skipped almost always). If either the slippage cap or the
    current spread cap (halve_market_max_spread, default 0.02) is
    exceeded, skip the market order, log, and wait for the wind-down
    point -- the pending record stays (market_tried stays False) so a
    later cycle can retry if the price recovers. Skipping never halts
    the book.
    """
    now_ts = time.time()
    pending = state.setdefault("halve_pending", {}).get(sym)
    if pending is None:
        ok = _close_leg(cfg, state, client, commit8, sym, pos, equity, 0.5, kind,
                        dry_run, summary, save_fn, order_type="limit")
        if ok:
            return 1
        ref_mid = _last_price(state, sym) or pos.get("entry_mid")
        state["halve_pending"][sym] = {
            "first_ts": now_ts, "limit_ts": now_ts, "market_tried": False,
            "kind": kind, "qty_before": float(pos.get("qty") or 0),
            "ref_mid": ref_mid}
        log(f"HALVE {sym}: limit halve did not fill; will retry as market after "
            f"{cfg.get('halve_retry_after_sec', 600)}s (sec 5.1)")
        return 1
    # A pending halve exists: did the position shrink since (late fill)?
    qty_now = float(pos.get("qty") or 0)
    if qty_now < float(pending.get("qty_before") or 0) - 0.005:
        state["halve_pending"].pop(sym, None)
        if sym in state.get("pending_clearance", []):
            state["pending_clearance"].remove(sym)
        log(f"HALVE {sym}: position shrank after the limit attempt; pending cleared")
        return 0
    if not pending.get("market_tried") and now_ts - float(pending.get("limit_ts") or 0) >= cfg.get("halve_retry_after_sec", 600):
        # Slippage cap (sec 5.1, v0.5/v0.6): never fire the market retry
        # blind. Cap in PRICE POINTS (v0.6): cap_pp = max(rel * ref_mid,
        # floor_pp); the adverse move is also measured in points.
        ref_mid = pending.get("ref_mid") or _last_price(state, sym)
        mid_now = _last_price(state, sym)
        slip_rel = cfg.get("halve_market_max_slippage_rel",
                           cfg.get("halve_market_max_slippage", 0.03))  # v0.5 key, fallback
        slip_floor_pp = cfg.get("halve_market_min_slippage_pp", 0.005)
        spread_now = (state.get("last_spreads") or {}).get(sym)
        spread_cap = cfg.get("halve_market_max_spread", 0.02)
        adverse_pp = cap_pp = None
        if ref_mid and mid_now:
            cap_pp = max(slip_rel * ref_mid, slip_floor_pp)
            adverse_pp = ref_mid - mid_now  # sell halve: mid down is bad
        if mid_now is None:
            log(f"HALVE {sym}: market retry SKIPPED, no current mid to judge slippage "
                f"against; waiting for wind-down, no unconditional market order (sec 5.1)")
            pending["market_deferred"] = True
            return 0
        if adverse_pp is not None and adverse_pp > cap_pp:
            floor_binds = abs(cap_pp - slip_floor_pp) < 1e-12
            log(f"HALVE {sym}: market retry SKIPPED, mid moved {adverse_pp:.4f} points "
                f"({adverse_pp / ref_mid:.1%} of ref) against us since halve start "
                f"(ref {ref_mid:.4f} -> now {mid_now:.4f}, cap {cap_pp:.4f} points"
                f"{' (floor binds)' if floor_binds else ''}); "
                f"waiting for wind-down, no unconditional market order (sec 5.1)")
            pending["market_deferred"] = True
            return 0
        if spread_now is not None and spread_now > spread_cap:
            log(f"HALVE {sym}: market retry SKIPPED, spread {spread_now:.3f} > cap "
                f"{spread_cap:.3f} (thin book); waiting for wind-down, "
                f"no unconditional market order (sec 5.1)")
            pending["market_deferred"] = True
            return 0
        ok = _close_leg(cfg, state, client, commit8, sym, pos, equity, 0.5, kind + "-market-retry",
                        dry_run, summary, save_fn, order_type="market")
        pending["market_tried"] = True
        if ok:
            state["halve_pending"].pop(sym, None)
            return 1
        if sym not in state.get("pending_clearance", []):
            state.setdefault("pending_clearance", []).append(sym)
        log(f"HALVE {sym}: market retry also did not fill; leg marked pending-clearance, "
            f"closed first at the next exit (sec 5.1). Halve failure does NOT halt the book.")
        return 1
    return 0


def _last_price(state, sym):
    rows = state.get("prices", {}).get(sym) or []
    return rows[-1][1] if rows else None


def _leg_d(state, sym, cfg):
    rows = [p for _, p in state.get("prices", {}).get(sym, [])]
    return signal_d(rows, cfg["fast_window"], cfg["slow_window"])


def _is_stale(state, sym, cfg, mid):
    pos = state.get("positions", {}).get(sym) or {}
    entry_ts = pos.get("entry_ts") or 0
    entry = pos.get("entry_mid") or mid
    age_h = (time.time() - entry_ts) / 3600 if entry_ts else 0
    return age_h > cfg["stale_hours"] and (mid / entry - 1) < cfg["stale_min_profit_frac"]


def _record_trade_result(state, exit_mid, entry_mid, kind):
    if kind == "loss":
        state["consecutive_losses"] = state.get("consecutive_losses", 0) + 1
    else:
        state["consecutive_losses"] = 0


def _portfolio_frac(positions, equity, mids):
    if not equity:
        return 0.0
    total = 0.0
    for sym, pos in positions.items():
        total += float(pos.get("qty") or 0) * mids.get(sym, 0.0)
    return total / equity


def _theme_frac(positions, theme, equity, mids):
    if not equity:
        return 0.0
    total = 0.0
    for sym, pos in positions.items():
        if pos.get("theme") == theme:
            total += float(pos.get("qty") or 0) * mids.get(sym, 0.0)
    return total / equity


def _fetch_prices(cfg, state, symbols, dry_run, summary):
    """Returns (mids, spreads, quote_ts). Dry-run: deterministic synthetic
    walk so the full flow can be exercised with no network and no orders.
    Live: CLOB /price BUY+SELL per token (section 4.1); gamma bestBid/bestAsk
    fallback; a symbol with no fresh price (>15 min) is skipped. Every leg's
    quote timestamp is recorded in state["quote_ts"] for the skew check."""
    mids, spreads, quote_ts = {}, {}, {}
    meta = state.get("picked_meta", {})
    gamma_map = None  # token -> gamma mid, built lazily only if CLOB fails

    def gamma_mid(token):
        nonlocal gamma_map
        if gamma_map is None:
            gamma_map = {}
            for m in fetch_gamma_markets(cfg["gamma_base_url"], limit=500):
                toks = gamma_tokens(m)
                if len(toks) != 2:
                    continue
                try:
                    bb, ba = float(m.get("bestBid")), float(m.get("bestAsk"))
                except (TypeError, ValueError):
                    continue
                for t in toks:
                    gamma_map[t] = (bb + ba) / 2.0
        return gamma_map.get(token)

    for sym in symbols:
        if dry_run:
            rows = state.get("prices", {}).get(sym, [])
            if rows:
                # Continue from the last reading: a steady +0.15%/cycle
                # drift so the +0.8% trigger is reachable once history
                # is long enough, without a price jump against seeded data.
                base = rows[-1][1]
            else:
                seed = int(hashlib.sha256(sym.encode()).hexdigest()[:8], 16)
                base = 0.25 + (seed % 400) / 1000.0
            n = len(rows)
            mid = base * (1 + 0.0015 + 0.0004 * math.sin(n / 6.0))
            mids[sym] = round(mid, 4)
            spreads[sym] = 0.005
            quote_ts[sym] = time.time()
            continue
        token = meta.get(sym, {}).get("token")
        if not token:
            continue
        price = fetch_price_mid(cfg["clob_base_url"], token)
        if price:
            mid, bid, ask, ts = price
            mids[sym] = mid
            spreads[sym] = ask - bid
            quote_ts[sym] = ts
            state["fallback_readings"][sym] = 0
            continue
        # gamma fallback (bestBid/bestAsk mid); >3 consecutive fallback
        # readings -> no new opens on this symbol today (section 4.1)
        state["fallback_readings"][sym] = state.get("fallback_readings", {}).get(sym, 0) + 1
        gm = gamma_mid(token)
        if gm is not None:
            mids[sym] = gm
            spreads[sym] = 0.01  # gamma spread unknown here; use cap value
            quote_ts[sym] = time.time()
            log(f"{sym}: CLOB /price failed, gamma fallback mid={gm:.4f} "
                f"(#{state['fallback_readings'][sym]})")
        else:
            log(f"{sym}: CLOB /price failed and no gamma fallback; skipped")
    state["quote_ts"] = dict(quote_ts)
    state["last_spreads"] = dict(spreads)  # basis threshold input (sec 5.2)
    # sell-side double check (section 2.3): YES bid + NO bid, logged
    return mids, spreads, quote_ts


def _maybe_topup(cfg, state, client, commit8, positions, equity, mids, dry_run, summary, now, save_fn=None,
                 signal_void: bool = False):
    """Fills top-up (section 6.1). Checkpoint 1: 2026-12-30 12:00 UTC,
    fills < 6 -> sell-half-rebuy-half on the strongest-signal held leg,
    at most 2 times. Checkpoint 2: 2027-01-01, fills < 10 -> 1 more time.
    Worst case this guarantees 9 fills from 3 legs + top-ups.
    No held legs -> skip and log, never open a leg just to top up (v0.3).
    A void-signal cycle or a halt never starts a top-up: the rebuy half is
    a new open, and top-ups stop with new opens (sec 5.2 basis halt)."""
    if signal_void:
        log("TOPUP: signal void this cycle; skipping fills top-up")
        return
    if state.get("halted_until") and now < parse_ts(state["halted_until"]):
        log("TOPUP: halted; skipping fills top-up (rebuy is a new open)")
        return
    if now < parse_ts(cfg["fills_checkpoint_1"]):
        return
    fills = state.get("fills_count", 0)
    if now >= parse_ts(cfg["fills_checkpoint_1"]) and fills < cfg["fills_checkpoint_1_min"] and state.get("topup_done", 0) < cfg["topup_max_times"]:
        _do_topup(cfg, state, client, commit8, positions, equity, mids, dry_run, summary, "checkpoint1", save_fn)
    elif now >= parse_ts(cfg["fills_checkpoint_2"]) and fills < cfg["fills_checkpoint_2_min"] and state.get("topup_done_2", 0) < cfg["topup_second_max_times"]:
        _do_topup(cfg, state, client, commit8, positions, equity, mids, dry_run, summary, "checkpoint2", save_fn)


def _do_topup(cfg, state, client, commit8, positions, equity, mids, dry_run, summary, which, save_fn=None):
    held = [(s, p) for s, p in positions.items() if float(p.get("qty") or 0) > 0]
    if not held:
        log(f"TOPUP {which}: no held leg to rotate; skipping")
        return
    best, best_d = None, None
    for sym, _ in held:
        d = _leg_d(state, sym, cfg)
        if d is not None and (best_d is None or d > best_d):
            best, best_d = sym, d
    sym = best or held[0][0]
    pos = positions[sym]
    log(f"TOPUP {which}: rotating half of strongest leg {sym} (d={best_d})")
    if _close_leg(cfg, state, client, commit8, sym, pos, equity, 0.5, f"topup-sell-{which}", dry_run, summary, save_fn):
        _open_leg(cfg, state, client, commit8, sym, _last_price(state, sym) or 0.5,
                  equity, 1, dry_run, summary, positions, save_fn)
        if which == "checkpoint1":
            state["topup_done"] = state.get("topup_done", 0) + 1
        else:
            state["topup_done_2"] = state.get("topup_done_2", 0) + 1


def _maybe_daily_summary(cfg, state, now):
    """Daily 00:10 UTC settlement: every order tag of the day + commit8,
    so a human can reconcile each order against /v1/orders (section 6.2)."""
    today = now.strftime("%Y-%m-%d")
    if now.hour != 0 or now.minute < 10 or state.get("last_summary_date") == today:
        return
    state["last_summary_date"] = today
    log(f"DAILY SUMMARY {today}: fills={state.get('fills_count', 0)} "
        f"tag_seq={state.get('tag_seq', 0)} day_pnl={state.get('daily_pnl', {}).get(today)}")
    for rec in state.get("orders_today", []):
        log(f"  ORDER {rec.get('ts')} {rec.get('tag')} {rec.get('side')} "
            f"{rec.get('symbol')} qty={rec.get('qty')} status={rec.get('status')}")


# -------------------------------------------------------------------- probe
def run_probe(cfg, state, commit8: str) -> int:
    """Probe mode: prints the 3-market x 2-session x 2-size basis probe
    matrix (section 5.2). NEVER places a real order; only prints.
    Run only on the coordinator's instruction in live use."""
    print("PROBE MODE -- prints only, no orders placed.")
    print("Matrix: 3 markets x 2 sessions x 2 sizes (small ~$25 notional, large ~$150 notional).")
    print("Per probe record: quote timestamp, spread, reference mid, fill price, partial fill.")
    print("Stop rule: |basis| > max(0.02, spread x 0.75) on 2 consecutive probes -> halt new opens.")
    print("Sell-side check: log YES bid + NO bid; > 1.01 with >= $500 depth each side is a real opportunity.")
    markets = (state.get("picked", {}).get("core") or ["<reselect first: run a normal cycle>"])[:3]
    for market in markets:
        for session in ("morning", "afternoon"):
            for size in (25, 150):
                print(f"  probe market={market} session={session} notional=${size} "
                      f"(would use market order for basis measurement; tag mf1.{commit8}.<n>)")
    print(f"basis_log entries so far: {len(state.get('basis_log', []))}")
    for row in state.get("basis_log", [])[-5:]:
        print(f"  basis {row}")
    return 0


# -------------------------------------------------------------- check-config
def check_config(cfg: dict, repo_dir: Path) -> list:
    problems = []
    def need(name, lo, hi):
        v = cfg.get(name)
        if not isinstance(v, (int, float)) or not (lo <= v <= hi):
            problems.append(f"{name}={v!r} out of [{lo}, {hi}]")
    need("signal_threshold", 0.001, 0.05)
    need("leg_target_frac", 0.005, 0.25)
    need("portfolio_max_frac", 0.05, 1.0)
    need("limit_offset", 0.0, 0.05)
    need("max_spread", 0.001, 0.1)
    need("halve_market_max_slippage_rel", 0.001, 0.5)
    need("halve_market_min_slippage_pp", 0.0001, 0.1)
    if cfg.get("fast_window", 0) >= cfg.get("slow_window", 0):
        problems.append("fast_window must be < slow_window")
    if cfg.get("leg_batch_frac", 0) * 2 != cfg.get("leg_target_frac", 0):
        problems.append("2 x leg_batch_frac must equal leg_target_frac")
    # v1.0 batching keys (optional: absent = pre-v1.0 defaults 2 / 1).
    # When present they must be consistent with leg_target_frac, so a
    # mis-typed batch size can never silently change leg size.
    if cfg.get("entry_batches") is not None:
        try:
            n = int(cfg["entry_batches"])
            if not (1 <= n <= 10):
                problems.append(f"entry_batches={cfg['entry_batches']!r} out of [1, 10]")
            elif cfg.get("leg_entry_batch_frac") is not None:
                if abs(n * float(cfg["leg_entry_batch_frac"]) - float(cfg.get("leg_target_frac", 0))) > 1e-9:
                    problems.append(f"entry_batches x leg_entry_batch_frac ({n} x {cfg['leg_entry_batch_frac']}) "
                                    f"must equal leg_target_frac ({cfg.get('leg_target_frac')})")
        except (TypeError, ValueError):
            problems.append(f"entry_batches={cfg.get('entry_batches')!r} is not an integer")
    if cfg.get("exit_batches") is not None:
        try:
            n = int(cfg["exit_batches"])
            if not (1 <= n <= 10):
                problems.append(f"exit_batches={cfg['exit_batches']!r} out of [1, 10]")
        except (TypeError, ValueError):
            problems.append(f"exit_batches={cfg.get('exit_batches')!r} is not an integer")
    if cfg.get("exit_batch_gap_min_sec") is not None:
        try:
            if int(cfg["exit_batch_gap_min_sec"]) < 0:
                problems.append("exit_batch_gap_min_sec must be >= 0")
        except (TypeError, ValueError):
            problems.append(f"exit_batch_gap_min_sec={cfg.get('exit_batch_gap_min_sec')!r} is not an integer")
    if not (cfg.get("new_position_price_low", 0) < cfg.get("new_position_price_high", 0)):
        problems.append("new-position price band inverted")
    for key in ("fills_checkpoint_1", "wind_down_start", "last_entry_cutoff"):
        try:
            parse_ts(cfg[key])
        except Exception:
            problems.append(f"{key} is not a valid ISO timestamp")
    if not (repo_dir / "PREDICTED.json").exists():
        problems.append("PREDICTED.json missing from repo root")
    return problems


# ---------------------------------------------------------------------- main
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Northstar Forecast prediction-market bot")
    ap.add_argument("--config", default=None)
    ap.add_argument("--state", default=None)
    ap.add_argument("--dry-run", action="store_true", help="simulate orders, send no POST")
    ap.add_argument("--check-config", action="store_true")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--once", action="store_true", default=True)
    args = ap.parse_args(argv)

    repo_dir = Path(__file__).resolve().parent
    cfg_path = Path(args.config) if args.config else repo_dir / "config.json"
    try:
        cfg = load_json_file(cfg_path)
    except Exception as exc:
        print(f"cannot read config {cfg_path}: {exc}", file=sys.stderr)
        return 2
    if args.check_config:
        problems = check_config(cfg, repo_dir)
        if problems:
            for p in problems:
                print(f"CONFIG FAIL: {p}")
            return 1
        print("CONFIG OK")
        return 0

    state_path = Path(os.path.expanduser(args.state or cfg.get("state_path", "")))
    store = StateStore(state_path)
    state = store.data
    commit8 = read_commit8(repo_dir, cfg)
    state["config_snapshot"] = {"commit8": commit8, "fast": cfg["fast_window"],
                                "slow": cfg["slow_window"], "threshold": cfg["signal_threshold"]}

    if args.probe:
        return run_probe(cfg, state, commit8)

    api_key = os.environ.get("CT_API_KEY", "")
    if not args.dry_run and not api_key:
        print("CT_API_KEY is required for live mode (never commit it)", file=sys.stderr)
        return 2
    client = PredictedClient(cfg.get("api_base_url", "https://api.predicted.gg"),
                             api_key or "dry-run-no-key", args.dry_run)
    with CycleLock(state_path) as lock:
        if not lock.acquired:
            return 0
        try:
            summary = run_cycle(cfg, state, client, commit8, dry_run=args.dry_run, save_fn=store.save)
        except Exception as exc:
            log(f"cycle error: {exc}")
            store.save()
            return 1
    store.save()
    log(f"cycle done: actions={summary.get('actions')} orders={summary.get('orders')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
