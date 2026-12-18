"""
Stock Alert Agent
-----------------
Checks your watchlist and holdings once a day and alerts you when:
  * a watchlist stock looks attractively priced (several "buy" signals at once)
  * a stock you own hits an exit rule (stop loss, trailing stop, take profit, trend break)

It never logs in to or trades on any platform. It only reads public market data
from Yahoo Finance. Signals are rules you set in config.yaml, not financial advice.

Usage:
    python agent.py              # run a check now
    python agent.py --test       # run and alert even for things already alerted
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import smtplib
import sys
import webbrowser
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

import pandas as pd
import yaml

HERE = Path(__file__).resolve().parent
STATE_FILE = HERE / "state.json"
REPORT_DIR = HERE / "reports"
LOG_FILE = HERE / "agent.log"


# ----------------------------------------------------------------- data types
@dataclass
class Signal:
    key: str          # stable id, used to avoid repeat alerts
    text: str         # human readable reason


@dataclass
class StockResult:
    ticker: str
    kind: str                     # "watch" or "holding"
    price: float | None = None
    currency: str = ""
    name: str = ""
    metrics: dict = field(default_factory=dict)
    signals: list[Signal] = field(default_factory=list)
    alert: bool = False
    error: str = ""


# ----------------------------------------------------------------- helpers
def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def rsi(close: pd.Series, period: int = 14) -> float:
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, 1e-12)
    return float((100 - 100 / (1 + rs)).iloc[-1])


def pct(a: float, b: float) -> float:
    """% change from b to a."""
    return (a / b - 1) * 100


def fetch(ticker: str, start: dt.date | None = None):
    import yfinance as yf

    t = yf.Ticker(ticker)
    period_start = min(start, dt.date.today() - dt.timedelta(days=400)) if start else None
    hist = (t.history(start=period_start.isoformat()) if period_start
            else t.history(period="13mo"))
    if hist.empty:
        raise ValueError("no price data (check the ticker symbol)")
    try:
        info = t.info or {}
    except Exception:  # Yahoo sometimes fails on info; prices are what matter
        info = {}
    return hist, info


# ----------------------------------------------------------------- analysis
def base_metrics(hist: pd.DataFrame, info: dict) -> dict:
    close = hist["Close"].dropna()
    last_year = close[close.index >= close.index[-1] - pd.Timedelta(days=365)]
    m = {
        "price": float(close.iloc[-1]),
        "rsi14": rsi(close),
        "high_52w": float(last_year.max()),
        "low_52w": float(last_year.min()),
        "dma50": float(close.rolling(50).mean().iloc[-1]) if len(close) >= 50 else None,
        "dma200": float(close.rolling(200).mean().iloc[-1]) if len(close) >= 200 else None,
        "forward_pe": info.get("forwardPE"),
        "trailing_pe": info.get("trailingPE"),
        "target_mean": info.get("targetMeanPrice"),
        "day_change_pct": pct(close.iloc[-1], close.iloc[-2]) if len(close) > 1 else 0.0,
    }
    # Previous close vs 200 DMA, to detect a fresh break
    if len(close) >= 201:
        m["prev_close"] = float(close.iloc[-2])
        m["prev_dma200"] = float(close.rolling(200).mean().iloc[-2])
    return m


def buy_signals(m: dict, item: dict, r: dict) -> list[Signal]:
    s: list[Signal] = []
    p = m["price"]
    if m["rsi14"] < r["rsi_oversold"]:
        s.append(Signal("rsi_oversold", f"Oversold: RSI {m['rsi14']:.0f} (below {r['rsi_oversold']})"))
    dd = pct(p, m["high_52w"])
    if -dd >= r["drawdown_from_high_pct"]:
        s.append(Signal("drawdown", f"{-dd:.0f}% below its 52-week high of {m['high_52w']:.2f}"))
    if pct(p, m["low_52w"]) <= r["near_52w_low_pct"]:
        s.append(Signal("near_low", f"Within {pct(p, m['low_52w']):.0f}% of its 52-week low ({m['low_52w']:.2f})"))
    if m["dma200"] and -pct(p, m["dma200"]) >= r["below_200dma_pct"]:
        s.append(Signal("below_200dma", f"{-pct(p, m['dma200']):.0f}% below its 200-day average"))
    if m["target_mean"] and pct(m["target_mean"], p) >= r["analyst_upside_pct"]:
        s.append(Signal("analyst_upside", f"Analyst average target {m['target_mean']:.2f} is {pct(m['target_mean'], p):.0f}% above price"))
    if item.get("buy_below") and p <= item["buy_below"]:
        s.append(Signal("buy_below", f"Price {p:.2f} is at or below your buy target {item['buy_below']}"))
    fpe = m["forward_pe"]
    if item.get("max_forward_pe") and fpe and fpe <= item["max_forward_pe"]:
        s.append(Signal("cheap_pe", f"Forward P/E {fpe:.1f} is below your limit of {item['max_forward_pe']}"))
    return s


def exit_signals(m: dict, hist: pd.DataFrame, item: dict, r: dict) -> list[Signal]:
    s: list[Signal] = []
    p = m["price"]
    buy = float(item["buy_price"])
    stop = item.get("stop_loss_pct", r["stop_loss_pct"])
    trail = item.get("trailing_stop_pct", r["trailing_stop_pct"])
    tp = item.get("take_profit_pct", r["take_profit_pct"])

    gain = pct(p, buy)
    m["gain_pct"] = gain
    if gain <= -stop:
        s.append(Signal("stop_loss", f"STOP LOSS: down {-gain:.1f}% from your buy price {buy:.2f} (rule: {stop}%)"))
    if gain >= tp:
        s.append(Signal("take_profit", f"TAKE PROFIT: up {gain:.1f}% from your buy price (target: {tp}%)"))

    close = hist["Close"].dropna()
    if item.get("buy_date"):
        since = pd.Timestamp(str(item["buy_date"])).tz_localize(close.index.tz)
        close = close[close.index >= since]
    if not close.empty:
        peak = float(max(close.max(), buy))
        m["peak_since_buy"] = peak
        off_peak = -pct(p, peak)
        if off_peak >= trail and peak > buy:
            s.append(Signal("trailing_stop", f"TRAILING STOP: {off_peak:.1f}% below the high of {peak:.2f} since you bought (rule: {trail}%)"))

    if m["rsi14"] > r["rsi_overbought"]:
        s.append(Signal("rsi_overbought", f"Overbought: RSI {m['rsi14']:.0f} (above {r['rsi_overbought']}), consider trimming"))
    if r.get("exit_on_break_below_200dma") and m.get("prev_dma200"):
        if m["prev_close"] >= m["prev_dma200"] and p < m["dma200"]:
            s.append(Signal("break_200dma", "Trend break: just closed below its 200-day average"))
    return s


# ----------------------------------------------------------------- state
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def is_new(state: dict, ticker: str, sig: Signal, days: int) -> bool:
    last = state.get(ticker, {}).get(sig.key)
    if not last:
        return True
    return (dt.date.today() - dt.date.fromisoformat(last)).days >= days


def mark(state: dict, ticker: str, sig: Signal) -> None:
    state.setdefault(ticker, {})[sig.key] = dt.date.today().isoformat()


# ----------------------------------------------------------------- outputs
def write_report(results: list[StockResult], summary: str) -> Path:
    REPORT_DIR.mkdir(exist_ok=True)

    def row(res: StockResult) -> str:
        m = res.metrics
        cls = "alert" if res.alert else ""
        sigs = "<br>".join(html.escape(x.text) for x in res.signals) or "-"
        extra = f"{m['gain_pct']:+.1f}%" if "gain_pct" in m else ""
        fmt = lambda v, f="{:.2f}": f.format(v) if isinstance(v, (int, float)) else "-"
        return (f"<tr class='{cls}'><td><b>{html.escape(res.ticker)}</b><br><small>{html.escape(res.name)}</small></td>"
                f"<td>{fmt(res.price)} {html.escape(res.currency)}</td><td>{fmt(m.get('day_change_pct'), '{:+.1f}%')}</td>"
                f"<td>{extra}</td><td>{fmt(m.get('rsi14'), '{:.0f}')}</td>"
                f"<td>{fmt(m.get('low_52w'))} - {fmt(m.get('high_52w'))}</td>"
                f"<td>{fmt(m.get('forward_pe'), '{:.1f}')}</td><td>{sigs}</td></tr>")

    def table(title, rows):
        if not rows:
            return ""
        return (f"<h2>{title}</h2><table><tr><th>Stock</th><th>Price</th><th>Today</th><th>Your gain</th>"
                f"<th>RSI</th><th>52w range</th><th>Fwd P/E</th><th>Signals</th></tr>{''.join(rows)}</table>")

    holds = [row(r) for r in results if r.kind == "holding" and not r.error]
    watch = [row(r) for r in results if r.kind == "watch" and not r.error]
    errs = "".join(f"<li>{html.escape(r.ticker)}: {html.escape(r.error)}</li>" for r in results if r.error)
    ai = f"<div class='ai'><h2>AI summary</h2><p>{html.escape(summary).replace(chr(10), '<br>')}</p></div>" if summary else ""
    page = f"""<!DOCTYPE html><html><head><meta charset='utf-8'><title>Stock alerts {dt.date.today()}</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222}}table{{border-collapse:collapse;width:100%;margin-bottom:24px}}
td,th{{border-bottom:1px solid #ddd;padding:8px;text-align:left;vertical-align:top;font-size:14px}}th{{background:#f4f4f4}}
tr.alert{{background:#fff4d6}}.ai{{background:#eef4ff;padding:12px 16px;border-radius:8px}}small{{color:#777}}</style></head><body>
<h1>Stock alerts, {dt.datetime.now():%A %d %B %Y %H:%M}</h1>{ai}
{table('Your holdings (exit rules)', holds)}{table('Watchlist (buy signals)', watch)}
{'<h2>Problems</h2><ul>' + errs + '</ul>' if errs else ''}
<p><small>Rule-based signals from public Yahoo Finance data. Not financial advice. Highlighted rows have new alerts.</small></p></body></html>"""
    out = REPORT_DIR / "latest.html"
    out.write_text(page, encoding="utf-8")
    (REPORT_DIR / f"{dt.date.today()}.html").write_text(page, encoding="utf-8")
    return out


def notify_windows(title: str, body: str, report: Path | None) -> None:
    try:
        from win11toast import toast
        kw = {"on_click": report.as_uri()} if report else {}
        toast(title, body[:250], **kw)
    except Exception as e:
        log(f"Windows notification failed ({e}); see the report instead")


def send_email(cfg: dict, subject: str, body: str, report: Path | None) -> None:
    pw = os.environ.get("STOCK_AGENT_EMAIL_PASSWORD")
    if not pw:
        log("Email enabled but STOCK_AGENT_EMAIL_PASSWORD is not set; skipping email")
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, cfg["from_address"], cfg["to_address"]
    msg.set_content(body)
    if report:
        msg.add_alternative(report.read_text(encoding="utf-8"), subtype="html")
    with smtplib.SMTP(cfg["smtp_server"], cfg["smtp_port"]) as s:
        s.starttls()
        s.login(cfg["from_address"], pw)
        s.send_message(msg)
    log("Email sent")


def ai_summary(cfg: dict, alerts_text: str) -> str:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        log("AI summary enabled but ANTHROPIC_API_KEY is not set; skipping")
        return ""
    try:
        import anthropic
        client = anthropic.Anthropic()
        msg = client.messages.create(
            model=cfg.get("model", "claude-sonnet-5-5"),
            max_tokens=600,
            messages=[{"role": "user", "content": (
                "You are helping a private investor review today's rule-based stock alerts. "
                "In under 150 words, plain English, summarise what fired and what the investor might "
                "want to look into before acting. Do not give definitive buy/sell instructions.\n\n" + alerts_text)}],
        )
        return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    except Exception as e:
        log(f"AI summary failed: {e}")
        return ""


# ----------------------------------------------------------------- main
def run(force: bool = False) -> int:
    cfg = yaml.safe_load((HERE / "config.yaml").read_text(encoding="utf-8"))
    rules, alerts_cfg = cfg["rules"], cfg.get("alerts", {})
    repeat_days = alerts_cfg.get("repeat_same_alert_after_days", 3)
    state = load_state()
    results: list[StockResult] = []

    jobs = [("holding", h) for h in cfg.get("holdings") or []] + \
           [("watch", w) for w in cfg.get("watchlist") or []]
    for kind, item in jobs:
        res = StockResult(ticker=item["ticker"], kind=kind)
        try:
            start = dt.date.fromisoformat(str(item["buy_date"])) if item.get("buy_date") else None
            hist, info = fetch(res.ticker, start)
            m = base_metrics(hist, info)
            res.price, res.metrics = m["price"], m
            res.currency = info.get("currency", "")
            res.name = info.get("shortName", "")
            if kind == "holding":
                res.signals = exit_signals(m, hist, item, rules)
                fire = res.signals
            else:
                res.signals = buy_signals(m, item, rules)
                fire = res.signals if len(res.signals) >= rules["min_buy_score"] or \
                    any(x.key == "buy_below" for x in res.signals) else []
            new = [x for x in fire if force or is_new(state, res.ticker, x, repeat_days)]
            if new:
                res.alert = True
                for x in fire:
                    mark(state, res.ticker, x)
        except Exception as e:
            res.error = str(e)
            log(f"{res.ticker}: {e}")
        results.append(res)

    alerted = [r for r in results if r.alert]
    lines = []
    for r in alerted:
        head = "EXIT CHECK" if r.kind == "holding" else "BUY IDEA"
        lines.append(f"{head} {r.ticker} @ {r.price:.2f} {r.currency}: " + "; ".join(x.text for x in r.signals))
    alerts_text = "\n".join(lines)

    summary = ai_summary(cfg.get("ai_summary", {}), alerts_text) \
        if alerted and cfg.get("ai_summary", {}).get("enabled") else ""
    report = write_report(results, summary) if alerts_cfg.get("html_report", True) else None

    if alerted:
        title = f"Stock alerts: {len(alerted)} stock(s) need a look"
        log(title + "\n  " + alerts_text.replace("\n", "\n  "))
        if alerts_cfg.get("windows_notification", True) and sys.platform == "win32":
            notify_windows(title, alerts_text, report)
        if alerts_cfg.get("email", {}).get("enabled"):
            send_email(alerts_cfg["email"], title, (summary + "\n\n" if summary else "") + alerts_text, report)
        if report and alerts_cfg.get("open_report_when_alerts", True):
            webbrowser.open(report.as_uri())
    else:
        log(f"Checked {len(results)} stocks, no new alerts")

    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test", action="store_true", help="alert on everything, ignoring past alerts")
    sys.exit(run(force=ap.parse_args().test))
