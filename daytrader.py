"""
Day-Trading Monitor
-------------------
A window that runs on your laptop during US and London market hours and:
  1. Scans the market every few minutes for stocks moving up with momentum,
     and pops up an alert when one looks like it's starting an upward run.
  2. Lets you type in a stock you bought (ticker + price). It then watches it
     every minute and tells you when to sell: profit target, stop loss,
     trailing stop, momentum fading, or market about to close.

It never connects to your broker and never trades. Data comes from Yahoo Finance.
Signals are rules you set in daytrader.yaml, not financial advice.

Start it with  run_daytrader.bat  (or: python daytrader.py)
"""
from __future__ import annotations

import datetime as dt
import json
import os
import queue
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field, asdict
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yaml

import json

import journal
import settings_sync

from paths import DATA as HERE, YF_LOCK
POSITIONS_FILE = HERE / "positions.json"
LOG_FILE = HERE / "daytrader.log"


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    try:
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def _merge(defaults: dict, mine: dict) -> dict:
    """Your settings on top of the defaults, so settings added by an update get sensible values."""
    out = dict(defaults)
    for k, v in (mine or {}).items():
        out[k] = _merge(defaults[k], v) if isinstance(v, dict) and isinstance(defaults.get(k), dict) else v
    return out


def load_config() -> dict:
    import paths
    mine = yaml.safe_load((HERE / "daytrader.yaml").read_text(encoding="utf-8")) or {}
    try:
        defaults = yaml.safe_load((paths.BUNDLE / "defaults.yaml").read_text(encoding="utf-8")) or {}
    except OSError:
        defaults = {}
    cfg = _merge(defaults, mine)
    # lists of named things you control fully (not merged with the defaults)
    for path in (("news", "feeds"), ("funds", "list")):
        if path[1] in (mine.get(path[0]) or {}):
            cfg[path[0]][path[1]] = mine[path[0]][path[1]]
    settings_sync.add_new_funds(cfg)
    return cfg


# ======================================================================
# Market clock
# ======================================================================
class Market:
    def __init__(self, cfg: dict, name: str = "Market"):
        self.name = name
        self.data_time = None      # end of the newest price bar seen in the last scan
        self.scanned = None        # how many stocks the last scan got prices for
        self.flows: dict = {}      # ticker -> buy/sell volume estimate from the last scan
        self.cfg = cfg
        self.suffix = cfg.get("ticker_suffix", "")
        self.tz = ZoneInfo(cfg["timezone"])
        self.open_t = dt.time.fromisoformat(cfg["open"])
        self.close_t = dt.time.fromisoformat(cfg["close"])

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.tz)

    def is_open(self) -> bool:
        n = self.now()
        return n.weekday() < 5 and self.open_t <= n.time() < self.close_t

    def minutes_to_close(self) -> float:
        n = self.now()
        close = n.replace(hour=self.close_t.hour, minute=self.close_t.minute, second=0, microsecond=0)
        return (close - n).total_seconds() / 60

    def minutes_to_open(self) -> float:
        """Minutes until the next open (0 if open now)."""
        n = self.now()
        if self.is_open():
            return 0.0
        d = n
        while True:
            cand = d.replace(hour=self.open_t.hour, minute=self.open_t.minute, second=0, microsecond=0)
            if cand > n and cand.weekday() < 5:
                return (cand - n).total_seconds() / 60
            d += dt.timedelta(days=1)

    def data_age(self) -> float | None:
        """Minutes between now and the newest price we have for this market."""
        if not self.data_time:
            return None
        return max(0.0, (dt.datetime.now(dt.timezone.utc) - self.data_time.astimezone(dt.timezone.utc)).total_seconds() / 60)

    def status(self) -> str:
        n = self.now()
        local = dt.datetime.now().astimezone()
        if self.is_open():
            txt = f"{self.name} OPEN, closes in {self.minutes_to_close():.0f} min"
            age = self.data_age()
            if age is not None and age >= 3:
                txt += f" (prices ~{age:.0f} min behind)"
            return txt
        nxt = n
        while True:
            cand = nxt.replace(hour=self.open_t.hour, minute=self.open_t.minute, second=0, microsecond=0)
            if cand > n and cand.weekday() < 5:
                break
            nxt = nxt + dt.timedelta(days=1)
        return f"{self.name} closed, opens {cand.astimezone(local.tzinfo):%a %H:%M} your time"


# ======================================================================
# Indicators
# ======================================================================
def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def rsi(close: pd.Series, period: int = 14) -> float:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    return float((100 - 100 / (1 + up / dn.replace(0, 1e-12))).iloc[-1])


def session_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """Bars from the most recent trading day only."""
    last_day = bars.index[-1].date()
    return bars[[ts.date() == last_day for ts in bars.index]]


def vwap(today: pd.DataFrame) -> float:
    tp = (today["High"] + today["Low"] + today["Close"]) / 3
    vol = today["Volume"].replace(0, pd.NA).fillna(0)
    if vol.sum() == 0:
        return float(today["Close"].mean())
    return float((tp * vol).sum() / vol.sum())


# ======================================================================
# Buy vs sell volume (an estimate: free data has no real buy/sell split)
# ======================================================================
def _to_5min(bars: pd.DataFrame) -> pd.DataFrame:
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    return bars.resample("5min").agg(agg).dropna(subset=["Close"])


def volume_pressure(bars: pd.DataFrame, minutes: int = 30, heavy_x: float = 3.0,
                    bar_minutes: int = 5) -> dict | None:
    """Estimate buying vs selling volume over the last `minutes` of today's session.

    Each bar's volume is split by where it closed in its high-low range: a close at the
    high counts as all buying, at the low as all selling. "Heavy selling" = a falling
    5-minute bar in the last 15 minutes with at least `heavy_x` times today's normal volume.
    Returns None when there isn't enough data."""
    today = session_bars(bars.dropna(subset=["Close"]))
    if bar_minutes < 5 and len(today):
        today = _to_5min(today)
    if len(today) < 3 or "Volume" not in today:
        return None
    vol = today["Volume"].fillna(0).astype(float)
    if vol.sum() <= 0:
        return None
    rng = (today["High"] - today["Low"]).astype(float)
    prev = today["Close"].shift(1).fillna(today["Open"])
    flat = (today["Close"] > prev).astype(float) * 0.5 + 0.25     # no range: lean on direction
    loc = ((today["Close"] - today["Low"]) / rng.where(rng > 0)).fillna(flat).clip(0, 1)
    n = max(1, int(minutes) // 5)
    w_vol, w_loc = vol.iloc[-n:], loc.iloc[-n:]
    total = float(w_vol.sum())
    buy_pct = float((w_vol * w_loc).sum() / total * 100) if total > 0 else 50.0

    # normal volume = median of today's bars, leaving out the opening bar (always huge)
    base = vol.iloc[1:] if len(vol) > 3 else vol
    normal = float(base.median()) or float(base.mean())
    heavy, heavy_at = 0.0, ""
    if normal > 0:
        recent = today.iloc[-3:]
        for ts, row in recent.iterrows():
            if ts == today.index[0]:
                continue                                  # opening auction bar
            falling = row["Close"] < prev.loc[ts] and row["Close"] < row["Open"]
            x = float(row["Volume"]) / normal
            if falling and x >= heavy_x and x > heavy:
                heavy, heavy_at = x, f"{ts:%H:%M}"
    if buy_pct >= 60:
        mood = "Mostly buying"
    elif buy_pct <= 40:
        mood = "Mostly selling"
    else:
        mood = "Mixed"
    text = f"{mood} ({buy_pct:.0f}% buy / {100 - buy_pct:.0f}% sell)"
    if heavy:
        text = f"⚠ BIG SELLING {heavy:.1f}x normal volume at {heavy_at}. " + text
    return {"buy_pct": round(buy_pct, 1), "heavy": round(heavy, 1), "heavy_at": heavy_at, "text": text,
            "price": float(today["Close"].iloc[-1])}


# ======================================================================
# Momentum scanner
# ======================================================================
@dataclass
class MomentumHit:
    ticker: str
    price: float
    day_pct: float
    score: int
    reasons: list[str]
    time: str = ""
    flow: str = ""          # buy vs sell volume estimate


def momentum_check(ticker: str, bars: pd.DataFrame, prev_close: float | None, m: dict) -> MomentumHit | None:
    """bars: 5-minute OHLCV bars covering at least today (more history is fine)."""
    bars = bars.dropna(subset=["Close"])
    if len(bars) < max(m["ema_slow"], 20):
        return None
    today = session_bars(bars)
    if len(today) < 3:
        return None
    close = bars["Close"]
    price = float(close.iloc[-1])
    ref = prev_close or float(today["Open"].iloc[0])
    day_pct = (price / ref - 1) * 100

    reasons: list[str] = []
    if day_pct >= m["min_day_gain_pct"]:
        reasons.append(f"up {day_pct:.1f}% today")
    vw = vwap(today)
    if price > vw:
        reasons.append(f"above VWAP ({vw:.2f})")
    ef, es = ema(close, m["ema_fast"]), ema(close, m["ema_slow"])
    if ef.iloc[-1] > es.iloc[-1]:
        crossed = (ef.iloc[-4:-1] <= es.iloc[-4:-1]).any()
        reasons.append(f"EMA{m['ema_fast']} {'just crossed' if crossed else 'is'} above EMA{m['ema_slow']}")
    r = rsi(close)
    if m["rsi_min"] <= r <= m["rsi_max"]:
        reasons.append(f"RSI {r:.0f} (strong, not overheated)")
    vol = today["Volume"]
    if len(vol) >= 6 and vol.mean() > 0:
        rv = vol.iloc[-3:].mean() / vol.mean()
        if rv >= m["relative_volume"]:
            reasons.append(f"volume surging ({rv:.1f}x today's pace)")
    or_bars = max(1, m["opening_range_minutes"] // 5)
    if len(today) > or_bars:
        or_high = float(today["High"].iloc[:or_bars].max())
        if price > or_high:
            reasons.append(f"broke above opening-range high {or_high:.2f}")
    # last 30 minutes rising
    if len(today) >= 7 and price > float(today["Close"].iloc[-7]):
        reasons.append("rising over the last 30 min")

    # Must be up on the day and above VWAP to count as an upward run at all
    if day_pct < m["min_day_gain_pct"] or price <= vw:
        return None
    if len(reasons) < m["min_score"]:
        return None
    vp = volume_pressure(bars, m.get("volume_window_minutes", 30), m.get("heavy_sell_volume_x", 3.0))
    return MomentumHit(ticker, price, day_pct, len(reasons), reasons, flow=vp["text"] if vp else "")


def _exchange_screens(mcfg: dict, n: int):
    """Live 'top gainers' and 'most active' screens for one exchange (e.g. LSE)."""
    from yfinance import EquityQuery as Q
    base = [Q("eq", ["exchange", mcfg["screen_exchange"]]),
            Q("gte", ["intradayprice", mcfg["min_price"]]),
            Q("gt", ["dayvolume", mcfg["min_day_volume"]])]
    return [("gainers", Q("and", base + [Q("gt", ["percentchange", 1])]), "percentchange"),
            ("most active", Q("and", base), "dayvolume")]


def build_universe(mcfg: dict, sc: dict) -> list[str]:
    import yfinance as yf
    tickers: list[str] = list(mcfg.get("always_scan") or [])
    n = sc.get("stocks_per_list", 50)
    screens = [(name, name, None) for name in mcfg.get("yahoo_lists") or []]
    if mcfg.get("screen_exchange"):
        screens += _exchange_screens(mcfg, n)
    for label, query, sort in screens:
        try:
            res = (yf.screen(query, count=n) if isinstance(query, str)
                   else yf.screen(query, size=n, sortField=sort, sortAsc=False))
            for q in res.get("quotes", []):
                if (q.get("regularMarketPrice") or 0) < mcfg["min_price"]:
                    continue
                if (q.get("regularMarketVolume") or 0) < mcfg["min_day_volume"]:
                    continue
                if q.get("quoteType", "EQUITY") != "EQUITY":
                    continue
                cap_min = float(mcfg.get("min_market_cap_millions") or 0) * 1e6
                if cap_min and q.get("marketCap") is not None and q["marketCap"] < cap_min:
                    continue
                gain_max = float(mcfg.get("max_day_gain_pct") or 0)
                if gain_max and (q.get("regularMarketChangePercent") or 0) > gain_max:
                    continue
                tickers.append(q["symbol"])
        except Exception as e:
            log(f"Couldn't load Yahoo list '{label}': {e}")
    return list(dict.fromkeys(t.upper() for t in tickers))


def download_bars(tickers: list[str], interval: str, period: str) -> dict[str, pd.DataFrame]:
    import yfinance as yf
    if not tickers:
        return {}
    with YF_LOCK:
        df = yf.download(tickers, interval=interval, period=period, group_by="ticker",
                         threads=True, progress=False, auto_adjust=False, prepost=False)
    out = {}
    for t in tickers:
        try:
            sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
            sub = sub.dropna(subset=["Close"])
            if not sub.empty:
                out[t] = sub
        except KeyError:
            pass
    return out


def prev_closes(bars_by_ticker: dict[str, pd.DataFrame]) -> dict[str, float]:
    out = {}
    for t, b in bars_by_ticker.items():
        last_day = b.index[-1].date()
        before = b[[ts.date() < last_day for ts in b.index]]
        if not before.empty:
            out[t] = float(before["Close"].iloc[-1])
    return out


def run_scan(cfg: dict, market: Market) -> list[MomentumHit]:
    universe = build_universe(market.cfg, cfg["scanner"])
    bars = download_bars(universe, "5m", "5d")
    market.scanned = len(bars)
    newest = [b.index[-1] for b in bars.values() if len(b)]
    market.data_time = max(newest).to_pydatetime() + dt.timedelta(minutes=5) if newest else None
    pcs = prev_closes(bars)
    hits = []
    m = cfg["momentum"]
    flows = {}
    for t, b in bars.items():
        try:
            vp = volume_pressure(b, m.get("volume_window_minutes", 30), m.get("heavy_sell_volume_x", 3.0))
            if vp:
                flows[t] = vp
        except Exception:
            pass
    market.flows = flows
    for t, b in bars.items():
        try:
            h = momentum_check(t, b, pcs.get(t), cfg["momentum"])
            if h:
                hits.append(h)
        except Exception as e:
            log(f"scan {t}: {e}")
    hits.sort(key=lambda h: (h.score, h.day_pct), reverse=True)
    log(f"{market.name}: scanned {len(bars)} stocks, {len(hits)} with upward momentum")
    return hits


# ======================================================================
# Positions and sell rules
# ======================================================================
@dataclass
class Position:
    ticker: str
    buy_price: float
    shares: float = 0
    bought_at: str = ""
    peak: float = 0.0
    last_price: float = 0.0
    advice: str = "Watching"
    alerted: list[str] = field(default_factory=list)
    stop: float = 0.0          # your own sell-below price for this trade (0 = none)
    target: float = 0.0        # your own sell-above price (0 = none)
    flow: str = ""             # buy vs sell volume estimate (not saved as a setting)
    vp: dict = field(default_factory=dict)


def load_positions() -> list[Position]:
    if POSITIONS_FILE.exists():
        known = set(Position.__dataclass_fields__)
        return [Position(**{k: v for k, v in p.items() if k in known})
                for p in json.loads(POSITIONS_FILE.read_text(encoding="utf-8"))]
    return []


def save_positions(ps: list[Position]) -> None:
    POSITIONS_FILE.write_text(json.dumps([asdict(p) for p in ps], indent=2), encoding="utf-8")


def sell_check(p: Position, bars: pd.DataFrame, s: dict, mins_to_close: float | None,
               m: dict) -> list[tuple[str, str]]:
    """Returns list of (rule_key, message). bars: 1- or 5-minute bars incl. today."""
    bars = bars.dropna(subset=["Close"])
    price = float(bars["Close"].iloc[-1])
    p.last_price = price
    # highest price since bought (or since added, if no time given)
    since = bars
    if p.bought_at:
        try:
            ts = pd.Timestamp(p.bought_at)
            ts = ts.tz_localize(dt.datetime.now().astimezone().tzinfo) if ts.tzinfo is None else ts
            since = bars[bars.index >= ts.tz_convert(bars.index.tz)]
        except Exception:
            pass
    hi = float(since["High"].max()) if not since.empty else price
    p.peak = max(p.peak or p.buy_price, hi, price)

    gain = (price / p.buy_price - 1) * 100
    from_peak = (price / p.peak - 1) * 100
    peak_gain = (p.peak / p.buy_price - 1) * 100
    out: list[tuple[str, str]] = []

    if p.stop and price <= p.stop:
        out.append(("my_stop", f"SELL {p.ticker}: your stop {p.stop:g} reached, now {price:.2f} ({gain:+.1f}%)"))
    if p.target and price >= p.target:
        out.append(("my_target", f"SELL {p.ticker}: your target {p.target:g} reached, now {price:.2f} ({gain:+.1f}%)"))
    if gain >= s["take_profit_pct"]:
        out.append(("take_profit", f"SELL {p.ticker}: profit target hit, up {gain:.1f}% at {price:.2f}"))
    if gain <= -s["stop_loss_pct"]:
        out.append(("stop_loss", f"SELL {p.ticker}: stop loss hit, down {-gain:.1f}% at {price:.2f}"))
    if peak_gain >= s["trail_activates_pct"] and -from_peak >= s["trailing_stop_pct"]:
        out.append(("trailing", f"SELL {p.ticker}: fell {-from_peak:.1f}% from its high of {p.peak:.2f}, lock in {gain:+.1f}%"))

    today = session_bars(bars)
    if s.get("exit_below_vwap") and len(today) >= 3:
        vw = vwap(today)
        if price < vw and float(today["Close"].iloc[-2]) >= vw:
            out.append(("vwap", f"Consider selling {p.ticker}: dropped below VWAP {vw:.2f}, momentum fading ({gain:+.1f}%)"))
    if s.get("exit_on_ema_cross_down") and len(bars) > m["ema_slow"]:
        ef, es = ema(bars["Close"], m["ema_fast"]), ema(bars["Close"], m["ema_slow"])
        if ef.iloc[-1] < es.iloc[-1] and ef.iloc[-2] >= es.iloc[-2]:
            out.append(("ema", f"Consider selling {p.ticker}: short-term trend turned down ({gain:+.1f}%)"))
    vp = volume_pressure(bars, m.get("volume_window_minutes", 30), s.get("heavy_sell_volume_x", 3.0),
                         bar_minutes=1)
    p.flow = vp["text"] if vp else ""
    p.vp = vp or {}
    if vp and vp["heavy"] and s.get("alert_on_heavy_selling", True):
        out.append((f"heavy_sell_{vp['heavy_at']}",
                    f"Consider selling {p.ticker}: heavy selling, a drop on {vp['heavy']:.1f}x normal volume "
                    f"at {vp['heavy_at']} ({vp['buy_pct']:.0f}% of recent volume looks like buying). "
                    f"Now {price:.2f} ({gain:+.1f}%)"))
    if mins_to_close is not None and 0 < mins_to_close <= s["close_before_end_minutes"]:
        out.append(("close", f"Market closes in {mins_to_close:.0f} min: close your {p.ticker} day trade ({gain:+.1f}%)"))

    mine = " ".join(x for x in (f"your stop {p.stop:g}" if p.stop else "",
                                 f"your target {p.target:g}" if p.target else "") if x)
    if out:
        p.advice = out[0][1]
    elif gain > 0:
        p.advice = f"Hold, up {gain:.1f}%, " + (mine or f"target {s['take_profit_pct']}%")
    else:
        p.advice = "Hold, " + (mine or f"stop at -{s['stop_loss_pct']}%")
    return out


def market_for(ticker: str, markets: list[Market]) -> Market:
    """Pick the market by ticker suffix (.L = London); no suffix = the market with no suffix (US)."""
    for m in markets:
        if m.suffix and ticker.upper().endswith(m.suffix.upper()):
            return m
    return next((m for m in markets if not m.suffix), markets[0])


def check_positions(positions: list[Position], cfg: dict, markets: list[Market], forced: bool = False) -> list[tuple]:
    positions = [p for p in positions if forced or market_for(p.ticker, markets).is_open()]
    if not positions:
        return []
    tickers = list(dict.fromkeys(p.ticker for p in positions))
    bars = download_bars(tickers, "1m", "2d")
    msgs = []
    for p in positions:
        mk = market_for(p.ticker, markets)
        mtc = mk.minutes_to_close() if mk.is_open() else None
        b = bars.get(p.ticker)
        if b is None or b.empty:
            p.advice = "No data (check ticker)"
            continue
        for key, msg in sell_check(p, b, cfg["selling"], mtc, cfg["momentum"]):
            if key not in p.alerted:
                p.alerted.append(key)
                msgs.append((p.ticker, p.last_price, msg))
    return msgs


# ======================================================================
# Favourite stocks: live price + next earnings date
# ======================================================================
_earnings_cache: dict[str, tuple[str, str]] = {}   # ticker -> (day fetched, text)


def next_earnings(ticker: str) -> str:
    """Next earnings date as text, or 'TBC'. Cached for a day."""
    import yfinance as yf
    today = dt.date.today()
    hit = _earnings_cache.get(ticker)
    if hit and hit[0] == today.isoformat():
        return hit[1]
    text = "TBC"
    try:
        cal = yf.Ticker(ticker).calendar or {}
        dates = [d for d in (cal.get("Earnings Date") or []) if isinstance(d, dt.date)]
        dates = sorted(d if not isinstance(d, dt.datetime) else d.date() for d in dates)
        upcoming = [d for d in dates if d >= today]
        if len(upcoming) >= 2 and upcoming[0] != upcoming[-1]:
            text = f"{upcoming[0]:%d/%m/%Y} - {upcoming[-1]:%d/%m/%Y} (est.)"
        elif upcoming:
            text = f"{upcoming[0]:%d/%m/%Y}"
    except Exception as e:
        log(f"earnings date {ticker}: {e}")
    _earnings_cache[ticker] = (today.isoformat(), text)
    return text


CURRENCIES = ("$ dollars", "£ pounds", "p pence")
_fx_cache: dict = {}


def gbpusd() -> float:
    """Pounds-to-dollars rate (1 GBP = x USD), cached for 10 minutes."""
    import yfinance as yf
    now = time.time()
    if _fx_cache.get("at", 0) > now - 600:
        return _fx_cache["rate"]
    with YF_LOCK:
        h = yf.Ticker("GBPUSD=X").history(period="5d", interval="1d")
    c = h["Close"].dropna() if not h.empty else h
    if len(c) == 0:
        raise ValueError("couldn't get the pound/dollar exchange rate from Yahoo")
    _fx_cache.update(rate=float(c.iloc[-1]), at=now)
    return _fx_cache["rate"]


def own_currency(ticker: str) -> str:
    """The currency a stock's price is shown in: London in pence, everything else in dollars."""
    return CURRENCIES[2] if ticker.strip().upper().endswith(".L") else CURRENCIES[0]


def to_stock_currency(ticker: str, price: float, unit: str) -> tuple[float, str]:
    """Turn a price paid in $ / £ / pence into the stock's own price units.
    Returns (price, note); note is "" when no conversion was needed."""
    unit = unit[:1]
    target = own_currency(ticker)[:1]
    if unit == target:
        return price, ""
    if {unit, target} == {"£", "p"}:
        out = price * 100 if target == "p" else price / 100
        return out, ""
    rate = gbpusd()
    pounds = price / 100 if unit == "p" else price if unit == "£" else price / rate
    out = pounds * rate if target == "$" else pounds * 100
    shown = {"$": f"${price:,.2f}", "£": f"£{price:,.2f}", "p": f"{price:,.2f}p"}[unit]
    conv = f"${out:,.2f}" if target == "$" else f"{out:,.2f}p"
    return out, f"Paid {shown} = {conv} at £1 = ${rate:.4f}"


def fetch_quotes(tickers: list[str]) -> dict:
    import yfinance as yf
    out: dict = {t: {"price": None, "earnings": "TBC"} for t in tickers}
    if not tickers:
        return out
    try:
        with YF_LOCK:
            df = yf.download(tickers, period="5d", interval="1d", group_by="ticker",
                             threads=True, progress=False, auto_adjust=False)
        for t in tickers:
            try:
                sub = df[t] if isinstance(df.columns, pd.MultiIndex) else df
                c = sub["Close"].dropna()
                if not c.empty:
                    out[t]["price"] = round(float(c.iloc[-1]), 4)
            except KeyError:
                pass
    except Exception as e:
        log(f"favourite prices: {e}")
    try:
        intraday = download_bars(tickers, "5m", "1d")
        for t, b in intraday.items():
            vp = volume_pressure(b)
            if vp:
                out[t]["flow"] = vp["text"]
                out[t]["vp"] = vp
    except Exception as e:
        log(f"favourite volumes: {e}")
    for t in tickers:
        out[t]["earnings"] = next_earnings(t)
    return out


# ======================================================================
# Hot or not: every buying / selling sign for a stock added up
# ======================================================================
HEAT_VERDICT_POINTS = {"Strong buy": 3, "Buy": 2, "Hold": 0, "Sell": -2, "Strong sell": -3, "Avoid": -2}


def heat_board(flows: dict, hits: list, recs: list, funds_data: list, news_items: list,
               prices: dict | None = None) -> tuple[list[dict], list[dict]]:
    """Returns (hot, not_hot): stocks with the strongest buying signs and the strongest selling signs.
    Each row: ticker, score, price, reasons (list of text)."""
    board: dict[str, dict] = {}
    prices = dict(prices or {})

    def add(t, pts, why, price=None):
        if not t:
            return
        t = t.upper()
        r = board.setdefault(t, {"ticker": t, "score": 0, "price": None, "plus": [], "minus": []})
        r["score"] += pts
        (r["plus"] if pts > 0 else r["minus"]).append(why)
        if price and not r["price"]:
            r["price"] = price

    for h in hits:
        add(h.ticker, 2, f"moving up now (+{h.day_pct:.1f}% today, score {h.score})", h.price)
    for t, vp in flows.items():
        b = vp.get("buy_pct", 50)
        if vp.get("heavy"):
            add(t, -3, f"BIG SELLING: a drop on {vp['heavy']:.1f}x normal volume at {vp['heavy_at']}", vp.get("price"))
        if b >= 70:
            add(t, 2, f"heavy buying ({b:.0f}% of recent volume)", vp.get("price"))
        elif b >= 60:
            add(t, 1, f"mostly buying ({b:.0f}% of recent volume)", vp.get("price"))
        elif b <= 30:
            add(t, -2, f"heavy selling ({100 - b:.0f}% of recent volume)", vp.get("price"))
        elif b <= 40:
            add(t, -1, f"mostly selling ({100 - b:.0f}% of recent volume)", vp.get("price"))
    cutoff = (dt.datetime.now() - dt.timedelta(days=5)).isoformat()
    latest: dict[str, dict] = {}
    for r in recs:
        if r.get("ticker") and (r.get("time") or "") >= cutoff:
            latest[r["ticker"].upper()] = r          # recs are oldest first, so the newest wins
    for t, r in latest.items():
        pts = HEAT_VERDICT_POINTS.get(r.get("verdict"), 0)
        if pts:
            add(t, pts, f"Claude says {r['verdict']} ({str(r.get('time', ''))[5:10]})", r.get("price"))
    try:
        import funds as fm
        for c in fm.consensus(funds_data, 80):
            if c.get("ticker") and c["funds"] >= 2:
                add(c["ticker"], 2 if c["funds"] >= 4 else 1,
                    f"{c['funds']} top funds bought last quarter ({', '.join(c['buyers'][:3])}"
                    f"{'...' if c['funds'] > 3 else ''})")
        for c in fm.consensus_sells(funds_data, 80):
            if c.get("ticker") and c["funds"] >= 2:
                add(c["ticker"], -2 if c["funds"] >= 4 else -1, f"{c['funds']} top funds sold last quarter")
    except Exception as e:
        log(f"hot or not funds: {e}")
    since = (dt.datetime.now() - dt.timedelta(hours=24)).isoformat()[:16]
    seen = set()
    for it in news_items:
        if it.impact < 3 or it.published < since or it.direction not in ("up", "down"):
            continue
        for t in it.tickers[:3]:
            if (t, it.direction) in seen:
                continue
            seen.add((t, it.direction))
            add(t, 1 if it.direction == "up" else -1,
                f"{'good' if it.direction == 'up' else 'bad'} news: {it.title[:70]}")
    rows = []
    for r in board.values():
        r["price"] = r["price"] or prices.get(r["ticker"])
        r["reasons"] = r["plus"] + r["minus"] if r["score"] > 0 else r["minus"] + r["plus"]
        rows.append(r)
    hot = sorted([r for r in rows if r["score"] >= 2], key=lambda r: (-r["score"], -len(r["plus"])))
    cold = sorted([r for r in rows if r["score"] <= -2], key=lambda r: (r["score"], -len(r["minus"])))
    return hot, cold


# ======================================================================
# Notifications
# ======================================================================
def notify(title: str, body: str, cfg: dict) -> None:
    a = cfg.get("alerts", {})
    if a.get("sound", True) and sys.platform == "win32":
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass
    if a.get("windows_notification", True):
        TOASTS.put((title, body[:400]))   # shown by the window as a pop-up in the corner of the screen
    try:
        import extras
        if extras.wants_phone(cfg, title):
            def send():
                problem = extras.send_phone(cfg, title, body[:1000])
                if problem:
                    log("Phone notification failed: " + problem)
            threading.Thread(target=send, daemon=True).start()
    except Exception as e:
        log(f"phone: {e}")


TOASTS: queue.Queue = queue.Queue()
APP_VERSION = "2026.12.18-10"


# ======================================================================
# Background worker
# ======================================================================
class Worker(threading.Thread):
    def __init__(self, cfg: dict, positions: list[Position], lock: threading.Lock, q: queue.Queue):
        super().__init__(daemon=True)
        self.cfg, self.positions, self.lock, self.q = cfg, positions, lock, q
        self.markets = [Market(m, name) for name, m in cfg["markets"].items() if m.get("enabled", True)]
        self.settings_mtime = settings_sync.mtime()
        self.last_settings_check = 0.0
        self.last_fav = 0.0
        self.ai_pending: list = []
        self.funds_data: list = []
        self.ark: dict = {}
        self.funds_now = threading.Event()
        self.fund_px: dict = {}             # ticker -> {price, day, week, month} for the Hedge funds tab
        self.fund_px_at: dict = {}          # ticker -> when fetched
        self.px_view: list = []             # tickers on screen in the Hedge funds tab
        self.px_event = threading.Event()
        self.stale_warned: dict[str, float] = {}
        self.loss_warned_day = ""
        self.score_now = threading.Event()
        self.quotes: dict = {}
        self.excel_dirty = False
        self.last_excel_try = 0.0
        self.scan_now = threading.Event()
        self.last_scan: dict[str, float] = {}
        self.hits_by_market: dict[str, list] = {}
        self.last_pos = 0.0
        self.recent: dict[str, float] = {}
        self.last_news = 0.0
        self.news_items: list = []          # important headlines since the last open
        self.briefed: set[str] = set()

    def watch_tickers(self) -> set[str]:
        with self.lock:
            s = {p.ticker for p in self.positions}
        for m in self.markets:
            s |= set(m.cfg.get("always_scan") or [])
        s |= set(self.cfg.get("news", {}).get("extra_tickers") or [])
        return {t.upper() for t in s}

    def news_tick(self, now: float, is_open: bool, forced: bool) -> None:
        ncfg = self.cfg.get("news") or {}
        if not ncfg.get("enabled"):
            return
        import news
        allowed = (not is_open) or not ncfg.get("only_when_market_closed", True)
        if forced or (allowed and now - self.last_news >= ncfg.get("every_minutes", 10) * 60):
            self.last_news = now
            self.q.put(("busy", "Checking the news..."))
            watch = self.watch_tickers()
            items = news.fetch_new(self.cfg, watch)
            shown = [i for i in items if i.impact >= ncfg.get("min_impact", 3)]
            self.news_items = (shown + self.news_items)[:300]
            self.q.put(("news", shown))
            self.q.put(("busy", f"News checked {dt.datetime.now():%H:%M}: {len(shown)} new important headline(s)"))
            log(f"News: {len(items)} new headlines, {len(shown)} important")
            big = [i for i in shown if i.impact >= ncfg.get("alert_impact", 4)]
            if big:
                notify(f"Market news ({len(big)} big headline{'s' if len(big) > 1 else ''})",
                       "\n".join(f"{'▲' if i.direction == 'up' else '▼' if i.direction == 'down' else '•'} {i.title}"
                                 for i in big[:3]), self.cfg)
        # pre-market briefing before each market opens, once per day per market
        cutoff = (dt.datetime.now().astimezone() - dt.timedelta(hours=ncfg.get("max_age_hours", 18))).isoformat()
        self.news_items = [i for i in self.news_items if i.published >= cutoff[:16]]
        due = [m for m in self.markets
               if 0 < m.minutes_to_open() <= ncfg.get("briefing_minutes_before_open", 30)
               and f"{m.name}-{m.now().date()}" not in self.briefed]
        if forced or due:
            for m in due:
                self.briefed.add(f"{m.name}-{m.now().date()}")
            title = f"Pre-market briefing ({', '.join(m.name for m in due)})" if due else "Briefing"
            text = news.briefing(self.news_items, self.cfg, self.watch_tickers())
            self.q.put(("briefing", f"{title}, {dt.datetime.now():%a %d %b %H:%M}\n\n{text}"))
            if due:
                notify(title, text, self.cfg)
                log(title + ":\n" + text)

    def run(self):
        threading.Thread(target=self.ai_loop, daemon=True).start()
        threading.Thread(target=self.funds_loop, daemon=True).start()
        threading.Thread(target=self.prices_loop, daemon=True).start()
        threading.Thread(target=self.slow_loop, daemon=True).start()
        while True:
            try:
                self.tick()
            except Exception:
                log("worker error:\n" + traceback.format_exc())
            time.sleep(2)

    # ---- Claude: one analysis at a time, in the background
    def ask_claude(self, ticker: str, kind: str = "stock") -> None:
        ai_cfg = self.cfg.get("ai") or {}
        if not ai_cfg.get("enabled", True):
            self.q.put(("info", "Claude suggestions are switched off in Settings.xlsx"))
            return
        t = ticker.strip().upper()
        if t and (t, kind) not in self.ai_pending:
            self.ai_pending.append((t, kind))
            self.q.put(("claude_busy", f"Claude is analysing {t}... ({len(self.ai_pending)} in the queue)"))

    def ai_loop(self):
        import ai
        while True:
            if not self.ai_pending:
                time.sleep(1)
                continue
            ticker, kind = self.ai_pending[0]
            try:
                with self.lock:
                    pos = next((p for p in self.positions if p.ticker == ticker), None)
                if pos is not None and kind == "stock":
                    kind = "holding"
                heads = [i.title for i in self.news_items if ticker.split(".")[0] in i.title or ticker in i.tickers]
                import funds as fundsmod
                notes = fundsmod.notes_for(ticker, self.funds_data, self.ark)
                snap = ai.snapshot(ticker, pos, self.cfg.get("selling"), heads, notes)
                rec = ai.analyse(snap, ai.QUESTIONS.get(kind, ai.QUESTIONS["stock"]), self.cfg.get("ai") or {})
                log(f"Claude on {ticker}: {rec['verdict']} ({rec['confidence']}/5) {rec['summary']}")
                journal.record_alert("Claude", ticker, rec.get("price"),
                                     f"{rec['verdict']} ({rec['confidence']}/5): {rec['summary']}")
                self.q.put(("claude", rec))
                notify(f"Claude on {ticker}: {rec['verdict']} ({rec['confidence']}/5)",
                       rec["summary"] + "\n(AI opinion, not financial advice)", self.cfg)
                self.update_journal()
            except Exception as e:
                msg = str(e) if e.__class__.__name__ == "AIError" else f"{e.__class__.__name__}: {e}"
                log(f"Claude on {ticker} failed: {msg}")
                self.q.put(("claude_busy", f"Claude couldn't analyse {ticker}: {msg}"))
            finally:
                self.ai_pending.pop(0)
                self.q.put(("claude_busy", f"Claude is analysing {self.ai_pending[0][0]}..." if self.ai_pending
                            else "Ready. Pick a stock and click 'Ask Claude'."))

    # ---- hedge funds: once a day (13F changes quarterly; ARK daily)
    def funds_loop(self):
        import funds as fundsmod
        # show what's cached straight away
        for f in self.cfg_funds():
            path = fundsmod.CACHE / f"{int(f[1])}.json"
            if path.exists():
                try:
                    self.funds_data.append(fundsmod.with_tickers(json.loads(path.read_text(encoding="utf-8"))))
                except Exception:
                    pass
        for etf in fundsmod.ARK_ETFS:
            path = fundsmod.CACHE / f"ark_{etf}.json"
            if path.exists():
                self.ark[etf] = json.loads(path.read_text(encoding="utf-8"))
        self.q.put(("funds", None))
        last = ""
        while True:
            fc = self.cfg.get("funds") or {}
            today = dt.date.today().isoformat()
            if fc.get("enabled", True) and (last != today or self.funds_now.is_set()):
                self.funds_now.clear()
                last = today
                try:
                    self.q.put(("funds_busy", "Checking hedge fund filings..."))
                    sec = fundsmod.SEC(fc.get("sec_contact_email", ""))
                    got = []
                    for name, cik in self.cfg_funds():
                        try:
                            f = fundsmod.refresh_fund(sec, name, cik)
                            if f:
                                f["name"] = name
                                got.append(f)
                        except Exception as e:
                            log(f"13F {name}: {e}")
                            self.q.put(("funds_busy", f"{name}: {e}"))
                    # show the filings straight away with the tickers already known,
                    # then fill in more tickers (and so prices) as they're looked up
                    self.funds_data = [fundsmod.with_tickers(f) for f in got]
                    self.q.put(("funds", None))
                    need = [c for f in got for c in fundsmod.interesting_cusips(f)]

                    def progress(done, total):
                        self.funds_data = [fundsmod.with_tickers(f) for f in got]
                        self.q.put(("funds", None))
                        self.q.put(("funds_busy", f"Looking up tickers for fund holdings ({done} of {total})..."))

                    self.q.put(("funds_busy", "Looking up tickers for fund holdings..."))
                    fundsmod.map_tickers(need, budget_seconds=240, progress=progress)
                    self.funds_data = [fundsmod.with_tickers(f) for f in got]
                    if fc.get("ark_daily", True):
                        self.ark = fundsmod.refresh_ark()
                    problem = fundsmod.write_excel(self.funds_data, self.ark)
                    self.q.put(("funds", None))
                    self.q.put(("funds_busy", problem or f"Updated {dt.datetime.now():%d/%m %H:%M}. "
                                "Also saved to Hedge Funds.xlsx in your data folder."))
                except Exception as e:
                    log("funds error:\n" + traceback.format_exc())
                    self.q.put(("funds_busy", f"Couldn't update fund data: {e}"))
            time.sleep(30)

    def slow_loop(self):
        """Every 15 minutes: pound/dollar rate (for £ totals) and the scorecard."""
        import ai
        import extras
        last = 0.0
        while True:
            self.score_now.wait(timeout=30)
            if not self.score_now.is_set() and time.time() - last < 15 * 60:
                continue
            self.score_now.clear()
            last = time.time()
            try:
                journal.GBPUSD = gbpusd()
            except Exception as e:
                log(f"exchange rate: {e}")
            try:
                n = extras.update(journal._read(journal.ALERTS_FILE), ai.load_recs(), download_bars)
                if n:
                    log(f"Scorecard: {n} new results")
                self.q.put(("scorecard", None))
            except Exception:
                log("scorecard error:\n" + traceback.format_exc())

    def data_checks(self, now: float) -> None:
        """Warn if an open market's prices stop updating; warn once a day at the daily loss limit."""
        limit_min = float((self.cfg.get("data") or {}).get("stale_minutes") or 30)
        for mk in self.markets:
            if not mk.is_open() or mk.scanned is None or mk.minutes_to_close() > 60 * 24:
                continue
            open_for = (mk.now() - mk.now().replace(hour=mk.open_t.hour, minute=mk.open_t.minute)).total_seconds() / 60
            age = mk.data_age()
            bad = mk.scanned == 0 or (age is not None and age > limit_min)
            if bad and open_for > limit_min and now - self.stale_warned.get(mk.name, 0) > 30 * 60:
                self.stale_warned[mk.name] = now
                why = "no prices came back in the last scan" if mk.scanned == 0 else f"the newest price is {age:.0f} min old"
                msg = f"{mk.name} prices may have stopped updating: {why}. Alerts for {mk.name} can't be trusted until this clears."
                log(msg)
                notify(f"Data feed problem: {mk.name}", msg, self.cfg)
                self.q.put(("info", msg))
        limit = float((self.cfg.get("risk") or {}).get("daily_loss_limit_gbp") or 0)
        today = dt.date.today().isoformat()
        if limit and self.loss_warned_day != today:
            with self.lock:
                ps = list(self.positions)
            pl = journal.today_pl_gbp(ps)
            if pl <= -limit:
                self.loss_warned_day = today
                msg = f"Today's loss is £{-pl:,.2f}, past your £{limit:,.0f} daily limit. Consider stopping for the day."
                log(msg)
                notify("Daily loss limit reached", msg, self.cfg)
                self.q.put(("info", msg))

    def want_prices(self, tickers: list[str]) -> None:
        """The Hedge funds tab is showing these tickers: fetch their prices if missing or old."""
        self.px_view = [t for t in tickers if t and t != "None"]
        self.px_event.set()

    def prices_loop(self):
        """Prices + day/week/month change for the Hedge funds tab: every 15 min while the US market
        is open, hourly when it's closed."""
        import funds as fundsmod
        while True:
            self.px_event.wait(timeout=60)
            self.px_event.clear()
            try:
                us_open = any(m.is_open() for m in self.markets if m.name == "US")
                max_age = 15 * 60 if us_open else 60 * 60
                now = time.time()
                need = [t for t in list(self.px_view)
                        if now - self.fund_px_at.get(t, 0) >= (max_age if t in self.fund_px else 5 * 60)]
                if not need:
                    continue
                self.q.put(("funds_busy", f"Getting prices for {len(need)} stocks..."))
                got = fundsmod.price_changes(need)
                for t in need:              # missing ones are retried after 5 minutes
                    self.fund_px_at[t] = now
                self.fund_px.update(got)
                log(f"Hedge funds tab: prices for {len(got)} of {len(need)} stocks")
                self.q.put(("fund_prices", None))
                self.q.put(("funds_busy", f"Prices updated {dt.datetime.now():%H:%M} "
                                          f"(every {max_age // 60} min while {'open' if us_open else 'closed'})"
                                          + (f", {len(need) - len(got)} not found" if len(got) < len(need) else "")))
            except Exception:
                log("fund prices error:\n" + traceback.format_exc())

    def cfg_funds(self) -> list[tuple[str, str]]:
        return [(n, str(c)) for n, c in ((self.cfg.get("funds") or {}).get("list") or {}).items()]

    # ---- one shared list: Excel favourites with a purchase price == open trades in the window
    def sync_positions(self) -> None:
        """Make the open trades match the favourites that have a purchase price."""
        info = self.cfg.get("favourites_info") or {}
        held = {t: i for t, i in info.items() if i.get("purchase")}
        changed = False
        with self.lock:
            for p in list(self.positions):
                if p.ticker not in held:
                    self.positions.remove(p)
                    log(f"{p.ticker}: purchase price cleared in Settings.xlsx, stopped watching it")
                    changed = True
            have = {p.ticker: p for p in self.positions}
            for t, i in held.items():
                price, shares = float(i["purchase"]), float(i.get("shares") or 0)
                stop, target = float(i.get("stop") or 0), float(i.get("target") or 0)
                p = have.get(t)
                if p is not None and (p.stop != stop or p.target != target):
                    p.stop, p.target = stop, target
                    p.alerted = [a for a in p.alerted if a not in ("my_stop", "my_target")]
                    changed = True
                if p is None:
                    self.positions.append(Position(t, price, shares,
                                                   dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                                                   peak=price, stop=stop, target=target))
                    log(f"{t}: added from Settings.xlsx at {price:g}")
                    changed = True
                elif abs(p.buy_price - price) > 1e-9 or p.shares != shares:
                    if abs(p.buy_price - price) > 1e-9:
                        p.buy_price, p.peak, p.alerted = price, price, []
                    p.shares = shares
                    changed = True
            if changed:
                save_positions(self.positions)
        if changed:
            self.last_pos = 0.0
            self.q.put(("positions", None))

    def save_cfg(self) -> None:
        """Settings changed from the window: write yaml now, update Excel when it's free."""
        settings_sync.write_yaml(self.cfg)
        self.excel_dirty = True

    def hold(self, ticker: str, price: float, shares: float, stop: float = 0, target: float = 0) -> None:
        settings_sync.set_favourite(self.cfg, ticker, price, shares, stop, target)
        self.save_cfg()
        self.sync_positions()
        self.last_fav = 0.0   # fetch its price straight away

    def release(self, ticker: str) -> None:
        settings_sync.set_favourite(self.cfg, ticker, None)
        self.save_cfg()
        self.sync_positions()

    def drop_favourite(self, ticker: str) -> None:
        """Take it off the shared list (and open trades) without recording a sale."""
        settings_sync.remove_favourite(self.cfg, ticker)
        self.save_cfg()
        self.sync_positions()
        self.send_favs()

    def edit_favourite(self, old: str, new: str, market: str, purchase, shares, notes: str,
                       stop=None, target=None) -> None:
        settings_sync.edit_favourite(self.cfg, old, new, market, purchase, shares, notes, stop, target)
        self.save_cfg()
        self.sync_positions()
        self.send_favs()
        if new.strip().upper() != old.upper():
            self.last_fav = 0.0   # fetch the new ticker's price

    def settings_tick(self, now: float, force: bool = False):
        """If Settings.xlsx was saved, copy it into daytrader.yaml and start using it."""
        if not force and now - self.last_settings_check < 3:
            return
        self.last_settings_check = now
        m = settings_sync.mtime()
        if not m or m == self.settings_mtime:
            return
        time.sleep(1)  # let Excel finish writing
        self.settings_mtime = settings_sync.mtime()
        try:
            new, problems = settings_sync.read_workbook(self.cfg)
        except Exception as e:
            self.q.put(("info", f"Couldn't read Settings.xlsx: {e}"))
            return
        if new != self.cfg:
            settings_sync.write_yaml(new)
            self.cfg = new
            self.markets = [Market(mc, name) for name, mc in new["markets"].items() if mc.get("enabled", True)]
            log("Settings updated from Settings.xlsx")
            self.last_fav = 0.0   # fill in prices for any newly added stocks
            self.q.put(("info", "Settings updated from Settings.xlsx"))
            self.sync_positions()
            self.send_favs()
        for p in problems:
            log("Settings.xlsx: " + p)
            self.q.put(("info", "Settings.xlsx: " + p))

    def send_favs(self) -> None:
        rows = settings_sync.fav_rows_from_cfg(self.cfg)
        for r in rows:
            r.update(self.quotes.get(r["ticker"], {}))
        self.q.put(("favs", rows))

    def write_excel(self) -> bool:
        """Write the shared list (+ latest prices) into Settings.xlsx. False if Excel has it open."""
        self.settings_tick(time.time(), force=True)   # never overwrite edits you've just saved
        problem = settings_sync.refresh_favourites(self.cfg, self.quotes)
        if problem:
            self.q.put(("busy", problem))
            return False
        self.settings_mtime = settings_sync.mtime()   # our own save, not an edit by you
        self.excel_dirty = False
        return True

    def favourites_tick(self, now: float, any_open: bool, forced: bool):
        every = 5 * 60 if any_open else 60 * 60
        if forced or now - self.last_fav >= every:
            self.last_fav = now
            tickers = settings_sync.favourite_tickers(self.cfg)
            self.quotes = fetch_quotes(tickers) if tickers else {}
            self.send_favs()
            self.excel_dirty = True
        if self.excel_dirty and now - self.last_excel_try >= 30:
            self.last_excel_try = now
            self.write_excel()

    def tick(self):
        now = time.time()
        self.settings_tick(now)
        is_open = any(m.is_open() for m in self.markets)
        self.q.put(("status", "   |   ".join(m.status() for m in self.markets)))
        forced = self.scan_now.is_set()
        self.scan_now.clear()
        for mk in self.markets:
            if forced or (mk.is_open() and now - self.last_scan.get(mk.name, 0) >= self.cfg["scanner"]["every_minutes"] * 60):
                self.scan_market(mk, now, forced)
        self.positions_tick(now, forced)
        try:
            self.data_checks(now)
        except Exception:
            log("data check error:\n" + traceback.format_exc())
        try:
            self.favourites_tick(now, is_open, forced)
        except Exception:
            log("favourites error:\n" + traceback.format_exc())
        try:
            self.news_tick(now, is_open, forced)
        except Exception:
            log("news error:\n" + traceback.format_exc())

    def scan_market(self, mk: Market, now: float, forced: bool):
            self.last_scan[mk.name] = now
            self.q.put(("busy", f"Scanning {mk.name}..."))
            hits = run_scan(self.cfg, mk)
            stamp = dt.datetime.now().strftime("%H:%M")
            fresh = []
            for h in hits:
                h.time = stamp
                gap = self.cfg["scanner"]["realert_after_minutes"] * 60
                if forced or now - self.recent.get(h.ticker, 0) >= gap:
                    self.recent[h.ticker] = now
                    fresh.append(h)
                    if mk.is_open() and (self.cfg.get("ai") or {}).get("auto_review_momentum"):
                        self.ask_claude(h.ticker, "momentum")
                    journal.record_alert("Buy idea", h.ticker, h.price,
                                         f"+{h.day_pct:.1f}% today, score {h.score}: " + "; ".join(h.reasons))
            self.hits_by_market[mk.name] = hits
            combined = sorted((h for hs in self.hits_by_market.values() for h in hs),
                              key=lambda h: (h.score, h.day_pct), reverse=True)
            self.q.put(("hits", combined))
            self.q.put(("busy", f"{mk.name} scan {stamp}: {len(hits)} stock(s) moving up"))
            if fresh and mk.is_open():
                top = fresh[:3]
                notify(f"{mk.name} moving up: {', '.join(h.ticker for h in top)}",
                       "\n".join(f"{h.ticker} {h.price:.2f} (+{h.day_pct:.1f}%): {', '.join(h.reasons[:3])}" for h in top),
                       self.cfg)

    def positions_tick(self, now: float, forced: bool):
        if forced or now - self.last_pos >= self.cfg["selling"]["check_every_seconds"]:
            self.last_pos = now
            with self.lock:
                ps = list(self.positions)
            if ps:
                msgs = check_positions(ps, self.cfg, self.markets, forced)
                with self.lock:
                    save_positions(self.positions)
                for ticker, price, msg in msgs:
                    log(msg)
                    journal.record_alert("Sell alert", ticker, price, msg)
                    if (self.cfg.get("ai") or {}).get("auto_review_sell_alerts"):
                        self.ask_claude(ticker, "sell_alert")
                    notify("SELL ALERT" if msg.startswith("SELL") else "Position alert", msg, self.cfg)
                    self.q.put(("sell", msg))
                self.q.put(("positions", None))
                self.update_journal()

    def update_journal(self):
        journal.CFG = self.cfg
        try:
            with self.lock:
                ps = list(self.positions)
            problem = journal.build(ps)
            if problem:
                self.q.put(("busy", problem))
        except Exception as e:
            log(f"Spreadsheet update failed: {e}")


# ======================================================================
# Window
# ======================================================================
def run_gui():
    import tkinter as tk
    from tkinter import ttk, messagebox

    # Only one copy of the monitor at a time (a second one would double every alert).
    import socket
    global _single_instance
    _single_instance = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        _single_instance.bind(("127.0.0.1", 47653))
    except OSError:
        r = tk.Tk(); r.withdraw()
        messagebox.showinfo("Already running", "Stock Monitor is already open. "
                            "Close that window first if you want to restart it.")
        return

    cfg = settings_sync.startup(load_config())
    positions = load_positions()
    lock = threading.Lock()
    q: queue.Queue = queue.Queue()
    worker = Worker(cfg, positions, lock, q)

    root = tk.Tk()
    root.title(f"Stock Monitor  (version {APP_VERSION})")
    try:
        import paths
        root.iconbitmap(default=str(paths.BUNDLE / "icon.ico"))
    except Exception:
        pass
    root.geometry("1250x780")
    style = ttk.Style()
    style.configure("Treeview", rowheight=24, font=("Segoe UI", 10))
    style.configure("Big.TLabel", font=("Segoe UI", 11, "bold"))

    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    status_var, busy_var = tk.StringVar(value="Starting..."), tk.StringVar(value="")
    ttk.Label(top, textvariable=status_var, style="Big.TLabel").pack(side="left")
    ttk.Label(top, textvariable=busy_var).pack(side="left", padx=20)
    ttk.Button(top, text="Scan / check now", command=worker.scan_now.set).pack(side="right")

    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=8)

    def open_chart(ticker: str):
        """Open Yahoo Finance for this ticker (price chart) in the web browser."""
        import webbrowser
        import urllib.parse
        import funds as _f
        t = (ticker or "").split(",")[0].strip()
        now = time.time()
        if open_chart.last == t and now - open_chart.at < 2:
            return                                  # a double-click shouldn't open two tabs
        open_chart.last, open_chart.at = t, now
        if t and t != "None":
            webbrowser.open("https://finance.yahoo.com/quote/" + urllib.parse.quote(_f._yahoo_symbol(t)) + "/")

    open_chart.last, open_chart.at = "", 0.0

    def link_tickers(tv, col: str):
        """Clicking a ticker in this list opens its Yahoo Finance chart (hand cursor over it)."""
        def col_at(x):
            idx = tv.identify_column(x)            # "#1", "#2", ...
            cols = tv["displaycolumns"]
            cols = tv["columns"] if cols in ("#all", ("#all",)) else cols
            try:
                return cols[int(idx[1:]) - 1]
            except (ValueError, IndexError):
                return None

        def on_click(e):
            if tv.identify_region(e.x, e.y) == "cell" and col_at(e.x) == col:
                row = tv.identify_row(e.y)
                if row:
                    open_chart(tv.set(row, col))

        def on_move(e):
            over = tv.identify_region(e.x, e.y) == "cell" and col_at(e.x) == col
            tv.configure(cursor="hand2" if over else "")

        tv.bind("<ButtonRelease-1>", on_click, add="+")
        tv.bind("<Motion>", on_move, add="+")
        tv.heading(col, text=tv.heading(col, "text") + " ↗")

    # ---- click a column heading to sort by it (click again to reverse); the order is kept as data refreshes
    sortable: list = []
    ARROWS = (" ▲", " ▼")

    def sort_key(v):
        """Numbers sort as numbers (+1.2%, $1,234, 56p, -3), everything else alphabetically."""
        txt = str(v).strip()
        num = txt.replace(",", "").replace("$", "").replace("£", "").replace("%", "").replace("−", "-")
        num = num[:-1] if num.endswith("p") else num
        try:
            return (0, float(num), "")
        except ValueError:
            return (1, 0.0, txt.lower())

    def apply_sort(tv):
        col, rev = tv._sort
        rows = [(tv.set(i, col), i) for i in tv.get_children("")]
        filled = [r for r in rows if str(r[0]).strip() not in ("", "...", "None")]
        empty = [r for r in rows if r not in filled]
        filled.sort(key=lambda r: sort_key(r[0]), reverse=rev)
        for n, (_, i) in enumerate(filled + empty):       # blanks always at the bottom
            tv.move(i, "", n)
        for c in tv["columns"]:
            t = tv.heading(c, "text")
            for a in ARROWS:
                t = t.replace(a, "")
            tv.heading(c, text=t + (ARROWS[1 if rev else 0] if c == col else ""))

    def make_sortable(tv, default_desc=()):
        tv._sort = None

        def on_heading(c):
            if tv._sort and tv._sort[0] == c:
                tv._sort = (c, not tv._sort[1])
            else:
                tv._sort = (c, c in default_desc)
            apply_sort(tv)

        for c in tv["columns"]:
            tv.heading(c, command=lambda c=c: on_heading(c))
        sortable.append(tv)

    def resort_all():
        for tv in sortable:
            if tv._sort:
                apply_sort(tv)

    # --- tab 1: momentum list
    tab_hits = ttk.Frame(nb)
    nb.add(tab_hits, text="  Moving up now  ")
    ttk.Label(tab_hits, text="Stocks moving up. Click a ticker to see its Yahoo Finance chart; double-click a row to fill in the buy form", padding=(0, 4)).pack(anchor="w")
    hits_tv = ttk.Treeview(tab_hits, columns=("time", "ticker", "price", "day", "score", "flow", "why"),
                           show="headings", height=9)
    for c, w, t in [("time", 55, "Time"), ("ticker", 70, "Ticker"), ("price", 75, "Price"),
                    ("day", 65, "Today"), ("score", 50, "Score"), ("flow", 250, "Buy vs sell volume (est.)"),
                    ("why", 550, "Why")]:
        hits_tv.heading(c, text=t)
        hits_tv.column(c, width=w, anchor="w")
    hits_tv.pack(fill="both", expand=True)
    link_tickers(hits_tv, "ticker")
    make_sortable(hits_tv)

    # --- tab: favourites (same list as the Favourite stocks sheet in Settings.xlsx)
    tab_fav = ttk.Frame(nb)
    nb.add(tab_fav, text="  Favourite stocks  ")
    ttk.Label(tab_fav, text="Same list as 'Favourite stocks' in Settings.xlsx. A purchase price = you hold it "
                            "(shown under My open trades). Double-click to fill in the buy form.", padding=(0, 4)).pack(anchor="w")
    fav_tv = ttk.Treeview(tab_fav, columns=("ticker", "market", "buy", "shares", "price", "pct", "flow", "earn", "notes"),
                          show="headings", height=9)
    for c, w, t in [("ticker", 80, "Ticker"), ("market", 80, "Market"), ("buy", 100, "Purchase price"),
                    ("shares", 70, "Shares"), ("price", 100, "Current price"), ("pct", 80, "% change"),
                    ("flow", 250, "Buy vs sell volume (est.)"), ("earn", 170, "Next earnings"), ("notes", 300, "Notes")]:
        fav_tv.heading(c, text=t)
        fav_tv.column(c, width=w, anchor="w")
    fav_tv.tag_configure("up", background="#e3f7e3")
    fav_tv.tag_configure("down", background="#ffd6d6")
    fav_tv.pack(fill="both", expand=True)
    link_tickers(fav_tv, "ticker")
    make_sortable(fav_tv)

    def fav_selected() -> list[str]:
        return [fav_tv.item(i, "values")[0] for i in fav_tv.selection()]

    def edit_dialog(ticker: str):
        """Change a stock on the shared list (favourites + open trades)."""
        row = next((r for r in settings_sync.fav_rows_from_cfg(worker.cfg) if r["ticker"] == ticker), None)
        if row is None:
            messagebox.showinfo("Edit", f"{ticker} isn't on the list any more.")
            return
        dlg = tk.Toplevel(root)
        dlg.title(f"Edit {ticker}")
        dlg.transient(root)
        dlg.resizable(False, False)
        f = ttk.Frame(dlg, padding=12)
        f.pack(fill="both")
        v_t = tk.StringVar(value=ticker)
        v_m = tk.StringVar(value=row["market"])
        v_p = tk.StringVar(value=f"{row['purchase']:g}" if row.get("purchase") else "")
        v_s = tk.StringVar(value=f"{row['shares']:g}" if row.get("shares") else "")
        v_n = tk.StringVar(value=row.get("notes") or "")
        v_stop = tk.StringVar(value=f"{row['stop']:g}" if row.get("stop") else "")
        v_tgt = tk.StringVar(value=f"{row['target']:g}" if row.get("target") else "")
        v_c = tk.StringVar(value=own_currency(ticker))
        v_t.trace_add("write", lambda *_: v_c.set(own_currency(v_t.get())))
        fields = [("Ticker (London: add .L)", ttk.Entry(f, textvariable=v_t, width=14)),
                  ("Market", ttk.Combobox(f, textvariable=v_m, values=("US", "London", "News only"),
                                          state="readonly", width=12)),
                  ("Purchase price (blank = not holding it)", ttk.Entry(f, textvariable=v_p, width=14)),
                  ("Purchase price is in", ttk.Combobox(f, textvariable=v_c, values=CURRENCIES,
                                                        state="readonly", width=12)),
                  ("Shares", ttk.Entry(f, textvariable=v_s, width=14)),
                  ("Your stop (sell if it falls to)", ttk.Entry(f, textvariable=v_stop, width=14)),
                  ("Your target (sell if it rises to)", ttk.Entry(f, textvariable=v_tgt, width=14)),
                  ("Notes", ttk.Entry(f, textvariable=v_n, width=40))]
        for r, (label, w) in enumerate(fields):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=3, padx=(0, 8))
            w.grid(row=r, column=1, sticky="w", pady=3)

        def save():
            new_t = v_t.get().strip().upper()
            try:
                price = float(v_p.get()) if v_p.get().strip() else None
                shares = float(v_s.get()) if v_s.get().strip() else None
                stop = float(v_stop.get()) if v_stop.get().strip() else None
                target = float(v_tgt.get()) if v_tgt.get().strip() else None
            except ValueError:
                messagebox.showerror("Check the numbers", "Prices and shares must be numbers.", parent=dlg)
                return
            if not new_t:
                messagebox.showerror("Missing ticker", "Enter a ticker.", parent=dlg)
                return
            if price is not None and price <= 0:
                messagebox.showerror("Check the price", "The purchase price must be more than 0.", parent=dlg)
                return
            notes = v_n.get()
            if price is not None:
                try:
                    price, fx_note = to_stock_currency(new_t, price, v_c.get())
                    stop = to_stock_currency(new_t, stop, v_c.get())[0] if stop else None
                    target = to_stock_currency(new_t, target, v_c.get())[0] if target else None
                except Exception as e:
                    messagebox.showerror("Exchange rate", f"Couldn't convert the price: {e}", parent=dlg)
                    return
                if fx_note:
                    notes = (notes + "  " + fx_note).strip()
            market = v_m.get()
            if market == "US" and new_t.endswith(".L"):
                market = "London"
            worker.edit_favourite(ticker, new_t, market, price, shares, notes, stop, target)
            worker.last_excel_try = 0.0
            log(f"Edited {ticker}" + (f" (now {new_t})" if new_t != ticker else ""))
            refresh_positions()
            threading.Thread(target=worker.update_journal, daemon=True).start()
            dlg.destroy()

        bb = ttk.Frame(f)
        bb.grid(row=len(fields), column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bb, text="Save", command=save).pack(side="left", padx=4)
        ttk.Button(bb, text="Cancel", command=dlg.destroy).pack(side="left")
        dlg.bind("<Return>", lambda _e: save())
        dlg.bind("<Escape>", lambda _e: dlg.destroy())
        dlg.grab_set()

    def fav_edit():
        sel = fav_selected()
        if not sel:
            messagebox.showinfo("Edit", "Click a stock in the list first.")
            return
        edit_dialog(sel[0])

    def fav_remove():
        sel = fav_selected()
        if not sel:
            messagebox.showinfo("Remove", "Click a stock in the list first.")
            return
        held = [t for t in sel if (worker.cfg.get("favourites_info") or {}).get(t, {}).get("purchase")]
        msg = f"Remove {', '.join(sel)} from Favourite stocks?"
        if held:
            msg += (f"\n\n{', '.join(held)} will also leave My open trades. "
                    "No sale is recorded in the spreadsheet.")
        if not messagebox.askyesno("Remove", msg):
            return
        for t in sel:
            worker.drop_favourite(t)
            log(f"Removed {t} from favourites (not sold)")
        worker.last_excel_try = 0.0
        refresh_positions()
        threading.Thread(target=worker.update_journal, daemon=True).start()

    def fav_ask_claude():
        sel = fav_selected()
        if not sel:
            messagebox.showinfo("Claude", "Click a stock in the list first.")
            return
        held = (worker.cfg.get("favourites_info") or {})
        for t in sel:
            worker.ask_claude(t, "holding" if held.get(t, {}).get("purchase") else "stock")
        ai_tk.set(sel[0])
        nb.select(tab_ai)

    fav_bar = ttk.Frame(tab_fav, padding=(0, 4))
    fav_bar.pack(fill="x")
    ttk.Button(fav_bar, text="Edit selected", command=fav_edit).pack(side="left")
    ttk.Button(fav_bar, text="Remove selected", command=fav_remove).pack(side="left", padx=6)
    ttk.Button(fav_bar, text="Ask Claude about selected", command=fav_ask_claude).pack(side="left")

    def on_fav_double(_e):
        sel = fav_tv.selection()
        if sel:
            v = fav_tv.item(sel[0], "values")
            tk_var.set(v[0]); px_var.set(v[4] or "")

    fav_tv.bind("<Double-1>", on_fav_double)

    # --- tab 2: news
    tab_news = ttk.Frame(nb)
    nb.add(tab_news, text="  Market news  ")
    ttk.Label(tab_news, text="Headlines that could move the market (double-click to open the article)",
              padding=(0, 4)).pack(anchor="w")
    news_tv = ttk.Treeview(tab_news, columns=("when", "impact", "dir", "tickers", "title", "why", "source"),
                           show="headings", height=9)
    for c, w, t in [("when", 95, "Time"), ("impact", 55, "Impact"), ("dir", 45, ""), ("tickers", 90, "Stocks"),
                    ("title", 480, "Headline"), ("why", 220, "Why it matters"), ("source", 120, "Source")]:
        news_tv.heading(c, text=t)
        news_tv.column(c, width=w, anchor="w")
    news_tv.tag_configure("up", foreground="#0a7d22")
    news_tv.tag_configure("down", foreground="#b00020")
    news_tv.pack(fill="both", expand=True)
    link_tickers(news_tv, "tickers")
    make_sortable(news_tv)
    news_links: dict[str, str] = {}

    def on_news_double(_e):
        import webbrowser
        sel = news_tv.selection()
        if sel and news_links.get(sel[0]):
            webbrowser.open(news_links[sel[0]])

    news_tv.bind("<Double-1>", on_news_double)

    # --- tab 3: briefing
    tab_brief = ttk.Frame(nb)
    nb.add(tab_brief, text="  Pre-market briefing  ")
    brief_txt = tk.Text(tab_brief, wrap="word", font=("Segoe UI", 11), height=10)
    brief_txt.insert("end", "Your briefing appears here shortly before the market opens.\n"
                            "Click 'Scan / check now' to build one from the news collected so far.")
    brief_txt.pack(fill="both", expand=True, pady=4)

    # --- tab: Claude's view
    import ai as ai_mod
    tab_ai = ttk.Frame(nb)
    nb.add(tab_ai, text="  Claude's view  ")
    tk.Label(tab_ai, text="⚠ " + ai_mod.DISCLAIMER, fg="#B00020", font=("Segoe UI", 9, "italic"),
             anchor="w", justify="left", wraplength=1050).pack(fill="x", pady=(4, 2))
    ai_bar = ttk.Frame(tab_ai)
    ai_bar.pack(fill="x", pady=2)
    ai_tk = tk.StringVar()
    ttk.Label(ai_bar, text="Ticker").pack(side="left")
    ttk.Entry(ai_bar, textvariable=ai_tk, width=10).pack(side="left", padx=4)
    ttk.Button(ai_bar, text="Ask Claude", command=lambda: worker.ask_claude(ai_tk.get())).pack(side="left")

    def review_all():
        with lock:
            ts = [p.ticker for p in positions]
        if not ts:
            messagebox.showinfo("Claude", "You have no open trades to review.")
            return
        for t in ts:
            worker.ask_claude(t, "holding")

    ttk.Button(ai_bar, text="Review all my open trades", command=review_all).pack(side="left", padx=6)

    def claude_settings():
        from tkinter import simpledialog
        cur = ai_mod.saved_key()
        hint = f"(a key is saved, ending ...{cur[-4:]})" if cur else "(no key saved yet)"
        key = simpledialog.askstring(
            "Claude settings",
            "Paste your Anthropic API key " + hint + ".\nGet one at console.anthropic.com > API keys.\n"
            "Leave blank and press OK to remove the saved key.\n\n"
            "Each analysis costs a few pence to the account the key belongs to.", parent=root, show="*")
        if key is not None:
            ai_mod.save_key(key)
            messagebox.showinfo("Claude settings", "Saved." if key.strip() else "Key removed.")

    ttk.Button(ai_bar, text="Claude settings", command=claude_settings).pack(side="right")
    ai_status = tk.StringVar(value="Ready. Pick a stock and click 'Ask Claude'.")
    ttk.Label(ai_bar, textvariable=ai_status).pack(side="left", padx=12)
    ai_pane = ttk.PanedWindow(tab_ai, orient="vertical")
    ai_pane.pack(fill="both", expand=True)
    ai_tv = ttk.Treeview(ai_pane, columns=("time", "ticker", "verdict", "conf", "horizon", "price", "entry", "target",
                                            "stop", "summary"), show="headings", height=6)
    for c, w, t in [("time", 80, "Time"), ("ticker", 70, "Ticker"), ("verdict", 85, "Verdict"), ("conf", 70, "Confidence"),
                    ("horizon", 90, "Horizon"), ("price", 70, "Price"), ("entry", 65, "Entry"), ("target", 65, "Target"),
                    ("stop", 65, "Stop"), ("summary", 520, "Summary")]:
        ai_tv.heading(c, text=t)
        ai_tv.column(c, width=w, anchor="w")
    for v, colour in (("Strong buy", "#c8f0c8"), ("Buy", "#e3f7e3"), ("Sell", "#ffe0e0"),
                      ("Strong sell", "#ffc8c8"), ("Avoid", "#f0f0f0")):
        ai_tv.tag_configure(v, background=colour)
    ai_detail = tk.Text(ai_pane, wrap="word", font=("Segoe UI", 10), height=8)
    ai_pane.add(ai_tv, weight=1)
    link_tickers(ai_tv, "ticker")
    make_sortable(ai_tv)
    ai_pane.add(ai_detail, weight=1)
    ai_recs: dict[str, dict] = {}

    def fmt(v):
        return f"{v:g}" if isinstance(v, (int, float)) else ""

    def add_rec(r, top=True):
        iid = ai_tv.insert("", 0 if top else "end", tags=(r.get("verdict", ""),), values=(
            str(r.get("time", ""))[5:16].replace("T", " "), r.get("ticker"), r.get("verdict"),
            f"{r.get('confidence', '')}/5", r.get("horizon", ""), fmt(r.get("price")), fmt(r.get("entry_price")),
            fmt(r.get("target_price")), fmt(r.get("stop_price")), r.get("summary", "")))
        ai_recs[iid] = r

    def show_rec(_e=None):
        sel = ai_tv.selection()
        if not sel:
            return
        r = ai_recs[sel[0]]
        lines = [f"{r['ticker']}: {r['verdict']} (confidence {r['confidence']}/5, {r.get('horizon', '')})", "",
                 r.get("summary", ""), "", "Why:"] + [f"  • {x}" for x in r.get("reasons", [])]
        lines += ["", "Risks:"] + [f"  • {x}" for x in r.get("risks", [])]
        if r.get("key_news"):
            lines += ["", "News that matters:"] + [f"  • {x}" for x in r["key_news"]]
        if r.get("sources"):
            lines += ["", "Sources Claude read:"] + [f"  {s.get('title', '')}  {s['url']}" for s in r["sources"]]
        lines += ["", f"Model: {r.get('model', '')}.  " + ai_mod.DISCLAIMER]
        ai_detail.delete("1.0", "end")
        ai_detail.insert("end", "\n".join(lines))

    ai_tv.bind("<<TreeviewSelect>>", show_rec)
    for r in ai_mod.load_recs()[-100:]:
        add_rec(r)

    # --- tab: Scorecard (how the alerts and Claude's views turned out)
    import extras as extras_mod
    tab_score = ttk.Frame(nb)
    nb.add(tab_score, text="  Hot or not  ")
    hbar = ttk.Frame(tab_score)
    hbar.pack(fill="x", pady=(4, 0))
    ttk.Label(hbar, text="What's hot and what's not right now", style="Big.TLabel").pack(side="left")
    heat_time = tk.StringVar(value="")
    ttk.Label(hbar, textvariable=heat_time, foreground="#555555").pack(side="right")
    ttk.Label(tab_score, wraplength=1150, justify="left", foreground="#444444", text=(
        "Every buying and selling sign the app sees, added up per stock: moving-up alerts, buy vs sell volume "
        "(estimated), big-volume selling, Claude's views (last 5 days), top funds' buying and selling (last quarter) "
        "and big news (last 24 hours). More ▲ = more signs of buying; more ▼ = more signs of selling. "
        "These are signs, not advice.")).pack(anchor="w")
    heat_row = ttk.Frame(tab_score)
    heat_row.pack(fill="both", expand=True, pady=(2, 6))
    heat_trees = {}
    for side, title, colour in (("hot", "Being bought (hot)", "#1E7B34"), ("cold", "Being sold (not)", "#B3261E")):
        box = ttk.Frame(heat_row)
        box.pack(side="left", fill="both", expand=True, padx=(0, 6) if side == "hot" else (6, 0))
        tk.Label(box, text=title, fg=colour, font=("Segoe UI", 11, "bold")).pack(anchor="w")
        tv = ttk.Treeview(box, columns=("ticker", "heat", "price", "why"), show="headings", height=8)
        for c, w, t in [("ticker", 65, "Ticker"), ("heat", 105, "Strength"), ("price", 65, "Price"), ("why", 380, "Why")]:
            tv.heading(c, text=t)
            tv.column(c, width=w, anchor="w", stretch=(c == "why"))
        tv.tag_configure(side, foreground=colour)
        tv.pack(fill="both", expand=True)
        link_tickers(tv, "ticker")
        heat_trees[side] = tv
        detail = tk.StringVar(value="Click a row to read all the reasons.")
        ttk.Label(box, textvariable=detail, wraplength=560, justify="left", foreground="#333333").pack(anchor="w")

        def on_pick(_e, tv=tv, detail=detail):
            sel = tv.selection()
            if sel:
                v = tv.item(sel[0], "values")
                if v and v[0]:
                    detail.set(f"{v[0]}: " + v[3].replace("; ", " • "))
        tv.bind("<<TreeviewSelect>>", on_pick)

    def show_heat():
        prices = {t: q.get("price") for t, q in worker.quotes.items() if isinstance(q.get("price"), (int, float))}
        flows = {}
        for mk in worker.markets:
            flows.update(getattr(mk, "flows", {}) or {})
        for t, qd in worker.quotes.items():
            if qd.get("vp"):
                flows[t] = qd["vp"]
        with lock:
            for p_ in positions:
                if p_.vp:
                    flows[p_.ticker] = p_.vp
                if p_.last_price:
                    prices[p_.ticker] = p_.last_price
        hits = [h for hs in worker.hits_by_market.values() for h in hs]
        try:
            import ai as ai_mod
            recs = ai_mod.load_recs()
        except Exception:
            recs = []
        hot, cold = heat_board(flows, hits, recs, worker.funds_data, list(worker.news_items), prices)
        for side, rows in (("hot", hot), ("cold", cold)):
            tv = heat_trees[side]
            tv.delete(*tv.get_children())
            for r in rows[:60]:
                n = min(abs(r["score"]), 5)
                mark = ("▲" if side == "hot" else "▼") * n
                tv.insert("", "end", tags=(side,), values=(
                    r["ticker"], f"{mark} {r['score']:+d}", f"{r['price']:.2f}" if r["price"] else "",
                    "; ".join(r["reasons"])))
            if not rows:
                tv.insert("", "end", values=("", "", "", "Nothing strong yet. This fills in as the market is scanned."))
        heat_time.set(f"Updated {dt.datetime.now():%H:%M}  (every minute)")

    sbar = ttk.Frame(tab_score)
    sbar.pack(fill="x", pady=4)
    ttk.Label(sbar, text="Scorecard: are the alerts worth following?", style="Big.TLabel").pack(side="left")
    ttk.Button(sbar, text="Update now", command=worker.score_now.set).pack(side="right")
    ttk.Label(tab_score, wraplength=1100, justify="left", foreground="#444444", text=(
        "Every time the app says a stock is 'moving up', or Claude gives a Buy or Sell view, it notes the price. "
        "Later it checks what the price did next. If the signals were useless, a stock would be higher about half the "
        "time, like a coin flip, so look for numbers well above 50% and an average change above zero. "
        "Under 10 results is too early to judge. Past results don't guarantee future ones.")).pack(anchor="w", pady=(0, 6))
    score_txt = tk.Text(tab_score, height=4, wrap="word", font=("Segoe UI", 10), relief="flat",
                        background="#F4F7FB", padx=10, pady=6)
    score_txt.tag_configure("good", foreground="#1E7B34", font=("Segoe UI", 10, "bold"))
    score_txt.tag_configure("bad", foreground="#B3261E", font=("Segoe UI", 10, "bold"))
    score_txt.tag_configure("plain", foreground="#555555", font=("Segoe UI", 10, "bold"))
    score_txt.pack(fill="x")
    ttk.Label(tab_score, text="The detail", style="Big.TLabel", padding=(0, 6)).pack(anchor="w")
    score_tv = ttk.Treeview(tab_score, columns=("what", "after", "n", "pct", "avg", "verdict"), show="headings", height=5)
    for c, w, t in [("what", 300, "Signal"), ("after", 110, "Checked after"), ("n", 100, "Times checked"),
                    ("pct", 150, "How often it worked"), ("avg", 150, "Average price change"), ("verdict", 260, "Verdict")]:
        score_tv.heading(c, text=t)
        score_tv.column(c, width=w, anchor="w")
    score_tv.tag_configure("good", background="#e3f7e3")
    score_tv.tag_configure("bad", background="#ffe0e0")
    score_tv.pack(fill="x")
    ttk.Label(tab_score, text="Each signal and what the price did next", style="Big.TLabel", padding=(0, 6)).pack(anchor="w")
    srec_tv = ttk.Treeview(tab_score, columns=("time", "kind", "ticker", "price", "r1", "r2", "r3"), show="headings", height=5)
    for c, w, t in [("time", 130, "When"), ("kind", 170, "Signal"), ("ticker", 80, "Ticker"), ("price", 90, "Price then"),
                    ("r1", 170, "First check"), ("r2", 170, "Second check"), ("r3", 170, "Third check")]:
        srec_tv.heading(c, text=t)
        srec_tv.column(c, width=w, anchor="w")
    srec_tv.tag_configure("good", foreground="#1E7B34")
    srec_tv.tag_configure("bad", foreground="#B3261E")
    srec_tv.pack(fill="x")
    link_tickers(srec_tv, "ticker")
    make_sortable(score_tv)
    make_sortable(srec_tv)

    def show_scorecard():
        fmt = lambda v: "" if v is None else f"{v:+.2f}%"
        score_txt.config(state="normal")
        score_txt.delete("1.0", "end")
        for headline, tag, line in extras_mod.plain_summary():
            score_txt.insert("end", headline + "  ", tag)
            score_txt.insert("end", line + "\n")
        score_txt.config(state="disabled")
        score_tv.delete(*score_tv.get_children())
        for what, after, n, pct, avg, meaning in extras_mod.summary():
            verdict, tag = extras_mod.verdict(n, pct, avg)
            score_tv.insert("", "end", tags=(tag if tag != "plain" else "",), values=(
                what, after, n or "0",
                "" if pct is None else f"{pct:.0f}% {meaning}", fmt(avg), verdict))
        srec_tv.delete(*srec_tv.get_children())
        for e in extras_mod.recent():
            alert = e["kind"] == "Moving up"
            keys = (("30", "after 30 min"), ("60", "after 1 hour"), ("240", "after 4 hours")) if alert else \
                   (("1", "after 1 day"), ("5", "after 5 days"), ("20", "after 20 days"))
            cells = []
            for k, label in keys:
                v = e["after"].get(k)
                cells.append(f"{v:+.2f}% {label}" if v is not None else f"waiting ({label[6:]})")
            last = next((e["after"][k] for k, _ in reversed(keys) if e["after"].get(k) is not None), None)
            bearish = e["kind"].endswith(("Sell", "Strong sell", "Avoid"))
            tag = "" if last is None else ("good" if (last > 0) != bearish else "bad")
            srec_tv.insert("", "end", tags=(tag,), values=(e["time"].replace("T", " ")[:16], e["kind"], e["ticker"],
                                                          f"{e['price']:.2f}", *cells))

    show_scorecard()

    # --- tab: Hedge funds
    import funds as funds_mod
    tab_funds = ttk.Frame(nb)
    nb.add(tab_funds, text="  Hedge funds  ")
    fbar = ttk.Frame(tab_funds)
    fbar.pack(fill="x", pady=4)
    ttk.Label(fbar, text="Show").pack(side="left")
    fund_choice = tk.StringVar(value="Most bought by top funds")
    fund_box = ttk.Combobox(fbar, textvariable=fund_choice, width=42, state="readonly")
    fund_box.pack(side="left", padx=4)
    view_choice = tk.StringVar(value="Top holdings")
    view_box = ttk.Combobox(fbar, textvariable=view_choice, width=22, state="readonly",
                            values=["Top holdings", "New & added", "Reduced & sold"])
    view_box.pack(side="left", padx=4)
    ttk.Button(fbar, text="Update now", command=worker.funds_now.set).pack(side="left", padx=4)
    ttk.Button(fbar, text="Ask Claude about selected",
               command=lambda: [worker.ask_claude(funds_tv.item(i, "values")[0]) for i in funds_tv.selection()
                                if funds_tv.item(i, "values")[0]]).pack(side="left", padx=4)
    funds_status = tk.StringVar(value="")
    ttk.Label(fbar, textvariable=funds_status).pack(side="left", padx=8)
    funds_info = tk.StringVar(value="")
    ttk.Label(tab_funds, textvariable=funds_info, foreground="#555555", wraplength=1050).pack(anchor="w")
    PX_COLS = ("px", "day", "week", "month")
    funds_tv = ttk.Treeview(tab_funds, columns=("ticker", "name", "a", "b", "c", "d") + PX_COLS,
                            show="headings", height=10)
    for c, t, w in zip(PX_COLS, ("Price $", "vs yesterday", "vs last week", "vs last month"), (80, 90, 90, 95)):
        funds_tv.heading(c, text=t)
        funds_tv.column(c, width=w, anchor="e")
    funds_tv.tag_configure("up", background="#e3f7e3")
    funds_tv.tag_configure("down", background="#ffe0e0")
    funds_tv.pack(fill="both", expand=True)
    link_tickers(funds_tv, "ticker")
    make_sortable(funds_tv)

    def set_cols(titles, widths):
        for c, t, w in zip(("ticker", "name", "a", "b", "c", "d"), titles, widths):
            funds_tv.heading(c, text=t + (" ↗" if c == "ticker" else ""))
            funds_tv.column(c, width=w, anchor="w")

    def px_values(ticker):
        d = worker.fund_px.get(ticker)
        if not d:
            return ("...", "", "", "") if ticker else ("", "", "", "")
        f = lambda v: "" if v is None else f"{v:+.1f}%"
        return (f"{d['price']:,.2f}", f(d["day"]), f(d["week"]), f(d["month"]))

    def fill_prices():
        for iid in funds_tv.get_children():
            t = funds_tv.item(iid, "values")[0]
            for c, v in zip(PX_COLS, px_values(t)):
                funds_tv.set(iid, c, v)

    def show_funds(_e=None):
        names = ["Most bought by top funds", "Most sold by top funds"] + [f"ARK daily trades: {e}" for e in sorted(worker.ark)] + \
                [f["name"] for f in worker.funds_data]
        fund_box["values"] = names
        funds_tv.delete(*funds_tv.get_children())
        ch = fund_choice.get()
        if ch == "Most bought by top funds":
            set_cols(["Ticker", "Company", "Funds buying", "Which funds", "Value $m", ""], [70, 240, 90, 520, 90, 10])
            for c in funds_mod.consensus(worker.funds_data, 60):
                funds_tv.insert("", "end", tags=("up",), values=(c.get("ticker"), c["name"], c["funds"],
                                ", ".join(c["buyers"]), f"{c['value'] / 1e6:,.0f}", ""))
            funds_info.set("Stocks that the most tracked funds opened or added to in their latest quarterly 13F filing. "
                           "13Fs show US-listed long positions and are filed up to 45 days after the quarter ends.")
        elif ch == "Most sold by top funds":
            set_cols(["Ticker", "Company", "Funds selling", "Which funds (change in shares)", "Value sold $m", "Sold out"],
                     [70, 240, 90, 470, 100, 60])
            for c in funds_mod.consensus_sells(worker.funds_data, 60):
                funds_tv.insert("", "end", tags=("down",), values=(c.get("ticker"), c["name"], c["funds"],
                                ", ".join(c["sellers"]), f"{c['value'] / 1e6:,.0f}", c["sold_out"] or ""))
            funds_info.set("Stocks that the most tracked funds sold out of or cut back in their latest quarterly 13F filing. "
                           "Value sold is estimated from the change in shares. 13Fs are filed up to 45 days after the quarter ends.")
        elif ch.startswith("ARK daily trades"):
            d = worker.ark.get(ch.split(": ")[1], {})
            set_cols(["Ticker", "Company", "Action", "Shares change", "% change", "Weight now"], [70, 260, 100, 120, 90, 90])
            for t in d.get("trades", []):
                funds_tv.insert("", "end", tags=("up" if "BUY" in t["action"] else "down",), values=(
                    t["ticker"], t["name"], t["action"], f"{t['shares_change']:+,.0f}",
                    "" if t["change_pct"] is None else f"{t['change_pct']:+.1f}%", f"{t['weight']:.2f}%"))
            funds_info.set(f"ARK publishes its ETF holdings daily. Comparing {d.get('prev_date')} with {d.get('date')}." if d.get("prev_date")
                           else "ARK trades appear after two days of holdings have been collected.")
        else:
            f = next((x for x in worker.funds_data if x["name"] == ch), None)
            if not f:
                return
            set_cols(["Ticker", "Company", "Action vs last quarter", "% change in shares", "Value $m", "% of portfolio"],
                     [70, 260, 150, 130, 100, 110])
            v = view_choice.get()
            rows = f["holdings"]
            if v == "New & added":
                rows = sorted([h for h in rows if h["action"] in ("NEW", "ADDED")], key=lambda h: -h["value"])
            elif v == "Reduced & sold":
                rows = sorted([h for h in rows if h["action"] == "REDUCED"], key=lambda h: -h["value"]) + \
                       sorted(f["sold"], key=lambda h: -h.get("prev_value", 0))
            for h in rows[:200]:
                tag = "up" if h["action"] in ("NEW", "ADDED") else "down" if h["action"] in ("REDUCED", "SOLD OUT") else ""
                funds_tv.insert("", "end", tags=(tag,), values=(
                    h.get("ticker", ""), h["name"], h["action"],
                    "" if h.get("change_pct") is None else f"{h['change_pct']:+.1f}%",
                    f"{h['value'] / 1e6:,.1f}", f"{h['weight']:.2f}%"))
            funds_info.set(f"{f['name']}: 13F for {f['quarter']}, filed {f['filed']}. {f['positions']} positions worth "
                           f"${f['total_value'] / 1e9:,.1f}bn. Compared with the previous quarter's filing.")
        fill_prices()
        worker.want_prices([funds_tv.item(i, "values")[0] for i in funds_tv.get_children()])

    fund_box.bind("<<ComboboxSelected>>", show_funds)
    view_box.bind("<<ComboboxSelected>>", show_funds)

    def fill_from_funds(_e=None):
        sel = funds_tv.selection()
        if sel:
            t = funds_tv.item(sel[0], "values")[0]
            if t:
                tk_var.set(t)
                ai_tk.set(t)

    funds_tv.bind("<Double-1>", fill_from_funds)

    # --- tab: Fund portfolios (each fund's total value and what % of it sits in each company)
    tab_port = ttk.Frame(nb)
    nb.add(tab_port, text="  Fund portfolios  ")
    ttk.Label(tab_port, padding=(0, 4), foreground="#444444", text=(
        "How big each fund is and how its money is split between companies, from its latest quarterly 13F filing "
        "(US-listed shares only). Click a fund on the left to see its portfolio.")).pack(anchor="w")
    port_pane = ttk.PanedWindow(tab_port, orient="horizontal")
    port_pane.pack(fill="both", expand=True)
    left = ttk.Frame(port_pane)
    right = ttk.Frame(port_pane)
    port_pane.add(left, weight=1)
    port_pane.add(right, weight=1)
    pf_tv = ttk.Treeview(left, columns=("fund", "value", "n", "top10", "top", "qtr"), show="headings")
    for c, w, t in [("fund", 200, "Fund"), ("value", 80, "Total value"), ("n", 50, "Stocks"),
                    ("top10", 65, "Top 10 = "), ("top", 90, "Biggest"), ("qtr", 65, "Quarter")]:
        pf_tv.heading(c, text=t)
        pf_tv.column(c, width=w, anchor="w")
    pf_tv.pack(fill="both", expand=True)
    make_sortable(pf_tv)
    pf_title = tk.StringVar(value="Fund data is still loading...")
    ttk.Label(right, textvariable=pf_title, style="Big.TLabel", wraplength=700, justify="left",
              padding=(6, 0, 0, 4)).pack(anchor="w")
    ph_tv = ttk.Treeview(right, columns=("ticker", "name", "pct", "bar", "value", "change"), show="headings")
    for c, w, t in [("ticker", 60, "Ticker"), ("name", 170, "Company"), ("pct", 70, "% of fund"),
                    ("bar", 110, ""), ("value", 75, "Value"), ("change", 140, "vs last quarter")]:
        ph_tv.heading(c, text=t)
        ph_tv.column(c, width=w, anchor="w")
    ph_tv.tag_configure("up", foreground="#1E7B34")
    ph_tv.tag_configure("down", foreground="#B3261E")
    ph_tv.pack(fill="both", expand=True, padx=(6, 0))
    link_tickers(ph_tv, "ticker")
    make_sortable(ph_tv)

    def money(v: float) -> str:
        return f"${v / 1e9:,.1f}bn" if v >= 1e9 else f"${v / 1e6:,.0f}m"

    def show_portfolios():
        keep = pf_tv.selection()
        pf_tv.delete(*pf_tv.get_children())
        for f in sorted(worker.funds_data, key=lambda x: -x.get("total_value", 0)):
            h = f.get("holdings") or []
            top = h[0] if h else {}
            top10 = sum(x.get("weight", 0) for x in h[:10])
            pf_tv.insert("", "end", iid=f["name"], values=(
                f["name"], money(f.get("total_value", 0)), f.get("positions", len(h)), f"{top10:.0f}%",
                (top.get("ticker") or top.get("name", ""))[:18], f.get("quarter", "")))
        if keep and pf_tv.exists(keep[0]):
            pf_tv.selection_set(keep[0])
        elif pf_tv.get_children():
            pf_tv.selection_set(pf_tv.get_children()[0])
        show_holdings()

    def show_holdings(_e=None):
        sel = pf_tv.selection()
        ph_tv.delete(*ph_tv.get_children())
        f = next((x for x in worker.funds_data if sel and x["name"] == sel[0]), None)
        if not f:
            return
        h = f.get("holdings") or []
        top10 = sum(x.get("weight", 0) for x in h[:10])
        pf_title.set(f"{f['name']}: {money(f.get('total_value', 0))} in {f.get('positions', len(h))} US stocks "
                     f"({f.get('quarter', '')}, filed {f.get('filed', '')}). Its 10 biggest holdings make up "
                     f"{top10:.0f}% of the money.")
        biggest = max((x.get("weight", 0) for x in h), default=1) or 1
        for x in h[:300]:
            w = x.get("weight", 0)
            act = x.get("action", "")
            if act == "NEW":
                change = "New this quarter"
            elif act in ("ADDED", "REDUCED") and x.get("change_pct") is not None:
                change = f"{'Added' if act == 'ADDED' else 'Cut'} {abs(x['change_pct']):.0f}% of shares"
            else:
                change = "No change" if act == "No change" else act
            tag = "up" if act in ("NEW", "ADDED") else "down" if act == "REDUCED" else ""
            ph_tv.insert("", "end", tags=(tag,), values=(
                x.get("ticker", ""), x.get("name", ""), f"{w:.2f}%", "█" * max(1, round(w / biggest * 12)) if w >= 0.05 else "",
                money(x.get("value", 0)), change))
        rest = sum(x.get("weight", 0) for x in h[300:])
        if rest:
            ph_tv.insert("", "end", values=("", f"{len(h) - 300} smaller holdings", f"{rest:.2f}%", "", "", ""))

    pf_tv.bind("<<TreeviewSelect>>", show_holdings)

    def fill_from_port(_e=None):
        sel = ph_tv.selection()
        if sel:
            t = ph_tv.item(sel[0], "values")[0]
            if t:
                tk_var.set(t)
                ai_tk.set(t)

    ph_tv.bind("<Double-1>", fill_from_port)

    # --- buy form
    form = ttk.LabelFrame(root, text="I bought a stock", padding=8)
    form.pack(fill="x", padx=8, pady=8)
    tk_var, px_var, sh_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
    ttk.Label(form, text="Ticker (London: add .L)").pack(side="left")
    ttk.Entry(form, textvariable=tk_var, width=10).pack(side="left", padx=4)
    ttk.Label(form, text="Buy price").pack(side="left")
    ttk.Entry(form, textvariable=px_var, width=10).pack(side="left", padx=4)
    cur_var = tk.StringVar(value=CURRENCIES[0])
    ttk.Combobox(form, textvariable=cur_var, values=CURRENCIES, state="readonly", width=9).pack(side="left")
    # pick the stock's own currency when the ticker changes (you can still change it)
    tk_var.trace_add("write", lambda *_: cur_var.set(own_currency(tk_var.get())))
    ttk.Label(form, text="Shares").pack(side="left")
    ttk.Entry(form, textvariable=sh_var, width=7).pack(side="left", padx=4)
    stop_var, tgt_var = tk.StringVar(), tk.StringVar()
    ttk.Label(form, text="Stop").pack(side="left")
    ttk.Entry(form, textvariable=stop_var, width=8).pack(side="left", padx=4)
    ttk.Label(form, text="Target").pack(side="left")
    ttk.Entry(form, textvariable=tgt_var, width=8).pack(side="left", padx=4)

    def add_position():
        t = tk_var.get().strip().upper()
        try:
            price = float(px_var.get())
            shares = float(sh_var.get() or 0)
            stop = float(stop_var.get() or 0)
            target = float(tgt_var.get() or 0)
        except ValueError:
            messagebox.showerror("Check the numbers", "Buy price, shares, stop and target must be numbers.")
            return
        if (stop and stop >= price) or (target and target <= price):
            messagebox.showerror("Check stop and target", "The stop must be below the buy price and the target above it.")
            return
        if not t or price <= 0:
            messagebox.showerror("Missing info", "Enter a ticker and the price you paid.")
            return
        try:
            unit = cur_var.get()
            price, fx_note = to_stock_currency(t, price, unit)
            stop = to_stock_currency(t, stop, unit)[0] if stop else 0
            target = to_stock_currency(t, target, unit)[0] if target else 0
        except Exception as e:
            messagebox.showerror("Exchange rate", f"Couldn't convert the price: {e}\n\n"
                                 f"Enter it in the stock's own currency ({own_currency(t)}) instead.")
            return
        what = f"You bought {shares:g} share(s)" if shares else "You bought"
        journal.record_alert("Bought", t, price, what + (f". {fx_note}" if fx_note else ""))
        worker.hold(t, price, shares, stop, target)   # also adds it to Favourite stocks in Settings.xlsx
        if fx_note:
            info = worker.cfg.setdefault("favourites_info", {}).setdefault(t, {})
            info["notes"] = (info.get("notes", "") + "  " + fx_note).strip()
            worker.save_cfg()
            log(f"{t}: {fx_note}")
        worker.last_excel_try = 0.0
        worker.send_favs()
        tk_var.set(""); px_var.set(""); sh_var.set(""); stop_var.set(""); tgt_var.set("")
        refresh_positions()
        threading.Thread(target=worker.update_journal, daemon=True).start()
        worker.last_pos = 0  # check it straight away

    ttk.Button(form, text="Start watching it", command=add_position).pack(side="left", padx=8)
    ttk.Button(form, text="Ask Claude about it", command=lambda: (worker.ask_claude(tk_var.get()),
                                                                 ai_tk.set(tk_var.get().strip().upper()))).pack(side="left")

    # --- positions
    ttk.Label(root, text="My open trades", style="Big.TLabel", padding=(8, 4)).pack(anchor="w")
    pos_tv = ttk.Treeview(root, columns=("ticker", "shares", "buy", "now", "pl", "plv", "peak", "flow", "advice"),
                          show="headings", height=7)
    for c, w, t in [("ticker", 70, "Ticker"), ("shares", 60, "Shares"), ("buy", 75, "Bought at"),
                    ("now", 75, "Now"), ("pl", 70, "P/L %"), ("plv", 80, "P/L"), ("peak", 75, "High"),
                    ("flow", 250, "Buy vs sell volume (est.)"), ("advice", 450, "Advice")]:
        pos_tv.heading(c, text=t)
        pos_tv.column(c, width=w, anchor="w")
    pos_tv.tag_configure("sell", background="#ffd6d6")
    pos_tv.tag_configure("up", background="#e3f7e3")
    pos_tv.pack(fill="both", expand=True, padx=8)
    link_tickers(pos_tv, "ticker")
    make_sortable(pos_tv)

    def remove_selected():
        sel = pos_tv.selection()
        if not sel:
            return
        from tkinter import simpledialog
        idx = sorted((int(i) for i in sel), reverse=True)
        sold = []
        for i in idx:
            p = positions[i]
            price = simpledialog.askfloat("Sell price", f"What price did you sell {p.ticker} at?",
                                          initialvalue=round(p.last_price or p.buy_price, 4), minvalue=0, parent=root)
            if price is None:   # cancelled
                continue
            sold.append((i, price))
        for i, price in sold:
            p = positions[i]
            journal.record_close(p, price)
            journal.record_alert("Sold", p.ticker, price, f"Sold, {(price / p.buy_price - 1) * 100:+.2f}% "
                                 f"(bought at {p.buy_price:g})")
            log(f"Closed {p.ticker} (bought {p.buy_price}, sold {price})")
        for t in {positions[i].ticker for i, _ in sold}:
            worker.release(t)                # clears its purchase price in Settings.xlsx (stays a favourite)
        worker.last_excel_try = 0.0
        worker.send_favs()
        refresh_positions()
        threading.Thread(target=worker.update_journal, daemon=True).start()

    btns = ttk.Frame(root, padding=(8, 4))
    btns.pack(fill="x")
    ttk.Button(btns, text="I sold it (remove selected)", command=remove_selected).pack(side="left")

    def pos_selected() -> list[str]:
        with lock:
            return [positions[int(i)].ticker for i in pos_tv.selection() if int(i) < len(positions)]

    def pos_edit():
        sel = pos_selected()
        if not sel:
            messagebox.showinfo("Edit", "Click a trade in My open trades first.")
            return
        edit_dialog(sel[0])

    def pos_remove():
        sel = pos_selected()
        if not sel:
            messagebox.showinfo("Remove", "Click a trade in My open trades first.")
            return
        if not messagebox.askyesno("Remove without selling",
                                   f"Stop watching {', '.join(sel)} as an open trade?\n\n"
                                   "No sale is recorded. It stays in Favourite stocks without a purchase price "
                                   "(use Remove selected on the Favourite stocks tab to take it off completely)."):
            return
        for t in sel:
            worker.release(t)
            log(f"Removed {t} from open trades (not sold)")
        worker.last_excel_try = 0.0
        worker.send_favs()
        refresh_positions()
        threading.Thread(target=worker.update_journal, daemon=True).start()

    def pos_ask_claude():
        sel = pos_selected()
        if not sel:
            messagebox.showinfo("Claude", "Click a trade in My open trades first.")
            return
        for t in sel:
            worker.ask_claude(t, "holding")
        ai_tk.set(sel[0])
        nb.select(tab_ai)

    ttk.Button(btns, text="Remove (not sold)", command=pos_remove).pack(side="left", padx=(6, 0))
    ttk.Button(btns, text="Edit", command=pos_edit).pack(side="left", padx=(6, 0))
    ttk.Button(btns, text="Ask Claude about it", command=pos_ask_claude).pack(side="left", padx=(6, 0))
    pos_tv.bind("<Double-1>", lambda _e: pos_edit())

    def open_sheet():
        import os
        if not journal.XLSX.exists():
            worker.update_journal()
        os.startfile(journal.XLSX)  # opens in Excel

    ttk.Button(btns, text="Open spreadsheet", command=open_sheet).pack(side="left", padx=8)

    def open_settings():
        import os
        if not settings_sync.XLSX.exists():
            settings_sync.build_workbook(worker.cfg)
        os.startfile(settings_sync.XLSX)

    ttk.Button(btns, text="Edit settings (Excel)", command=open_settings).pack(side="left")

    def open_folder():
        import os
        os.startfile(HERE)

    ttk.Button(btns, text="Open data folder", command=open_folder).pack(side="left", padx=8)

    # Start with Windows (a shortcut in the Startup folder), so the news is watched overnight
    import os
    startup_lnk = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/Stock Monitor.lnk"
    autostart = tk.BooleanVar(value=startup_lnk.exists())

    def toggle_autostart():
        import subprocess
        try:
            if autostart.get():
                target = sys.executable if getattr(sys, "frozen", False) else str(HERE / "run_daytrader.bat")
                ps = (f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{startup_lnk}');"
                      f"$s.TargetPath='{target}';$s.WorkingDirectory='{Path(target).parent}';$s.Save()")
                subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            else:
                startup_lnk.unlink(missing_ok=True)
        except Exception as e:
            messagebox.showerror("Start with Windows", f"Couldn't change this: {e}")
            autostart.set(startup_lnk.exists())

    ttk.Checkbutton(btns, text="Start with Windows", variable=autostart, command=toggle_autostart).pack(side="right")

    alerts_cfg = lambda: worker.cfg.setdefault("alerts", {})
    popups_var = tk.BooleanVar(value=alerts_cfg().get("windows_notification", True))
    sound_var = tk.BooleanVar(value=alerts_cfg().get("sound", True))

    def toggle_alerts():
        alerts_cfg()["windows_notification"] = bool(popups_var.get())
        alerts_cfg()["sound"] = bool(sound_var.get())
        worker.save_cfg()                    # also updates Settings.xlsx (Alerts section)
        worker.last_excel_try = 0.0
        if not popups_var.get():
            for w in list(popups):
                w.destroy()
            popups.clear()
        paint_alert_buttons()

    # big, clear switches at the top of the window
    pop_btn = tk.Button(top, font=("Segoe UI", 10, "bold"), padx=10, relief="raised", cursor="hand2",
                        command=lambda: (popups_var.set(not popups_var.get()), toggle_alerts()))
    snd_btn = tk.Button(top, font=("Segoe UI", 10), padx=8, relief="raised", cursor="hand2",
                        command=lambda: (sound_var.set(not sound_var.get()), toggle_alerts()))

    def paint_alert_buttons():
        on = popups_var.get()
        pop_btn.config(text="Pop-up alerts: ON  (click to turn off)" if on else "Pop-up alerts: OFF  (click to turn on)",
                       bg="#d9f2d9" if on else "#ffd6d6", activebackground="#c4e8c4" if on else "#f5c2c2")
        snd = sound_var.get()
        snd_btn.config(text="Sound: ON" if snd else "Sound: OFF", bg="#d9f2d9" if snd else "#ffd6d6")

    first = top.winfo_children()[0]          # packed ahead of the status text so they're never squeezed out
    snd_btn.pack(side="right", padx=(4, 10), before=first)
    pop_btn.pack(side="right", padx=4, before=first)
    for w in top.winfo_children():
        if isinstance(w, ttk.Button):                  # keep "Scan / check now" full size too
            w.pack_configure(before=first)
    paint_alert_buttons()

    def phone_dialog():
        import extras
        import secrets
        a = alerts_cfg()
        dlg = tk.Toplevel(root)
        dlg.title("Phone alerts")
        dlg.transient(root)
        dlg.resizable(False, False)
        f = ttk.Frame(dlg, padding=12)
        f.pack(fill="both")
        v_svc = tk.StringVar(value=str(a.get("phone") or "off") if str(a.get("phone")) in ("ntfy", "telegram") else "off")
        v_what = tk.StringVar(value="all alerts" if str(a.get("phone_what", "sell")).startswith("all") else "sell alerts and warnings only")
        v_topic = tk.StringVar(value=a.get("ntfy_topic") or f"stockmonitor-{secrets.token_hex(5)}")
        v_tok = tk.StringVar(value=a.get("telegram_token") or "")
        v_chat = tk.StringVar(value=str(a.get("telegram_chat_id") or ""))
        rows = [("Send alerts to my phone with", ttk.Combobox(f, textvariable=v_svc, values=("off", "ntfy", "telegram"),
                                                              state="readonly", width=12)),
                ("Which alerts", ttk.Combobox(f, textvariable=v_what, state="readonly", width=30,
                                              values=("sell alerts and warnings only", "all alerts"))),
                ("ntfy topic (keep it hard to guess)", ttk.Entry(f, textvariable=v_topic, width=34)),
                ("Telegram bot token", ttk.Entry(f, textvariable=v_tok, width=34)),
                ("Telegram chat id", ttk.Entry(f, textvariable=v_chat, width=34))]
        for r, (label, w) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=r, column=0, sticky="w", pady=3, padx=(0, 8))
            w.grid(row=r, column=1, sticky="w", pady=3)
        help_txt = ("ntfy (easiest): install the free 'ntfy' app on your phone, tap +, and subscribe to the topic "
                    "name shown above. Anyone who knows the topic name can read it, so keep it unusual.\n"
                    "Telegram: message @BotFather to make a bot and get its token, send your bot a message, then "
                    "find your chat id with @userinfobot.")
        ttk.Label(f, text=help_txt, wraplength=460, foreground="#555555").grid(row=len(rows), column=0, columnspan=2,
                                                                             sticky="w", pady=(8, 4))
        status = tk.StringVar()
        ttk.Label(f, textvariable=status).grid(row=len(rows) + 1, column=0, columnspan=2, sticky="w")

        def apply():
            a["phone"] = v_svc.get()
            a["phone_what"] = "all" if v_what.get().startswith("all") else "sell"
            a["ntfy_topic"] = v_topic.get().strip()
            a["telegram_token"] = v_tok.get().strip()
            a["telegram_chat_id"] = v_chat.get().strip()

        def test():
            apply()
            status.set("Sending...")
            dlg.update_idletasks()
            problem = extras.send_phone(worker.cfg, "Stock Monitor test", "Phone alerts are working.")
            status.set(problem or "Sent. Check your phone.")

        def save():
            apply()
            worker.save_cfg()
            worker.last_excel_try = 0.0
            dlg.destroy()

        bb = ttk.Frame(f)
        bb.grid(row=len(rows) + 2, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(bb, text="Send test", command=test).pack(side="left", padx=4)
        ttk.Button(bb, text="Save", command=save).pack(side="left", padx=4)
        ttk.Button(bb, text="Cancel", command=dlg.destroy).pack(side="left")
        dlg.grab_set()

    ttk.Button(btns, text="Phone alerts...", command=phone_dialog).pack(side="right", padx=6)

    # ---- updates from GitHub
    upd_btn = tk.Button(btns, text="Check for updates", padx=8, cursor="hand2")
    upd_btn.pack(side="right", padx=6)
    upd_state: dict = {}

    def found_update(info, quiet: bool):
        upd_state["info"] = info
        if info.get("error"):
            upd_btn.config(text="Check for updates", bg="SystemButtonFace" if sys.platform == "win32" else "#d9d9d9")
            if not quiet:
                messagebox.showwarning("Check for updates", info["error"])
            return
        if not info.get("newer"):
            upd_btn.config(text="Check for updates")
            if not quiet:
                messagebox.showinfo("Check for updates",
                                    f"You have the latest version ({APP_VERSION}).")
            return
        upd_btn.config(text=f"⬆ Update to {info['version']}", bg="#FFD966")
        if not quiet:
            install_update()

    def check_updates(quiet: bool = False):
        import extras
        upd_btn.config(text="Checking...")

        def run():
            info = extras.latest_release(APP_VERSION)
            root.after(0, lambda: found_update(info, quiet))
        threading.Thread(target=run, daemon=True).start()

    def install_update():
        import extras
        info = upd_state.get("info") or {}
        if not info.get("newer"):
            return check_updates()
        notes = (info.get("notes") or "").strip()
        if not messagebox.askyesno("Update Stock Monitor",
                                   f"Version {info['version']} is available (you have {APP_VERSION}).\n\n"
                                   + (notes[:600] + "\n\n" if notes else "")
                                   + "Download and install it now? Stock Monitor will close, the installer "
                                     "will open, and your settings, favourites and trades are kept."):
            return
        upd_btn.config(text="Downloading update...")

        def run():
            try:
                path = extras.download_release(info, lambda pct: root.after(
                    0, lambda: upd_btn.config(text=f"Downloading update... {pct}%")))
            except Exception as e:
                root.after(0, lambda: (upd_btn.config(text=f"⬆ Update to {info['version']}"),
                                       messagebox.showerror("Update", f"Couldn't download the update: {e}")))
                return
            root.after(0, lambda: launch(path))
        threading.Thread(target=run, daemon=True).start()

    def launch(path):
        import subprocess
        try:
            subprocess.Popen([str(path)], close_fds=True)
        except Exception as e:
            messagebox.showerror("Update", f"Couldn't start the installer: {e}\n\nIt was saved to {path}")
            return
        log(f"Installing update {upd_state['info']['version']}")
        on_close_for_update()

    def on_close_for_update():
        try:
            with lock:
                save_positions(positions)
        except Exception:
            pass
        try:
            _single_instance.close()       # let the new version start straight away
        except Exception:
            pass
        root.destroy()
        os._exit(0)

    upd_btn.config(command=lambda: install_update() if (upd_state.get("info") or {}).get("newer") else check_updates())
    root.after(15000, lambda: check_updates(quiet=True))

    log_box = tk.Listbox(root, height=4)
    log_box.pack(fill="x", padx=8, pady=(0, 8))

    def refresh_positions():
        pos_tv.delete(*pos_tv.get_children())
        with lock:
            for i, p in enumerate(positions):
                now = p.last_price or 0
                pl = (now / p.buy_price - 1) * 100 if now else 0
                plv = f"{(now - p.buy_price) * p.shares:+.2f}" if now and p.shares else ""
                tag = "sell" if p.advice.lower().startswith(("sell", "consider", "market closes")) else ("up" if pl > 0 else "")
                pos_tv.insert("", "end", iid=str(i), tags=(tag,), values=(
                    p.ticker, f"{p.shares:g}" if p.shares else "", f"{p.buy_price:.2f}",
                    f"{now:.2f}" if now else "...", f"{pl:+.2f}%" if now else "", plv,
                    f"{p.peak:.2f}", p.flow, p.advice))

    def on_hit_double(_e):
        sel = hits_tv.selection()
        if sel:
            v = hits_tv.item(sel[0], "values")
            tk_var.set(v[1]); px_var.set(v[2])

    hits_tv.bind("<Double-1>", on_hit_double)

    # ---- pop-up alerts (bottom-right corner, stay on top, close after 20 s or on click)
    popups: list = []

    def show_popup(title: str, body: str):
        w = tk.Toplevel(root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        frame = tk.Frame(w, bg="#1F3864", padx=14, pady=10, highlightthickness=1, highlightbackground="#8FAADC")
        frame.pack(fill="both", expand=True)
        colour = "#FF8A80" if "SELL" in title.upper() else "#FFFFFF"
        bar = tk.Frame(frame, bg="#1F3864")
        bar.pack(fill="x")
        x_btn = tk.Label(bar, text="✕", fg="#FFFFFF", bg="#1F3864", font=("Segoe UI", 11, "bold"), cursor="hand2")
        x_btn.pack(side="right")
        off_btn = tk.Label(bar, text="🔕 Turn off pop-ups", fg="#1F1F1F", bg="#FFD966", padx=6,
                           font=("Segoe UI", 8, "bold"), cursor="hand2")
        off_btn.pack(side="right", padx=(0, 8))
        tk.Label(frame, text=title, fg=colour, bg="#1F3864", font=("Segoe UI", 11, "bold"),
                 anchor="w", justify="left", wraplength=360).pack(fill="x")
        tk.Label(frame, text=body, fg="#E8EEF8", bg="#1F3864", font=("Segoe UI", 9),
                 anchor="w", justify="left", wraplength=360).pack(fill="x", pady=(4, 0))
        tk.Label(frame, text="Click to open Stock Monitor", fg="#9DB3D8", bg="#1F3864",
                 font=("Segoe UI", 8)).pack(anchor="e", pady=(6, 0))
        w.update_idletasks()

        def close(_e=None):
            if w in popups:
                popups.remove(w)
            w.destroy()
            restack()

        def open_main(_e=None):
            close()
            root.deiconify()
            root.lift()
            root.focus_force()

        def turn_off(_e=None):
            popups_var.set(False)
            toggle_alerts()
            return "break"

        for widget in [w, frame, bar, *frame.winfo_children()]:
            widget.bind("<Button-1>", open_main)
        x_btn.bind("<Button-1>", lambda _e: (close(), "break")[1])
        off_btn.bind("<Button-1>", turn_off)
        popups.append(w)
        while len(popups) > 4:
            popups[0].destroy()
            popups.pop(0)
        restack()
        w.after(20000, close)

    def restack():
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        y = sh - 60
        for w in reversed(popups):
            w.update_idletasks()
            h, wd = w.winfo_reqheight(), max(w.winfo_reqwidth(), 390)
            y -= h + 8
            w.geometry(f"{wd}x{h}+{sw - wd - 16}+{y}")

    def poll():
        try:
            while True:
                toast = TOASTS.get_nowait()
                if alerts_cfg().get("windows_notification", True):
                    show_popup(*toast)
        except queue.Empty:
            pass
        # keep the tick boxes in step if the settings were changed in Settings.xlsx
        for var, key in ((popups_var, "windows_notification"), (sound_var, "sound")):
            if var.get() != bool(alerts_cfg().get(key, True)):
                var.set(bool(alerts_cfg().get(key, True)))
                paint_alert_buttons()
        try:
            while True:
                kind, data = q.get_nowait()
                if kind == "status":
                    status_var.set(data)
                elif kind == "busy":
                    busy_var.set(data)
                elif kind == "hits":
                    hits_tv.delete(*hits_tv.get_children())
                    for h in data:
                        hits_tv.insert("", "end", values=(h.time, h.ticker, f"{h.price:.2f}", f"+{h.day_pct:.1f}%",
                                                          h.score, h.flow, "; ".join(h.reasons)))
                elif kind == "positions":
                    refresh_positions()
                elif kind == "news":
                    for it in reversed(data):
                        arrow = "▲" if it.direction == "up" else "▼" if it.direction == "down" else "•"
                        iid = news_tv.insert("", 0, tags=(it.direction,), values=(
                            it.published[5:16].replace("T", " "), f"{it.impact}/5", arrow,
                            ", ".join(it.tickers), it.title, it.why, it.source))
                        news_links[iid] = it.link
                    kids = news_tv.get_children()
                    for k in kids[400:]:
                        news_tv.delete(k)
                elif kind == "claude":
                    add_rec(data)
                    ai_tv.selection_set(ai_tv.get_children()[0])
                elif kind == "claude_busy":
                    ai_status.set(data)
                    busy_var.set(data)
                elif kind == "funds":
                    show_funds()
                    show_portfolios()
                elif kind == "fund_prices":
                    fill_prices()
                elif kind == "scorecard":
                    show_scorecard()
                elif kind == "funds_busy":
                    funds_status.set(data)
                elif kind == "briefing":
                    brief_txt.delete("1.0", "end")
                    brief_txt.insert("end", data)
                elif kind == "favs":
                    fav_tv.delete(*fav_tv.get_children())
                    for r in data:
                        buy, price = r.get("purchase"), r.get("price")
                        pct = (price / buy - 1) * 100 if (buy and isinstance(price, (int, float))) else None
                        tag = "" if pct is None else ("up" if pct > 0 else "down" if pct < 0 else "")
                        fav_tv.insert("", "end", tags=(tag,), values=(
                            r["ticker"], r["market"], f"{buy:g}" if buy else "", f"{r['shares']:g}" if r.get("shares") else "",
                            f"{price:.2f}" if isinstance(price, (int, float)) else "",
                            f"{pct:+.2f}%" if pct is not None else "", r.get("flow") or "",
                            r.get("earnings") or "", r.get("notes") or ""))
                elif kind == "info":
                    log_box.insert(0, f"{dt.datetime.now():%H:%M}  {data}")
                    busy_var.set(data)
                elif kind == "sell":
                    log_box.insert(0, f"{dt.datetime.now():%H:%M}  {data}")
        except queue.Empty:
            pass
        poll.n += 1
        if poll.n % 120 == 1:        # every minute
            try:
                show_heat()
            except Exception as e:
                log(f"hot or not: {e}")
        if poll.n % 4 == 0:          # every 2 s: put re-filled lists back in the order you chose
            resort_all()
        root.after(500, poll)

    poll.n = 0

    # One shared list: trades entered in older versions become favourites with a purchase price
    info = cfg.get("favourites_info") or {}
    moved = False
    for p in list(positions):
        if not (info.get(p.ticker) or {}).get("purchase"):
            settings_sync.set_favourite(worker.cfg, p.ticker, p.buy_price, p.shares)
            moved = True
    if moved:
        worker.save_cfg()
    worker.sync_positions()
    worker.send_favs()

    refresh_positions()
    threading.Thread(target=worker.update_journal, daemon=True).start()
    worker.start()
    poll()
    root.mainloop()


if __name__ == "__main__":
    import os
    if sys.stdout is None:          # the .exe has no console window
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    try:
        run_gui()
    except Exception:
        log("Stock Monitor crashed:\n" + traceback.format_exc())
        try:
            from tkinter import messagebox
            messagebox.showerror("Stock Monitor", "Something went wrong and Stock Monitor has to close.\n"
                                 f"Details are in {LOG_FILE}")
        except Exception:
            pass
        raise
