"""
Extras for Stock Monitor:

* money in pounds: converts US profit/loss with the pound/dollar rate and takes off dealing fees
* phone notifications: free, through the ntfy app or a Telegram bot
* scorecard: checks how the "moving up" alerts and Claude's views actually turned out

Nothing here trades or touches a broker account.
"""
from __future__ import annotations

import datetime as dt
import json
import threading

from paths import DATA

SCORE_FILE = DATA / "scorecard.json"
_lock = threading.Lock()


# ---------------------------------------------------------------- pounds and fees
def is_london(ticker: str) -> bool:
    return ticker.upper().endswith(".L")


def to_gbp(ticker: str, amount: float, gbpusd: float) -> float:
    """An amount in the stock's own price units (pence for London, dollars for US) in pounds."""
    if is_london(ticker):
        return amount / 100
    return amount / gbpusd if gbpusd else amount


def fees_gbp(cfg: dict, ticker: str, buy_value: float, sell_value: float | None, gbpusd: float) -> float:
    """Dealing costs in pounds for one trade: a fixed fee per deal (buy, and sell if sold) plus,
    for US stocks, the broker's currency conversion fee on each deal's value."""
    f = cfg.get("fees") or {}
    legs = 1 if sell_value is None else 2
    out = float(f.get("per_deal_gbp") or 0) * legs
    if not is_london(ticker):
        pct = float(f.get("fx_fee_pct") or 0) / 100
        out += pct * (to_gbp(ticker, buy_value, gbpusd) + (to_gbp(ticker, sell_value, gbpusd) if sell_value else 0))
    return out


# ---------------------------------------------------------------- phone notifications
def phone_enabled(cfg: dict) -> bool:
    a = cfg.get("alerts") or {}
    svc = str(a.get("phone") or "off").lower()
    return (svc == "ntfy" and bool(a.get("ntfy_topic"))) or \
        (svc == "telegram" and bool(a.get("telegram_token")) and bool(a.get("telegram_chat_id")))


def send_phone(cfg: dict, title: str, body: str) -> str:
    """Send one notification to the phone. Returns '' or a short problem."""
    import requests
    a = cfg.get("alerts") or {}
    svc = str(a.get("phone") or "off").lower()
    try:
        if svc == "ntfy":
            server = str(a.get("ntfy_server") or "https://ntfy.sh").rstrip("/")
            r = requests.post(f"{server}/{a['ntfy_topic']}", data=body.encode("utf-8"), timeout=15,
                              headers={"Title": title.encode("ascii", "replace").decode(), "Tags": "chart_with_upwards_trend"})
        elif svc == "telegram":
            r = requests.post(f"https://api.telegram.org/bot{a['telegram_token']}/sendMessage", timeout=15,
                              json={"chat_id": a["telegram_chat_id"], "text": f"{title}\n{body}"})
        else:
            return "phone notifications are switched off"
        if r.status_code >= 400:
            return f"{svc} said {r.status_code}: {r.text[:120]}"
        return ""
    except Exception as e:
        return f"{svc}: {e}"


IMPORTANT = ("SELL", "Position alert", "Daily loss", "Data feed", "Your stop", "Your target")


def wants_phone(cfg: dict, title: str) -> bool:
    if not phone_enabled(cfg):
        return False
    what = str((cfg.get("alerts") or {}).get("phone_what") or "sell").lower()
    return what.startswith("all") or title.startswith(IMPORTANT)


# ---------------------------------------------------------------- scorecard
HORIZONS_MIN = (30, 60, 240)          # "moving up" alerts: price this many minutes later
HORIZONS_DAYS = (1, 5, 20)            # Claude's views: close this many trading days later
BULLISH = ("Strong buy", "Buy")
BEARISH = ("Sell", "Strong sell", "Avoid")


def _load() -> dict:
    try:
        return json.loads(SCORE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"alerts": {}, "claude": {}}


def _save(d: dict) -> None:
    tmp = SCORE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    tmp.replace(SCORE_FILE)


def _local(ts: str):
    import pandas as pd
    t = pd.Timestamp(ts)
    if t.tzinfo is None:
        t = t.tz_localize(dt.datetime.now().astimezone().tzinfo)
    return t


def _score_of(details: str) -> int | None:
    import re
    m = re.search(r"score (\d+)", details or "")
    return int(m.group(1)) if m else None


def update(alerts: list[dict], recs: list[dict], download) -> int:
    """Fill in outcomes that are now known. download(tickers, interval, period) -> {ticker: bars}.
    Returns how many outcomes were added."""
    import pandas as pd
    with _lock:
        d = _load()
    now = pd.Timestamp.now(tz=dt.datetime.now().astimezone().tzinfo)
    for a in alerts:
        if a.get("type") != "Buy idea" or not a.get("price"):
            continue
        key = f"{a['time']}|{a['ticker']}"
        d["alerts"].setdefault(key, {"ticker": a["ticker"], "time": a["time"], "price": a["price"],
                                     "score": _score_of(a.get("details", "")), "after": {}})
    for r in recs:
        if not r.get("price") or not r.get("time"):
            continue
        key = f"{r['time']}|{r['ticker']}"
        d["claude"].setdefault(key, {"ticker": r["ticker"], "time": r["time"], "price": r["price"],
                                     "verdict": r.get("verdict"), "after": {}})
    added = 0

    # moving-up alerts: 5-minute bars (Yahoo keeps these for about 60 days)
    todo = {}
    for k, e in d["alerts"].items():
        t = _local(e["time"])
        if now - t > pd.Timedelta(days=55):
            continue
        if any(str(h) not in e["after"] and now >= t + pd.Timedelta(minutes=h) for h in HORIZONS_MIN):
            todo.setdefault(e["ticker"], []).append(e)
    if todo:
        bars = download(list(todo), "5m", "1mo")
        for tk, entries in todo.items():
            b = bars.get(tk)
            if b is None or b.empty:
                continue
            close = b["Close"].dropna()
            for e in entries:
                t = _local(e["time"]).tz_convert(close.index.tz)
                day = close[[ts.date() == t.date() for ts in close.index]]
                day_over = len(close) and close.index[-1].date() > t.date()
                for h in HORIZONS_MIN:
                    if str(h) in e["after"]:
                        continue
                    later = day[day.index >= t + pd.Timedelta(minutes=h)]
                    if len(later):
                        px = float(later.iloc[0])
                    elif day_over and len(day):
                        px = float(day.iloc[-1])         # market shut first: the day's closing price
                    else:
                        continue
                    e["after"][str(h)] = round((px / e["price"] - 1) * 100, 3)
                    added += 1

    # Claude's views: daily closes
    todo = {}
    for k, e in d["claude"].items():
        if len(e["after"]) < len(HORIZONS_DAYS):
            todo.setdefault(e["ticker"], []).append(e)
    if todo:
        bars = download(list(todo), "1d", "6mo")
        for tk, entries in todo.items():
            b = bars.get(tk)
            if b is None or b.empty:
                continue
            close = b["Close"].dropna()
            for e in entries:
                day0 = _local(e["time"]).date()
                after = close[[ts.date() > day0 for ts in close.index]]
                for n in HORIZONS_DAYS:
                    if str(n) not in e["after"] and len(after) >= n and after.index[n - 1].date() < now.date():
                        e["after"][str(n)] = round((float(after.iloc[n - 1]) / e["price"] - 1) * 100, 3)
                        added += 1
    with _lock:
        _save(d)
    return added


def summary() -> list[tuple]:
    """Rows for the Scorecard tab: (what, horizon, count, % went up / % right, average move %)."""
    d = _load()
    rows = []

    def stats(vals, right):
        if not vals:
            return 0, None, None
        return len(vals), 100 * sum(right(v) for v in vals) / len(vals), sum(vals) / len(vals)

    groups = [("All 'moving up' alerts", lambda e: True)]
    scores = sorted({e.get("score") for e in d["alerts"].values() if e.get("score") is not None})
    groups += [(f"  alerts with score {s}", (lambda s: lambda e: e.get("score") == s)(s)) for s in scores]
    for name, test in groups:
        for h in HORIZONS_MIN:
            vals = [e["after"][str(h)] for e in d["alerts"].values() if test(e) and str(h) in e["after"]]
            n, pct, avg = stats(vals, lambda v: v > 0)
            label = f"{h} min" if h < 60 else f"{h // 60} hour{'s' if h > 60 else ''}"
            rows.append((name, label, n, pct, avg, "went up"))
    for name, vs, right in (("Claude: Buy / Strong buy", BULLISH, lambda v: v > 0),
                            ("Claude: Sell / Strong sell / Avoid", BEARISH, lambda v: v < 0),
                            ("Claude: Hold", ("Hold",), lambda v: abs(v) < 3)):
        for n_days in HORIZONS_DAYS:
            vals = [e["after"][str(n_days)] for e in d["claude"].values()
                    if e.get("verdict") in vs and str(n_days) in e["after"]]
            n, pct, avg = stats(vals, right)
            rows.append((name, f"{n_days} day{'s' if n_days > 1 else ''}", n, pct, avg,
                         "went up" if vs == BULLISH else "fell" if vs == BEARISH else "moved < 3%"))
    return rows


MIN_RESULTS = 10


def verdict(n: int, pct: float | None, avg: float | None) -> tuple[str, str]:
    """Plain-English judgement of a hit rate. Returns (text, tag) with tag good / bad / plain."""
    if not n or pct is None:
        return "No results yet", "plain"
    if n < MIN_RESULTS:
        return f"Too early to tell ({n} of {MIN_RESULTS} needed)", "plain"
    if pct >= 60 and (avg or 0) > 0:
        return "Promising: clearly better than chance", "good"
    if pct >= 55 and (avg or 0) > 0:
        return "Slightly better than a coin flip", "good"
    if pct >= 45:
        return "About a coin flip: no real edge", "plain"
    return "Worse than chance: be careful", "bad"


def plain_summary() -> list[tuple[str, str, str]]:
    """A few sentences for the top of the Scorecard tab: (headline, tag, sentence)."""
    rows = summary()
    out = []

    def pick(what, after):
        return next((r for r in rows if r[0] == what and r[1] == after), None)

    for what, after, label, verb in (
            ("All 'moving up' alerts", "1 hour", "'Moving up' alerts", "the price was higher"),
            ("Claude: Buy / Strong buy", "5 days", "Claude's Buy calls", "the price was higher"),
            ("Claude: Sell / Strong sell / Avoid", "5 days", "Claude's Sell / Avoid calls", "the price had fallen")):
        r = pick(what, after)
        n, pct, avg = (r[2], r[3], r[4]) if r else (0, None, None)
        text, tag = verdict(n, pct, avg)
        if not n:
            line = f"No results yet. Each one is checked {after} after it was given."
        else:
            hits = round(n * pct / 100)
            line = (f"{after} later, {verb} {hits} times out of {n} ({pct:.0f}%), "
                    f"with an average change of {avg:+.2f}%.")
        out.append((f"{label}: {text}.", tag, line))
    # best alert score, if there is enough data
    best = [r for r in rows if r[0].strip().startswith("alerts with score") and r[1] == "1 hour"
            and r[2] >= MIN_RESULTS and r[3] is not None]
    if len(best) >= 2:
        b = max(best, key=lambda r: r[3])
        out.append(("Tip:", "plain", f"{b[0].strip().capitalize()} worked best ({b[3]:.0f}% higher an hour later). "
                                     f"You could raise momentum.min_score in Settings.xlsx to only get those."))
    return out


def recent(limit: int = 200) -> list[dict]:
    """Latest alerts and Claude views with their outcomes, newest first."""
    d = _load()
    out = [dict(e, kind="Moving up") for e in d["alerts"].values()] + \
          [dict(e, kind="Claude: " + str(e.get("verdict"))) for e in d["claude"].values()]
    out.sort(key=lambda e: e["time"], reverse=True)
    return out[:limit]


# ---------------------------------------------------------------- updates (GitHub releases)
UPDATE_REPO = "peterormrod-stack/stock-monitor"
UPDATE_ASSET = "StockMonitorSetup.exe"


def _version_key(v: str) -> tuple:
    import re
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def latest_release(current: str) -> dict:
    """Ask GitHub for the newest published release.
    Returns {"newer": bool, "version", "url", "size", "notes"} or {"error": text}."""
    import requests
    try:
        r = requests.get(f"https://api.github.com/repos/{UPDATE_REPO}/releases/latest",
                         headers={"Accept": "application/vnd.github+json",
                                  "User-Agent": "StockMonitor-updater"}, timeout=20)
    except Exception as e:
        return {"error": f"Couldn't reach GitHub to check for updates ({e})."}
    if r.status_code == 404:
        return {"error": "No update has been published yet (or the GitHub project isn't public yet)."}
    if r.status_code != 200:
        return {"error": f"GitHub answered {r.status_code} when checking for updates."}
    rel = r.json()
    version = (rel.get("tag_name") or "").lstrip("vV")
    asset = next((a for a in rel.get("assets") or [] if a.get("name") == UPDATE_ASSET), None)
    if not version or not asset:
        return {"error": "The newest release on GitHub has no installer attached yet. Try again in a few minutes."}
    return {"newer": _version_key(version) > _version_key(current), "version": version,
            "url": asset["browser_download_url"], "size": asset.get("size") or 0,
            "notes": rel.get("body") or ""}


def download_release(info: dict, progress=None):
    """Download the installer to the temp folder; returns its path."""
    import tempfile
    import requests
    from pathlib import Path
    dest = Path(tempfile.gettempdir()) / f"Stock Monitor Setup {info['version']}.exe"
    part = dest.with_suffix(".part")
    with requests.get(info["url"], stream=True, timeout=60,
                      headers={"User-Agent": "StockMonitor-updater"}) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or info.get("size") or 0)
        got, last = 0, -1
        with open(part, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
                got += len(chunk)
                pct = int(got * 100 / total) if total else 0
                if progress and pct != last and pct % 5 == 0:
                    last = pct
                    progress(pct)
    if total and got != total:
        raise IOError(f"download incomplete ({got} of {total} bytes)")
    if got < 1_000_000:
        raise IOError("the downloaded file is too small to be the installer")
    part.replace(dest)
    return dest
