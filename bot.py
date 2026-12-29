"""Senja Steady Options — defined-risk debit-spread bot for predicted.gg.

Race: predicted-options-all-week-01 (options only, five NYSE sessions,
MPPM gamma=10). Gamma=10 punishes variance hard, so this bot never sells
naked options and never buys far-OTM lottery tickets. Every position is a
vertical debit spread (long near-the-money leg, short leg ~2.5% away in
the signal direction): max loss is the debit paid, max gain is the strike
width minus debit. Premium at risk is staged in tranches across sessions
and capped as a share of equity, with a drawdown brake and a hard flatten
before the deadline.

Universe: SPY and QQQ listed options (regular NYSE session only, which
also puts the window on the NYSE trading-day grid) plus small Deribit
BTC/ETH option spreads that can trade around the clock.

Signals: vol-normalized trend (5d/20d for US underlyings from Yahoo daily
closes, 24h fade + 168h trend for crypto from Kraken hourly closes).
Option values are estimated with Black-Scholes at a realized-vol proxy
because predicted.gg serves no quotes; orders are market orders and the
venue's own spread rules decide fills.

Every race order is tagged client_order_id mf1.<commit8>.<n>.
Stdlib only. Secrets come from the environment, never from this repo.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import time
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("CT_API_KEY", "")
COMMIT8 = os.environ.get("RACE_COMMIT8", "00000000")
STATE_PATH = Path(os.environ.get("STATE_PATH", "options-bot-state.json"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "600"))
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_AT = datetime(2027, 1, 4, 20, 15, tzinfo=timezone.utc)
US_EXPIRY = date(2027, 1, 15)
NYSE_HOLIDAYS = {date(2027, 1, 1)}

# Per-tranche premium budget (share of equity) and staging rules.
US_TRANCHE = 0.020
CRYPTO_TRANCHE = 0.010
MAX_PREMIUM_AT_RISK = 0.10
SIGNAL_THRESHOLD = 0.15
MAX_TRANCHES = 2
SPREAD_WIDTH_PCT = 0.025
TAKE_PROFIT_OF_WIDTH = 0.65
STOP_LOSS_OF_DEBIT = 0.45
DD_NO_ADD = 0.03
DD_HALVE = 0.05
DD_FLATTEN = 0.07


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def http_json(url: str, payload: dict | None = None, auth: bool = False) -> dict:
    headers = {"User-Agent": "senja-steady-options/1.0"}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = f"Bearer {API_KEY}"
    last_exc: Exception | None = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except Exception as exc:  # truncated reads happen; retry reads only
            last_exc = exc
            if payload is not None:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"GET failed after retries: {url}: {last_exc}")


def api(path: str, payload: dict | None = None) -> dict:
    return http_json(API + path, payload, auth=True)


# ---------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text())
    return {"seq": 0, "peak_equity": 0.0, "spreads": [], "fills_seen": 0}


def save_state(state: dict) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_PATH)
    os.chmod(STATE_PATH, 0o600)


# ---------------------------------------------------------------- feeds
def yahoo_daily(symbol: str) -> tuple[float, list[float]]:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?range=3mo&interval=1d")
    d = http_json(url)
    result = d["chart"]["result"][0]
    closes = [c for c in result["indicators"]["quote"][0]["close"] if c]
    spot = float(result["meta"]["regularMarketPrice"])
    return spot, closes


def kraken_hourly(pair: str) -> tuple[float, list[float]]:
    d = http_json(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval=60")
    rows = next(iter(d["result"].values()))
    closes = [float(r[4]) for r in rows]
    return closes[-1], closes


def realized_vol(closes: list[float], periods_per_year: float) -> float:
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))
            if closes[i - 1] > 0]
    if len(rets) < 5:
        return 0.20
    return max(0.08, statistics.pstdev(rets[-30:]) * math.sqrt(periods_per_year))


def us_signal(symbol: str) -> dict:
    spot, closes = yahoo_daily(symbol)
    vol = realized_vol(closes, 252)
    daily_vol = vol / math.sqrt(252)

    def z(days: int) -> float:
        if len(closes) <= days:
            return 0.0
        return math.log(closes[-1] / closes[-1 - days]) / (daily_vol * math.sqrt(days))

    score = 0.6 * z(5) + 0.4 * z(20)
    return {"underlying": symbol, "spot": spot, "vol": max(vol, 0.12),
            "score": score, "venue": "us"}


def crypto_signal(name: str, pair: str) -> dict:
    spot, closes = kraken_hourly(pair)
    vol = realized_vol(closes, 24 * 365)
    hourly_vol = vol / math.sqrt(24 * 365)

    def z(hours: int) -> float:
        if len(closes) <= hours:
            return 0.0
        return math.log(closes[-1] / closes[-1 - hours]) / (hourly_vol * math.sqrt(hours))

    # Fade the last day, respect the week trend (the mix that survived
    # multi-window checks in our earlier crypto/forex races).
    score = -0.55 * z(24) + 0.45 * z(168)
    return {"underlying": name, "spot": spot, "vol": max(vol, 0.40),
            "score": score, "venue": "deribit"}


# ---------------------------------------------------------------- pricing
def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_price(spot: float, strike: float, years: float, vol: float,
             kind: str) -> float:
    if years <= 0 or vol <= 0:
        return max(0.0, spot - strike) if kind == "call" else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + 0.5 * vol * vol * years) / (vol * math.sqrt(years))
    d2 = d1 - vol * math.sqrt(years)
    if kind == "call":
        return spot * norm_cdf(d1) - strike * norm_cdf(d2)
    return strike * norm_cdf(-d2) - spot * norm_cdf(-d1)


def years_to(expiry: date) -> float:
    end = datetime(expiry.year, expiry.month, expiry.day, 21, 0,
                   tzinfo=timezone.utc)
    return max(0.0, (end - datetime.now(timezone.utc)).total_seconds()) / (365.25 * 86400)


# ---------------------------------------------------------------- contracts
# Symbols are constructed directly: the instruments endpoint returns very
# large pages (copy-route metadata per contract) that truncate over this
# connection, while the naming schemes are deterministic. US listed:
# OCC symbol, $1 strikes near the money for SPY/QQQ. Deribit: 8JAN27
# expiry, BTC strikes in $1,000 steps, ETH in $50 steps. If the venue
# refuses a constructed symbol, open_spread retries neighbouring strikes.
DERIBIT_EXPIRY = date(2027, 1, 8)
DERIBIT_EXPIRY_TAG = "8JAN27"


def us_symbol(underlying: str, expiry: date, kind: str, strike: float) -> str:
    letter = "C" if kind == "call" else "P"
    return f"{underlying}{expiry.strftime('%y%m%d')}{letter}{int(round(strike * 1000)):08d}"


def deribit_symbol(underlying: str, kind: str, strike: float) -> str:
    letter = "C" if kind == "call" else "P"
    return f"{underlying}_USDC-{DERIBIT_EXPIRY_TAG}-{int(round(strike))}-{letter}"


def round_to(value: float, step: float) -> float:
    return round(value / step) * step


# ---------------------------------------------------------------- orders
def place_order(state: dict, symbol: str, side: str, qty: str) -> dict | None:
    state["seq"] += 1
    tag = f"mf1.{COMMIT8}.{state['seq']}"
    save_state(state)  # persist seq before sending so tags never repeat
    payload = {"asset_class": "option", "symbol": symbol, "side": side,
               "type": "market", "qty": qty, "time_in_force": "day",
               "client_order_id": tag}
    if DRY_RUN:
        log(f"DRY {side} {qty} {symbol} tag={tag}")
        return {"status": "dry", "filled_qty": qty}
    try:
        res = api("/v1/orders", payload)
    except Exception as exc:  # venue refusal is not a fill; log and move on
        log(f"order refused {side} {qty} {symbol} tag={tag}: {exc}")
        return None
    order = res.get("order", res)
    log(f"order {side} {qty} {symbol} tag={tag} status={order.get('status')} "
        f"filled={order.get('filled_qty')}")
    return order


def positions() -> dict[str, float]:
    d = api("/v1/positions")
    out = {}
    for it in d.get("items", []):
        out[it["symbol"]] = float(it.get("qty") or 0)
    return out


def account_equity() -> float:
    return float(api("/v1/account").get("equity") or 0)


# ---------------------------------------------------------------- session
def nyse_open(now: datetime) -> bool:
    if now.weekday() >= 5 or now.date() in NYSE_HOLIDAYS:
        return False
    start = datetime.combine(now.date(), dtime(14, 30), tzinfo=timezone.utc)
    # Dec 31 is an early-close session; stop opening new US spreads at 18:00Z.
    end_h = 18 if now.date() == date(2026, 12, 31) else 21
    end = datetime.combine(now.date(), dtime(end_h, 0), tzinfo=timezone.utc)
    return start <= now < end


# ---------------------------------------------------------------- spreads
def open_spread(state: dict, sig: dict, equity: float) -> None:
    direction = 1 if sig["score"] >= 0 else -1
    kind = "call" if direction > 0 else "put"
    spot, vol = sig["spot"], sig["vol"]
    if sig["venue"] == "us":
        expiry, multiplier, step, min_qty = US_EXPIRY, 100.0, 1.0, 1.0
        budget = US_TRANCHE * equity
        strike_step = 1.0
        make_symbol = lambda k: us_symbol(sig["underlying"], expiry, kind, k)
    else:
        expiry, multiplier = DERIBIT_EXPIRY, 1.0
        step, min_qty = (0.01, 0.01) if sig["underlying"] == "BTC" else (0.1, 0.1)
        budget = CRYPTO_TRANCHE * equity
        strike_step = 1000.0 if sig["underlying"] == "BTC" else 50.0
        make_symbol = lambda k: deribit_symbol(sig["underlying"], kind, k)
    long_strike = round_to(spot * (1 - 0.002 * direction), strike_step)
    short_strike = round_to(spot * (1 + SPREAD_WIDTH_PCT * direction), strike_step)
    if short_strike == long_strike:
        short_strike += strike_step * direction
    long_leg = (long_strike, make_symbol(long_strike))
    short_leg = (short_strike, make_symbol(short_strike))
    years = years_to(expiry)
    debit = (bs_price(spot, long_leg[0], years, vol, kind)
             - bs_price(spot, short_leg[0], years, vol, kind))
    width = abs(short_leg[0] - long_leg[0])
    if debit <= 0.05 * width or debit >= 0.85 * width:
        log(f"skip {sig['underlying']}: est debit {debit:.2f} vs width {width:.2f}")
        return
    qty = math.floor(budget / (debit * multiplier) / step) * step
    qty = round(qty, 2)
    if qty < min_qty:
        qty = min_qty
    # One order may open at most 25% of equity; our budget is far below.
    qty_text = f"{qty:.2f}".rstrip("0").rstrip(".") if step < 1 else f"{int(qty)}"
    est_cost = debit * multiplier * qty
    log(f"open {sig['underlying']} {kind} spread score={sig['score']:+.2f} "
        f"spot={spot:.2f} long={long_leg[1]} short={short_leg[1]} qty={qty_text} "
        f"est_debit=${est_cost:.0f}")
    order = None
    for offset in (0.0, strike_step, -strike_step):
        if offset:
            long_leg = (long_strike + offset, make_symbol(long_strike + offset))
            short_leg = (short_strike + offset, make_symbol(short_strike + offset))
            log(f"retry {sig['underlying']} shifted strikes long={long_leg[1]}")
        order = place_order(state, long_leg[1], "buy", qty_text)
        if order:
            break
    if not order:
        return
    spread = {"underlying": sig["underlying"], "venue": sig["venue"],
              "kind": kind, "direction": direction, "expiry": expiry.isoformat(),
              "long_symbol": long_leg[1], "long_strike": long_leg[0],
              "short_symbol": short_leg[1], "short_strike": short_leg[0],
              "qty": qty, "qty_text": qty_text, "est_debit": est_cost,
              "width": width, "multiplier": multiplier,
              "opened": datetime.now(timezone.utc).isoformat(),
              "short_placed": False, "closed": False}
    state["spreads"].append(spread)
    save_state(state)
    # Short leg only after the long leg is on, so the pair is defined-risk.
    time.sleep(5)
    if place_order(state, short_leg[1], "sell", qty_text):
        spread["short_placed"] = True
        save_state(state)


def close_spread(state: dict, spread: dict, reason: str) -> None:
    log(f"close {spread['underlying']} {spread['kind']} spread: {reason}")
    # Buy back the short leg first, then sell the long leg.
    if spread.get("short_placed"):
        place_order(state, spread["short_symbol"], "buy", spread["qty_text"])
    place_order(state, spread["long_symbol"], "sell", spread["qty_text"])
    spread["closed"] = True
    save_state(state)


def spread_value(spread: dict, spot: float, vol: float) -> float:
    years = years_to(date.fromisoformat(spread["expiry"]))
    per_unit = (bs_price(spot, spread["long_strike"], years, vol, spread["kind"])
                - bs_price(spot, spread["short_strike"], years, vol, spread["kind"]))
    return per_unit * spread["multiplier"] * spread["qty"]


def premium_at_risk(state: dict) -> float:
    return sum(s["est_debit"] for s in state["spreads"] if not s["closed"])


# ---------------------------------------------------------------- main loop
def cycle(state: dict) -> None:
    now = datetime.now(timezone.utc)
    equity = account_equity()
    state["peak_equity"] = max(state["peak_equity"], equity)
    drawdown = 1 - equity / state["peak_equity"] if state["peak_equity"] else 0.0
    signals = {}
    for sym in ("SPY", "QQQ"):
        try:
            signals[sym] = us_signal(sym)
        except Exception as exc:
            log(f"signal failed {sym}: {exc}")
    for name, pair in (("BTC", "XBTUSD"), ("ETH", "ETHUSD")):
        try:
            signals[name] = crypto_signal(name, pair)
        except Exception as exc:
            log(f"signal failed {name}: {exc}")
    log(f"equity=${equity:.0f} dd={drawdown:.2%} premium_at_risk="
        f"${premium_at_risk(state):.0f} " +
        " ".join(f"{k}:{v['score']:+.2f}@{v['spot']:.0f}" for k, v in signals.items()))

    open_spreads = [s for s in state["spreads"] if not s["closed"]]

    # Hard flatten before the deadline, and the drawdown brake.
    if now >= FLATTEN_AT or drawdown >= DD_FLATTEN:
        for spread in open_spreads:
            if spread["venue"] == "us" and not nyse_open(now) and now < DEADLINE:
                continue  # wait for the session; Deribit closes any time
            close_spread(state, spread, "flatten" if now >= FLATTEN_AT else "dd-brake")
        return
    if drawdown >= DD_HALVE and open_spreads:
        close_spread(state, open_spreads[-1], "dd-halve")
        open_spreads = [s for s in state["spreads"] if not s["closed"]]

    # Manage open spreads: take profit, stop loss, signal flip, retry shorts.
    for spread in open_spreads:
        sig = signals.get(spread["underlying"])
        if not sig:
            continue
        if not spread["short_placed"]:
            if place_order(state, spread["short_symbol"], "sell", spread["qty_text"]):
                spread["short_placed"] = True
                save_state(state)
            continue
        value = spread_value(spread, sig["spot"], sig["vol"])
        max_gain = spread["width"] * spread["multiplier"] * spread["qty"]
        if value >= TAKE_PROFIT_OF_WIDTH * max_gain:
            close_spread(state, spread, f"take-profit value=${value:.0f}")
        elif value <= (1 - STOP_LOSS_OF_DEBIT) * spread["est_debit"]:
            close_spread(state, spread, f"stop-loss value=${value:.0f}")
        elif sig["score"] * spread["direction"] < -1.2:
            close_spread(state, spread, f"signal flip score={sig['score']:+.2f}")

    # Open new tranches, staged: at most one new spread per underlying per
    # UTC day, premium cap, no adds into a drawdown.
    if drawdown >= DD_NO_ADD:
        log("drawdown brake: no new tranches")
        return
    today = now.date().isoformat()
    # Always-in core: if nothing is on by the Dec 30 session, the strongest
    # signal trades regardless of threshold — sitting in cash scores par
    # at best and cannot reach the 10-fill gate.
    forced = None
    if not open_spreads and now >= datetime(2026, 12, 30, 14, 30,
                                            tzinfo=timezone.utc) and signals:
        forced = max(signals, key=lambda k: abs(signals[k]["score"]))
    for name, sig in signals.items():
        if abs(sig["score"]) < SIGNAL_THRESHOLD and name != forced:
            continue
        if sig["venue"] == "us" and not nyse_open(now):
            continue
        mine = [s for s in state["spreads"] if s["underlying"] == name]
        if len(mine) >= MAX_TRANCHES:
            continue
        if any(s["opened"][:10] == today for s in mine):
            continue
        if premium_at_risk(state) >= MAX_PREMIUM_AT_RISK * equity:
            log("premium-at-risk cap reached")
            break
        open_spread(state, sig, equity)


def main() -> None:
    if not API_KEY:
        raise SystemExit("CT_API_KEY is required")
    state = load_state()
    log(f"start commit8={COMMIT8} poll={POLL_SECONDS}s dry={DRY_RUN} "
        f"deadline={DEADLINE.isoformat()}")
    while datetime.now(timezone.utc) < DEADLINE + timedelta(minutes=30):
        try:
            cycle(state)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if datetime.now(timezone.utc) >= FLATTEN_AT and \
                all(s["closed"] for s in state["spreads"]):
            log("flat before deadline; exiting")
            return
        time.sleep(POLL_SECONDS)
    log("deadline passed; exiting")


if __name__ == "__main__":
    main()
