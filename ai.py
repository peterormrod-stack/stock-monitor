"""
Ask Claude: AI buy / hold / sell suggestions for a stock.

For each stock it gathers what the monitor knows (prices, trend and momentum
signals, valuation, analyst targets, next earnings, your position and sell
rules, recent headlines, and which big funds hold or are buying it), lets
Claude look up the latest news on the web, and asks for a balanced verdict
with entry / target / stop levels, reasons and risks.

These are AI-generated opinions for information only, NOT financial advice.

Sign-in: paste an Anthropic API key in the app (Claude settings), or set the
ANTHROPIC_API_KEY environment variable, or sign in once with `ant auth login`.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from paths import DATA

DISCLAIMER = ("Claude's suggestions are AI-generated opinions for information only, not financial advice. "
              "They can be wrong. Do your own research; you make every buy and sell decision.")

KEY_FILE = Path(os.environ.get("APPDATA", str(Path.home()))) / "Stock Monitor" / "anthropic_api_key.txt"
USAGE_FILE = DATA / "ai_usage.json"
RECS_FILE = DATA / "claude_recommendations.json"

VERDICTS = ["Strong buy", "Buy", "Hold", "Sell", "Strong sell", "Avoid"]

SYSTEM = """You are a careful, independent equity analyst helping a private investor in the UK who day-trades
US and London-listed shares and holds some positions for longer. You are given a data snapshot gathered by
their monitoring software. Your job is to give a balanced, evidence-based view on one stock.

How to work:
- Start from the data snapshot. Use web search sparingly (a few searches at most) for the latest news,
  earnings, guidance, analyst changes or events that the snapshot doesn't cover.
- Weigh both sides. When the evidence is mixed or weak, say Hold or Avoid; do not force a trade.
- If the investor already holds the stock, judge whether to keep holding, take profit or cut the loss,
  taking their purchase price and their own sell rules into account.
- State the time horizon your view applies to (intraday, days, weeks or months).
- Give concrete levels where they make sense: an entry price, a target and a stop. Use null when a level
  doesn't apply. London prices are in pence (GBp); US prices are in dollars.
- Big-fund (13F) holdings are reported up to 45 days after quarter end, so treat them as background, not timing.
- Never promise returns. Be plain-spoken and brief.

When you are done, call record_recommendation exactly once with your conclusion."""

TOOL = {
    "name": "record_recommendation",
    "description": "Record the final recommendation for this stock. Call exactly once, at the end.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": VERDICTS},
            "confidence": {"type": "integer", "description": "1 (low) to 5 (high)"},
            "horizon": {"type": "string", "description": "e.g. 'Intraday', 'A few days', '1-3 months'"},
            "summary": {"type": "string", "description": "Two or three plain-English sentences."},
            "reasons": {"type": "array", "items": {"type": "string"}, "description": "Main reasons, most important first"},
            "risks": {"type": "array", "items": {"type": "string"}, "description": "Main risks to this view"},
            "entry_price": {"type": ["number", "null"]},
            "target_price": {"type": ["number", "null"]},
            "stop_price": {"type": ["number", "null"]},
            "key_news": {"type": "array", "items": {"type": "string"}, "description": "Recent news that matters, one line each"},
        },
        "required": ["verdict", "confidence", "horizon", "summary", "reasons", "risks",
                     "entry_price", "target_price", "stop_price", "key_news"],
        "additionalProperties": False,
    },
}


class AIError(Exception):
    pass


# ---------------------------------------------------------------- credentials
def saved_key() -> str:
    try:
        return KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def save_key(key: str) -> None:
    KEY_FILE.parent.mkdir(parents=True, exist_ok=True)
    if key.strip():
        KEY_FILE.write_text(key.strip(), encoding="utf-8")
    else:
        KEY_FILE.unlink(missing_ok=True)


def client():
    import anthropic
    key = saved_key()
    # No saved key: the SDK uses ANTHROPIC_API_KEY or an `ant auth login` profile, if there is one
    return anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()


def has_credentials() -> bool:
    if saved_key() or os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return (Path.home() / ".config" / "anthropic").exists()


# ---------------------------------------------------------------- daily cap
def _usage() -> dict:
    try:
        return json.loads(USAGE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def calls_today() -> int:
    return _usage().get(dt.date.today().isoformat(), 0)


def _count_call() -> None:
    u = _usage()
    today = dt.date.today().isoformat()
    u = {today: u.get(today, 0) + 1}
    USAGE_FILE.write_text(json.dumps(u), encoding="utf-8")


# ---------------------------------------------------------------- data snapshot
def _pct(a, b):
    try:
        return round((a / b - 1) * 100, 2)
    except Exception:
        return None


def snapshot(ticker: str, position=None, sell_rules: dict | None = None, headlines: list[str] | None = None,
             fund_notes: list[str] | None = None) -> dict:
    """Everything the monitor knows about a stock, as a compact dict for the prompt."""
    import yfinance as yf
    from daytrader import ema, rsi, session_bars, vwap, next_earnings

    t = yf.Ticker(ticker)
    snap: dict = {"ticker": ticker, "as_of": dt.datetime.now().astimezone().isoformat(timespec="minutes"),
                  "currency": "GBp (pence)" if ticker.upper().endswith(".L") else "USD"}
    try:
        info = t.info or {}
    except Exception:
        info = {}
    for k in ("shortName", "sector", "industry", "marketCap", "trailingPE", "forwardPE", "priceToBook",
              "dividendYield", "beta", "targetMeanPrice", "targetLowPrice", "targetHighPrice",
              "recommendationKey", "numberOfAnalystOpinions", "shortPercentOfFloat", "revenueGrowth",
              "earningsGrowth", "profitMargins", "debtToEquity", "fiftyTwoWeekHigh", "fiftyTwoWeekLow"):
        if info.get(k) is not None:
            snap[k] = info[k]

    daily = t.history(period="1y", interval="1d")
    if not daily.empty:
        c = daily["Close"].dropna()
        last = float(c.iloc[-1])
        snap["last_close"] = round(last, 4)
        for label, n in (("change_5d_pct", 5), ("change_1m_pct", 21), ("change_3m_pct", 63), ("change_1y_pct", len(c) - 1)):
            if len(c) > n:
                snap[label] = _pct(last, float(c.iloc[-1 - n]))
        if len(c) >= 50:
            snap["vs_50_day_avg_pct"] = _pct(last, float(c.rolling(50).mean().iloc[-1]))
        if len(c) >= 200:
            snap["vs_200_day_avg_pct"] = _pct(last, float(c.rolling(200).mean().iloc[-1]))
        snap["daily_rsi14"] = round(rsi(c), 1)
        vol = daily["Volume"].dropna()
        if len(vol) > 20:
            snap["volume_vs_20d_avg"] = round(float(vol.iloc[-1] / vol.iloc[-21:-1].mean()), 2)

    intra = t.history(period="5d", interval="5m")
    if not intra.empty:
        today = session_bars(intra)
        c5 = intra["Close"].dropna()
        price = float(c5.iloc[-1])
        snap["latest_price"] = round(price, 4)
        snap["intraday_vwap"] = round(vwap(today), 4)
        snap["above_vwap"] = price > snap["intraday_vwap"]
        snap["ema9_above_ema20_5min"] = bool(ema(c5, 9).iloc[-1] > ema(c5, 20).iloc[-1])
        snap["rsi14_5min"] = round(rsi(c5), 1)
        snap["today_high"] = round(float(today["High"].max()), 4)
        snap["today_low"] = round(float(today["Low"].min()), 4)

    snap["next_earnings"] = next_earnings(ticker)

    if position is not None:
        snap["investor_position"] = {
            "purchase_price": position.buy_price, "shares": position.shares or None,
            "bought_at": position.bought_at, "highest_since_buy": position.peak,
            "gain_pct": _pct(position.last_price, position.buy_price) if position.last_price else None,
            "monitor_advice_now": position.advice}
    if sell_rules:
        snap["investor_sell_rules"] = {k: sell_rules.get(k) for k in (
            "take_profit_pct", "stop_loss_pct", "trailing_stop_pct", "trail_activates_pct")}
    if headlines:
        snap["recent_headlines"] = headlines[:15]
    try:
        for n in (t.news or [])[:10]:
            c = n.get("content", n)
            title = c.get("title")
            if title:
                when = c.get("pubDate") or c.get("providerPublishTime") or ""
                snap.setdefault("yahoo_news", []).append(f"{str(when)[:10]} {title}")
    except Exception:
        pass
    if fund_notes:
        snap["big_fund_activity"] = fund_notes[:15]
    return snap


# ---------------------------------------------------------------- the call
def analyse(snap: dict, question: str, ai_cfg: dict) -> dict:
    """Ask Claude. Returns the recommendation dict (plus ticker, time, sources, model)."""
    if not has_credentials():
        raise AIError("No Claude API key yet. Click 'Claude settings' and paste your Anthropic API key.")
    limit = int(ai_cfg.get("max_calls_per_day", 25))
    if calls_today() >= limit:
        raise AIError(f"Daily limit of {limit} Claude analyses reached (change it in Settings.xlsx).")

    tools = [TOOL]
    if ai_cfg.get("use_web_search", True):
        tools.insert(0, {"type": "web_search_20260318", "name": "web_search", "max_uses": 4})
    messages: list = [{"role": "user", "content":
                       f"{question}\n\nData snapshot from the monitoring software (JSON):\n"
                       f"{json.dumps(snap, default=str, indent=1)}"}]
    c = client()
    _count_call()
    sources: list[dict] = []
    for _ in range(6):
        resp = c.beta.messages.create(
            model=ai_cfg.get("model", "claude-opus-5-5"),
            max_tokens=16000,
            system=SYSTEM,
            thinking={"type": "adaptive"},
            output_config={"effort": ai_cfg.get("effort", "high")},
            tools=tools,
            messages=messages,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if resp.stop_reason == "refusal":
            raise AIError("Claude declined to analyse this request.")
        for b in resp.content:
            if b.type == "web_search_tool_result" and isinstance(b.content, list):
                for r in b.content:
                    if getattr(r, "url", None):
                        sources.append({"title": getattr(r, "title", ""), "url": r.url})
        rec = next((b.input for b in resp.content
                    if b.type == "tool_use" and b.name == "record_recommendation"), None)
        if rec is not None:
            out = dict(rec)
            out.update(ticker=snap["ticker"], time=dt.datetime.now().isoformat(timespec="seconds"),
                       model=resp.model, price=snap.get("latest_price") or snap.get("last_close"),
                       sources=list({s["url"]: s for s in sources}.values())[:8])
            _save_rec(out)
            return out
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason == "pause_turn":
            continue                      # long web search turn: let the server carry on
        messages.append({"role": "user", "content": "Please record your conclusion now by calling record_recommendation."})
    raise AIError("Claude didn't return a recommendation. Try again.")


def _save_rec(rec: dict) -> None:
    try:
        recs = json.loads(RECS_FILE.read_text(encoding="utf-8"))
    except Exception:
        recs = []
    recs.append(rec)
    RECS_FILE.write_text(json.dumps(recs[-500:], indent=1, default=str), encoding="utf-8")


def load_recs() -> list[dict]:
    try:
        return json.loads(RECS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []


QUESTIONS = {
    "stock": "Should I buy this stock now, wait, or avoid it? If I already hold it, should I keep holding, take profit or sell?",
    "holding": "I hold this stock. Based on everything here, should I keep holding, take some profit, or sell now?",
    "momentum": ("My monitor flagged this stock as starting an upward run today. Is this a good day-trade entry, "
                 "or is it likely to fade? Give an entry, target and stop if it's a buy."),
    "sell_alert": ("My monitor just raised a sell alert on this holding (see monitor_advice_now). "
                   "Do you agree I should sell now, or is there a good reason to hold?"),
}
