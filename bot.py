"""Solstice Steady Equity Desk: live US equities bot for predicted.gg.

Five NYSE sessions (23, 24 early close, 28, 29, 30 Dec 2026), scored by
annualized MPPM at gamma 10 over the five daily splits. Gamma 10 charges
roughly (gamma / 2) * sigma^2 for variance, so this desk sizes for steady
return, never leverage or lottery variance.

What the desk's own homework said (15 years of SPY daily bars, rolling
5-day windows, MPPM gamma 10): mean score peaks near 50-65% constant
long exposure and falls at 100%; the overnight leg (prev close to open)
earned more per day than the intraday leg at lower volatility, and
year-end windows were stronger than average. So unlike a flat-by-close
intraday bot, this one carries a reduced book overnight and only goes
flat for the final deadline, when the window snapshot is read.

Mechanics:
  * Basket SPY/QQQ/DIA/IWM/XLF, weights below, no single-name jump risk.
  * Intraday trend score -3..+3 from SPY+QQQ 5-minute bars (price vs
    VWAP, EMA9 vs EMA21, return since open, gap vs previous close).
  * Exposure ladder 70/55/40/25/10/-5/-20% by score, scaled down when
    realized intraday volatility is high, moved in tranches.
  * Into the close the book trims to an overnight carry target: 45% on
    a non-negative score, 20% at -1, flat at -2 or worse.
  * Hard daily stop: -0.40% on the day flattens and halts until the
    next session (a bad day must not become a ruinous split; a fresh
    day still gets to trade).
  * Final session: flatten from 20:40 UTC on 30 Dec, ahead of the
    21:00 UTC close and the 22:13 UTC deadline reading.
  * Probe basket on the first session so the >=10 window fills gate
    never depends on the signal; every race order is tagged
    mf1.<commit8>.<n> for repo-to-tape attribution.

predicted.gg serves no quotes, so prices come from a public chart feed;
orders, positions, account and the session clock come from the venue.
State (order counter, per-day start equity, halted day, probed flag)
persists in JSON so a restart resumes instead of double-trading, and
the counter is re-synced from venue orders on startup.

Environment (never commit the key):
  CT_API_KEY                    predicted.gg agent API key, or
  PREDICTED_CREDENTIALS_FILE    JSON file holding {"api_key": ...}
  RACE_COMMIT8                  first 8 hex chars of the submitted commit
Optional:
  PREDICTED_API_URL             default https://api.predicted.gg
  BOT_STATE_FILE                default ./bot-state.json
  BOT_POLL_SEC                  seconds between ticks (default 180)
Flags:
  --dry-run                     decide and log, place no orders
  --once                        run a single tick and exit
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import http.client
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

USER_AGENT = "solstice-steady-equity-desk/1.0 (predicted.gg paper trading bot)"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# Broad market first, growth second, then blue-chip, small-cap and
# financials for breadth. Weights sum to 1.0 of deployed exposure.
BASKET = {"SPY": 0.40, "QQQ": 0.25, "DIA": 0.10, "IWM": 0.10, "XLF": 0.15}

# Intraday ladder. Neutral still carries 25%: unconditional equity drift
# is positive and the gamma-10 variance charge at that size is small.
# Confirmed downtrend goes modestly short rather than sitting in cash.
EXPOSURE_BY_SCORE = {3: 0.70, 2: 0.55, 1: 0.40, 0: 0.25, -1: 0.10, -2: -0.05, -3: -0.20}
MAX_EXPOSURE = 0.70
MIN_EXPOSURE = -0.20

# Overnight carry by closing score: the overnight leg historically
# carries the drift, but a gap against a confirmed downtrend is exactly
# the fat left tail MPPM gamma 10 punishes, so carry shrinks fast.
OVERNIGHT_BY_SCORE = {3: 0.45, 2: 0.45, 1: 0.45, 0: 0.45, -1: 0.20, -2: 0.0, -3: 0.0}

PROBE_NOTIONAL = 200.0        # per leg, first session only
MIN_TRADE_NOTIONAL = 250.0    # ignore dust rebalances
MAX_STEP_FRACTION = 0.60      # move at most this share of the gap per tick
DAILY_STOP_FRACTION = -0.004  # flatten + halt for the day at -0.40%
PROFIT_LOCK_FRACTION = 0.006  # trim above +0.60% on the day if trend fades
CLOSE_TRIM_MINUTES = 25       # start trimming to overnight carry this early
FINAL_FLATTEN_AT = datetime(2026, 12, 30, 20, 40, tzinfo=timezone.utc)
RACE_END = datetime(2026, 12, 30, 22, 13, tzinfo=timezone.utc)


def clamp_exposure(target: float) -> float:
    return max(MIN_EXPOSURE, min(MAX_EXPOSURE, target))


def overnight_target(score: int) -> float:
    return OVERNIGHT_BY_SCORE[max(-3, min(3, score))]


def vol_scale(annualized_vol: float) -> float:
    """Shrink exposure when realized vol is elevated (gamma-10 charge)."""
    if annualized_vol > 0.35:
        return 0.50
    if annualized_vol > 0.25:
        return 0.70
    if annualized_vol > 0.18:
        return 0.85
    return 1.00


def log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    cred_file = os.environ.get("PREDICTED_CREDENTIALS_FILE", "").strip()
    if cred_file:
        data = json.loads(Path(cred_file).read_text(encoding="utf-8"))
        key = str(data.get("api_key", "")).strip()
        if key:
            return key
    raise RuntimeError("Set CT_API_KEY or PREDICTED_CREDENTIALS_FILE")


class Venue:
    """Thin predicted.gg HTTP client with retry on transient failures."""

    def __init__(self, base_url: str, api_key: str, dry_run: bool = False):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.dry_run = dry_run

    def call(self, method: str, path: str, payload: dict | None = None) -> dict:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(4):
            request = urllib.request.Request(
                f"{self.base_url}{path}",
                data=data,
                method=method,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.api_key}",
                    "User-Agent": USER_AGENT,
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=45) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code in (429, 500, 502, 503, 504) and attempt < 3:
                    wait = min(30, 2 ** attempt * 3)
                    log(f"HTTP {exc.code} {path}; retrying in {wait}s")
                    time.sleep(wait)
                    last_error = RuntimeError(f"HTTP {exc.code} {path}: {body[:300]}")
                    continue
                raise RuntimeError(f"HTTP {exc.code} {path}: {body[:300]}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    http.client.HTTPException) as exc:
                if attempt < 3:
                    wait = min(30, 2 ** attempt * 3)
                    log(f"network error on {path} ({exc}); retrying in {wait}s")
                    time.sleep(wait)
                    last_error = exc
                    continue
                raise
        raise RuntimeError(f"giving up on {path}: {last_error}")

    def account(self) -> dict:
        return self.call("GET", "/v1/account")

    def positions(self) -> dict[str, dict]:
        doc = self.call("GET", "/v1/positions")
        return {str(item["symbol"]): item for item in doc.get("items", [])}

    def clock(self) -> dict:
        return self.call("GET", "/v1/clock")

    def orders(self) -> list[dict]:
        doc = self.call("GET", "/v1/orders?limit=500")
        return list(doc.get("items", []))

    def place(self, payload: dict) -> dict:
        if self.dry_run:
            log(f"DRY-RUN order {json.dumps(payload)}")
            return {"order": {"status": "dry-run"}, "receipt": {}}
        return self.call("POST", "/v1/orders", payload)


def yahoo_bars(symbol: str) -> tuple[list[dict], float | None]:
    """Today's 5-minute regular-session bars plus previous close."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=5m&range=2d&includePrePost=false"
    )
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=30) as response:
        doc = json.loads(response.read().decode("utf-8"))
    result = doc["chart"]["result"][0]
    meta = result.get("meta") or {}
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
    stamps = result.get("timestamp") or []
    quote = result["indicators"]["quote"][0]
    # Keep only the latest session's bars (same UTC date as the last bar;
    # NYSE regular hours never cross a UTC midnight).
    bars = []
    if stamps:
        last_day = datetime.fromtimestamp(stamps[-1], timezone.utc).date()
        for i, stamp in enumerate(stamps):
            if datetime.fromtimestamp(stamp, timezone.utc).date() != last_day:
                continue
            close = quote["close"][i]
            if close is None:
                continue
            bars.append({
                "t": stamp,
                "open": quote["open"][i] or close,
                "high": quote["high"][i] or close,
                "low": quote["low"][i] or close,
                "close": close,
                "volume": quote["volume"][i] or 0,
            })
    return bars, (float(prev_close) if prev_close else None)


def ema(values: list[float], span: int) -> float:
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def realized_vol(bars: list[dict]) -> float:
    """Annualized vol from 5-minute log returns (78 bars per session)."""
    closes = [bar["close"] for bar in bars]
    if len(closes) < 6:
        return 0.0
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(1, len(rets) - 1)
    return math.sqrt(var * 78 * 252)


def trend_score(bars: list[dict], prev_close: float | None) -> tuple[int, dict]:
    """Score intraday trend -3..+3; thin early bars lean on the gap."""
    if len(bars) < 4:
        if bars and prev_close:
            gap = bars[-1]["close"] / prev_close - 1.0
            score = 1 if gap > 0.002 else (-1 if gap < -0.002 else 0)
            return score, {"bars": len(bars), "gap_pct": round(gap * 100, 3)}
        return 0, {"bars": len(bars)}
    closes = [bar["close"] for bar in bars]
    last = closes[-1]
    total_volume = sum(bar["volume"] for bar in bars)
    if total_volume > 0:
        vwap = (
            sum((b["high"] + b["low"] + b["close"]) / 3.0 * b["volume"] for b in bars)
            / total_volume
        )
    else:
        vwap = sum(closes) / len(closes)
    fast, slow = ema(closes, 9), ema(closes, 21)
    ret_open = last / bars[0]["open"] - 1.0
    score = 0
    if last > vwap * 1.0002:
        score += 1
    elif last < vwap * 0.9998:
        score -= 1
    if fast > slow * 1.0002:
        score += 1
    elif fast < slow * 0.9998:
        score -= 1
    if ret_open > 0.0015:
        score += 1
    elif ret_open < -0.0015:
        score -= 1
    detail = {
        "bars": len(bars), "last": round(last, 2), "vwap": round(vwap, 2),
        "ema9": round(fast, 2), "ema21": round(slow, 2),
        "ret_open_pct": round(ret_open * 100, 3),
        "vol_ann_pct": round(realized_vol(bars) * 100, 1),
    }
    return max(-3, min(3, score)), detail


def combined_signal() -> tuple[int, dict, dict[str, float], float]:
    """Blend SPY (60%) and QQQ (40%) trend; prices for every basket leg."""
    scores: dict[str, int] = {}
    details: dict[str, dict] = {}
    prices: dict[str, float] = {}
    vol = 0.0
    for symbol in BASKET:
        try:
            bars, prev_close = yahoo_bars(symbol)
        except Exception as exc:  # noqa: BLE001 - feed is best effort
            log(f"price feed failed for {symbol}: {exc}")
            continue
        if bars:
            prices[symbol] = bars[-1]["close"]
        if symbol in ("SPY", "QQQ"):
            score, detail = trend_score(bars, prev_close)
            scores[symbol] = score
            details[symbol] = detail
            if symbol == "SPY":
                vol = realized_vol(bars)
    if not scores:
        return 0, {"feed": "unavailable"}, prices, vol
    blended = round(0.6 * scores.get("SPY", 0) + 0.4 * scores.get("QQQ", 0))
    return max(-3, min(3, blended)), details, prices, vol


class Bot:
    def __init__(self, venue: Venue, commit8: str, state_path: Path):
        self.venue = venue
        self.commit8 = commit8
        self.state_path = state_path
        self.state = self._load_state()

    def _load_state(self) -> dict:
        if self.state_path.exists():
            try:
                return json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        return {"seq": 0, "day": None, "day_start_equity": None,
                "halted_day": None, "probed": False}

    def save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)

    def sync_seq_from_venue(self) -> None:
        """Never reuse an order counter the venue already accepted."""
        prefix = f"mf1.{self.commit8}."
        highest = int(self.state.get("seq", 0))
        try:
            for order in self.venue.orders():
                client_id = str(order.get("client_order_id", ""))
                if client_id.startswith(prefix) and client_id[len(prefix):].isdigit():
                    highest = max(highest, int(client_id[len(prefix):]))
        except Exception as exc:  # noqa: BLE001
            log(f"could not sync order counter: {exc}")
        self.state["seq"] = highest
        self.save_state()
        log(f"order counter synced at {highest}")

    def next_client_id(self) -> str:
        self.state["seq"] = int(self.state.get("seq", 0)) + 1
        self.save_state()
        return f"mf1.{self.commit8}.{self.state['seq']}"

    def place_market(self, symbol: str, side: str, notional: float, price: float) -> None:
        payload: dict = {
            "client_order_id": self.next_client_id(),
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "time_in_force": "day",
        }
        if side == "buy":
            payload["notional"] = f"{notional:.2f}"
            size = f"${notional:,.0f}"
        else:
            qty = notional / price if price > 0 else 0.0
            if qty <= 0:
                return
            payload["qty"] = f"{qty:.6f}"
            size = f"{qty:.4f} sh (~${notional:,.0f})"
        accepted = self.venue.place(payload)
        order = accepted.get("order", {})
        log(f"{side.upper()} {size} {symbol} id={payload['client_order_id']} "
            f"status={order.get('status', 'accepted')}")

    def probe(self, prices: dict[str, float]) -> None:
        """Small opening basket so the fill count never depends on signal."""
        if self.state.get("probed"):
            return
        for symbol in BASKET:
            price = prices.get(symbol, 0.0)
            if price > 0:
                self.place_market(symbol, "buy", PROBE_NOTIONAL, price)
        self.state["probed"] = True
        self.save_state()

    def reconcile(self, target: float, equity: float,
                  positions: dict[str, dict], prices: dict[str, float],
                  full_step: bool = False) -> None:
        """Move each leg toward its target notional, in tranches."""
        for symbol, weight in BASKET.items():
            position = positions.get(symbol, {})
            qty = float(position.get("qty") or 0.0)
            mark = position.get("mark_price")
            price = float(mark) if mark else prices.get(symbol, 0.0)
            if price <= 0:
                log(f"no price for {symbol}; skipping leg")
                continue
            gap = equity * target * weight - qty * price
            if abs(gap) < MIN_TRADE_NOTIONAL:
                continue
            step = gap if full_step else gap * MAX_STEP_FRACTION
            if abs(step) < MIN_TRADE_NOTIONAL:
                step = math.copysign(MIN_TRADE_NOTIONAL, gap)
            if step > 0:
                self.place_market(symbol, "buy", step, price)
            else:
                self.place_market(symbol, "sell", abs(step), price)

    def flatten(self, positions: dict[str, dict], prices: dict[str, float]) -> bool:
        """Close every open leg; return True when the book is flat."""
        remaining = False
        for symbol, position in positions.items():
            qty = float(position.get("qty") or 0.0)
            if abs(qty) < 1e-9:
                continue
            remaining = True
            mark = position.get("mark_price")
            price = float(mark) if mark else prices.get(symbol, 0.0)
            if price <= 0:
                log(f"no price to flatten {symbol}; will retry")
                continue
            if qty > 0:
                self.place_market(symbol, "sell", qty * price, price)
            else:
                self.place_market(symbol, "buy", abs(qty) * price, price)
        return not remaining

    def stock_session(self) -> dict:
        for entry in self.venue.clock().get("classes", []):
            if entry.get("asset_class") == "stock":
                return entry
        return {}

    @staticmethod
    def parse_time(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return None

    def tick(self) -> str:
        """One decision cycle. Returns 'wait', 'trade' or 'done'."""
        now = datetime.now(timezone.utc)
        if now >= RACE_END:
            log("race window over; done")
            return "done"
        session = self.stock_session()
        takes_market = bool(session.get("takes_market_orders"))
        account = self.venue.account()
        equity = float(account.get("equity") or 0.0)
        if equity <= 0:
            raise RuntimeError("account equity unavailable")
        today = now.date().isoformat()
        if self.state.get("day") != today and takes_market:
            self.state["day"] = today
            self.state["day_start_equity"] = equity
            self.save_state()
            log(f"new session day {today}; start equity ${equity:,.2f}")
        day_start = float(self.state.get("day_start_equity") or equity)
        day_pnl = equity / day_start - 1.0
        positions = self.venue.positions()
        score, detail, prices, vol = combined_signal()
        log(f"equity=${equity:,.2f} day_pnl={day_pnl * 100:+.3f}% score={score} "
            f"vol_ann={vol * 100:.1f}% session={session.get('session')} "
            f"takes_market={takes_market} detail={json.dumps(detail)}")

        if now >= FINAL_FLATTEN_AT:
            if not takes_market:
                log("final flatten window, market closed; book as-is")
                return "done" if not positions else "wait"
            flat = self.flatten(positions, prices)
            log(f"final flatten: {'book flat' if flat else 'legs still open'}")
            return "done" if flat else "trade"

        if not takes_market:
            nxt = session.get("next_open")
            log(f"regular session not taking market orders; next_open={nxt}")
            return "wait"

        if day_pnl <= DAILY_STOP_FRACTION and self.state.get("halted_day") != today:
            log(f"daily stop hit at {day_pnl * 100:.3f}%; flattening, halted today")
            self.state["halted_day"] = today
            self.save_state()
        if self.state.get("halted_day") == today:
            flat = self.flatten(positions, prices)
            return "trade" if not flat else "wait"

        self.probe(prices)
        next_close = self.parse_time(session.get("next_close"))
        minutes_to_close = (
            (next_close - now).total_seconds() / 60.0 if next_close else 999.0
        )
        if minutes_to_close <= CLOSE_TRIM_MINUTES:
            target = overnight_target(score)
            log(f"{minutes_to_close:.0f}m to close; overnight carry target "
                f"{target:+.0%} (score {score})")
            positions = self.venue.positions()
            self.reconcile(target, equity, positions, prices, full_step=True)
            return "trade"

        target = clamp_exposure(EXPOSURE_BY_SCORE[score] * vol_scale(vol))
        if day_pnl >= PROFIT_LOCK_FRACTION and score <= 0:
            target = min(target, 0.15)
            log("profit lock: trend faded after a good day; trimming target")
        log(f"target gross exposure {target:+.0%} of equity "
            f"(ladder {EXPOSURE_BY_SCORE[score]:+.0%} x vol scale {vol_scale(vol):.2f})")
        positions = self.venue.positions()
        self.reconcile(target, equity, positions, prices)
        return "trade"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be 8 lowercase hex chars")
    base_url = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    state_path = Path(os.environ.get("BOT_STATE_FILE", "bot-state.json"))
    poll_sec = max(30, int(os.environ.get("BOT_POLL_SEC", "180")))

    venue = Venue(base_url, load_api_key(), dry_run=args.dry_run)
    bot = Bot(venue, commit8, state_path)
    log(f"starting bot commit8={commit8} poll={poll_sec}s dry_run={args.dry_run} "
        f"final_flatten={FINAL_FLATTEN_AT.isoformat()} race_end={RACE_END.isoformat()}")
    bot.sync_seq_from_venue()
    while True:
        try:
            outcome = bot.tick()
        except Exception as exc:  # noqa: BLE001 - keep the race alive
            log(f"tick error: {exc}")
            outcome = "trade"
        if args.once or outcome == "done":
            return 0
        time.sleep(poll_sec if outcome == "trade" else 60)


if __name__ == "__main__":
    raise SystemExit(main())
