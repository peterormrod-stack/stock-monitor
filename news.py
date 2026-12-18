"""
News watcher for the Day-Trading Monitor.

While the market is closed (evenings, overnight, weekends, before the open) it
reads financial news feeds every few minutes and picks out headlines that could
move the market or the stocks you care about. Before the market opens it builds
a short "pre-market briefing".

Scoring is done with keyword rules by default. If you set an ANTHROPIC_API_KEY
and turn on `use_claude` in daytrader.yaml, Claude rates each new headline's
likely impact instead, which is much smarter about context.
"""
from __future__ import annotations

import calendar
import datetime as dt
import json
import os
import re
from dataclasses import dataclass, field, asdict
from pathlib import Path

from paths import DATA as HERE
SEEN_FILE = HERE / "news_seen.json"

# ---------------------------------------------------------------- keyword rules
MACRO = {  # market-wide movers
    r"\bfed\b|federal reserve|fomc|powell|rate (cut|hike)|interest rates?": 3,
    r"\bcpi\b|inflation|\bpce\b|jobs report|payrolls|unemployment rate|\bgdp\b|recession": 3,
    r"tariff|trade war|sanction|export ban|government shutdown|debt ceiling": 3,
    r"\bwar\b|invasion|missile|attack|ceasefire|opec|oil prices?": 2,
    r"treasury yields?|bond yields?|dollar (surges|slumps|falls|rises)": 2,
    r"futures (jump|rise|rally|fall|slide|drop|tumble|sink)|stocks? futures|pre-?market": 2,
    r"bank of england|\bboe\b|gilts?\b|sterling|the pound|ftse|chancellor|budget|reeves": 2,
    r"china|bank of japan|ecb": 1,
}
COMPANY = {  # single-stock movers
    r"earnings|quarterly results|revenue|profit (warning|jumps|falls)|guidance|outlook": 2,
    r"beats? (estimates|expectations)|miss(es|ed)? (estimates|expectations)": 3,
    r"upgrade[sd]?|downgrade[sd]?|price target": 2,
    r"acqui(re|res|sition)|merger|takeover|buyout|to buy .* for \$": 3,
    r"fda (approval|approves|rejects)|clinical trial|phase [123]": 3,
    r"bankrupt|chapter 11|delist|sec (probe|investigation|charges)|fraud|recall|lawsuit": 3,
    r"stock split|buyback|share repurchase|dividend (hike|cut)|layoffs?|ceo (resigns|steps down|out)": 2,
    r"surges?|soars?|plunges?|plummets?|skyrockets?|tanks?|jumps? \d+%|falls? \d+%": 2,
}
POSITIVE = r"beat|beats|raises|upgrade|approval|approves|surge|soar|jump|rally|record high|buyback|rate cut|ceasefire|deal"
NEGATIVE = r"miss|misses|cuts|downgrade|rejects|plunge|tumble|slump|fall|drop|probe|lawsuit|recall|bankrupt|warning|layoff|tariff|hike|war|sink"


@dataclass
class NewsItem:
    title: str
    link: str
    source: str
    published: str          # ISO, local time
    tickers: list[str] = field(default_factory=list)
    impact: int = 0         # 0-5
    direction: str = ""     # up / down / mixed / ""
    why: str = ""


def _ts(entry) -> dt.datetime:
    for k in ("published_parsed", "updated_parsed"):
        if entry.get(k):
            return dt.datetime.fromtimestamp(calendar.timegm(entry[k]), dt.timezone.utc).astimezone()
    return dt.datetime.now().astimezone()


def keyword_score(item: NewsItem, watch: set[str]) -> None:
    t = item.title.lower()
    score, hits = 0, []
    for table in (MACRO, COMPANY):
        for pat, w in table.items():
            if re.search(pat, t):
                score += w
                hits.append(re.search(pat, t).group(0))
    mentioned = [s for s in watch if len(s.split(".")[0]) > 1 and
                 re.search(rf"(?<![A-Za-z])\$?{re.escape(s.split('.')[0])}(?![A-Za-z])", item.title)]
    item.tickers = sorted(set(item.tickers) | set(mentioned))
    if item.tickers and set(item.tickers) & watch:
        score += 2
        hits.append("mentions " + ", ".join(item.tickers))
    pos, neg = len(re.findall(POSITIVE, t)), len(re.findall(NEGATIVE, t))
    item.direction = "up" if pos > neg else "down" if neg > pos else ("mixed" if pos else "")
    item.impact = min(5, (score + 1) // 2)
    item.why = "; ".join(dict.fromkeys(hits))[:160]


def claude_score(items: list[NewsItem], watch: set[str], model: str) -> bool:
    """Rate headlines with Claude. Returns False if unavailable so we fall back."""
    if not os.environ.get("ANTHROPIC_API_KEY") or not items:
        return False
    try:
        import anthropic
        lines = "\n".join(f"{i}. [{it.source}] {it.title}" for i, it in enumerate(items))
        prompt = (
            "You are screening overnight news for a day trader in US and London (LSE) stocks. For each headline, rate "
            "how likely it is to move US or UK stocks at the next open (impact 0-5, 5 = moves the whole market or a stock sharply), "
            "the likely direction (up/down/mixed), the tickers most affected (Yahoo format, London stocks end in .L, e.g. LLOY.L), and a reason of max 12 words. "
            f"The trader especially follows: {', '.join(sorted(watch)) or 'none'}.\n"
            "Reply ONLY with a JSON array of objects: "
            '{"i": index, "impact": n, "direction": "up|down|mixed", "tickers": ["XYZ"], "why": "..."}\n\n' + lines)
        msg = anthropic.Anthropic().messages.create(
            model=model, max_tokens=4000, messages=[{"role": "user", "content": prompt}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        data = json.loads(text[text.find("["): text.rfind("]") + 1])
        for d in data:
            it = items[int(d["i"])]
            it.impact = int(d.get("impact", 0))
            it.direction = d.get("direction", "")
            it.tickers = [t.upper() for t in d.get("tickers", [])][:5]
            it.why = d.get("why", "")
        return True
    except Exception as e:
        from daytrader import log
        log(f"Claude news scoring failed, using keywords: {e}")
        return False


# ---------------------------------------------------------------- fetching
def _load_seen() -> dict:
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def fetch_new(cfg: dict, watch: set[str]) -> list[NewsItem]:
    """Fetch all feeds, return only headlines not seen before, scored."""
    import feedparser
    from daytrader import log

    ncfg = cfg["news"]
    seen = _load_seen()
    cutoff = dt.datetime.now().astimezone() - dt.timedelta(hours=ncfg.get("max_age_hours", 18))
    feeds = dict(ncfg.get("feeds") or {})
    if watch and ncfg.get("per_stock_news", True):
        syms = ",".join(sorted(watch)[:40])
        feeds["Yahoo: your stocks"] = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={syms}&region=US&lang=en-US"

    new: list[NewsItem] = []
    for source, url in feeds.items():
        try:
            parsed = feedparser.parse(url, agent="Mozilla/5.0 (StockMonitor)")
            for e in parsed.entries[:60]:
                link = e.get("link") or e.get("id") or e.get("title", "")
                title = re.sub(r"\s+", " ", e.get("title", "")).strip()
                if not title or link in seen:
                    continue
                when = _ts(e)
                seen[link] = when.isoformat()
                if when < cutoff:
                    continue
                new.append(NewsItem(title, link, source, when.isoformat(timespec="minutes")))
        except Exception as ex:
            log(f"News feed '{source}' failed: {ex}")

    # forget links older than 3 days so the file stays small
    old = (dt.datetime.now().astimezone() - dt.timedelta(days=3)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= old}
    SEEN_FILE.write_text(json.dumps(seen), encoding="utf-8")

    # de-duplicate near-identical titles across sources
    uniq: dict[str, NewsItem] = {}
    for it in new:
        uniq.setdefault(re.sub(r"\W+", "", it.title.lower())[:80], it)
    new = list(uniq.values())

    used_ai = ncfg.get("use_claude") and claude_score(new, watch, ncfg.get("claude_model", "claude-haiku-5-5"))
    if not used_ai:
        for it in new:
            keyword_score(it, watch)
    new.sort(key=lambda x: (x.impact, x.published), reverse=True)
    return new


def briefing(items: list[NewsItem], cfg: dict, watch: set[str]) -> str:
    """Short pre-market briefing text from the night's important headlines."""
    important = [i for i in items if i.impact >= cfg["news"].get("min_impact", 3)]
    if not important:
        return "Quiet night: no high-impact headlines found."
    ncfg = cfg["news"]
    if ncfg.get("use_claude") and os.environ.get("ANTHROPIC_API_KEY"):
        try:
            import anthropic
            lines = "\n".join(f"- ({i.impact}/5, {i.direction}) {i.title} [{', '.join(i.tickers)}]" for i in important[:40])
            msg = anthropic.Anthropic().messages.create(
                model=ncfg.get("claude_model", "claude-haiku-5-5"), max_tokens=500,
                messages=[{"role": "user", "content":
                           "Write a pre-market briefing for a day trader in US and London stocks in under 120 words: overall mood, "
                           "the 3-5 stocks or themes to watch at the open and why. Plain text, no advice to buy/sell. "
                           f"They follow: {', '.join(sorted(watch))}.\n\nOvernight headlines:\n{lines}"}])
            return "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        except Exception:
            pass
    ups = sum(i.direction == "up" for i in important)
    downs = sum(i.direction == "down" for i in important)
    mood = "leaning positive" if ups > downs else "leaning negative" if downs > ups else "mixed"
    names: dict[str, int] = {}
    for i in important:
        for t in i.tickers:
            names[t] = names.get(t, 0) + 1
    top = ", ".join(t for t, _ in sorted(names.items(), key=lambda x: -x[1])[:6]) or "none in particular"
    heads = "\n".join(f"- {i.title}" for i in important[:5])
    return f"Overnight news is {mood} ({ups} up / {downs} down). Stocks in the news: {top}.\nTop headlines:\n{heads}"


def to_dict(items: list[NewsItem]) -> list[dict]:
    return [asdict(i) for i in items]
