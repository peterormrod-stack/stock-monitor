"""
Excel trade journal for the Day-Trading Monitor.

Keeps  Trades.xlsx  in this folder up to date with four sheets:
  * Open trades   - what you hold now: buy price, live price, % change, profit/loss, advice
  * Closed trades - every trade you've sold: buy/sell price, % gain, profit/loss, time held
  * Alerts        - every buy idea and sell alert the monitor raised
  * Summary       - number of trades, win rate, total and average profit/loss

The data itself lives in closed_trades.json / alerts.json / positions.json; the
workbook is rebuilt from them, so it's safe to delete it and it'll come back.
Excel locks a file while it's open, so if you have it open the update waits
until you close it (the window's status bar tells you).
"""
from __future__ import annotations

import datetime as dt
import json
import threading
from pathlib import Path

from paths import DATA as HERE
XLSX = HERE / "Trades.xlsx"
CLOSED_FILE = HERE / "closed_trades.json"
ALERTS_FILE = HERE / "alerts.json"
MAX_ALERTS = 2000
_lock = threading.Lock()
GBPUSD = 1.27     # kept up to date by the monitor (Yahoo GBPUSD=X)
CFG: dict = {}    # the monitor's settings (for dealing fees)


def _read(path: Path) -> list:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
    return []


def _write(path: Path, data: list) -> None:
    path.write_text(json.dumps(data, indent=1), encoding="utf-8")


def market_of(ticker: str) -> tuple[str, str]:
    """(market name, currency label)."""
    return ("London", "GBp") if ticker.upper().endswith(".L") else ("US", "USD")


def money(ticker: str, amount_in_quote_units: float) -> float:
    """Profit/loss in pounds or dollars (London prices are quoted in pence)."""
    return amount_in_quote_units / 100 if ticker.upper().endswith(".L") else amount_in_quote_units


def _parse(ts: str):
    try:
        d = dt.datetime.fromisoformat(ts)
        return d.astimezone().replace(tzinfo=None) if d.tzinfo else d
    except Exception:
        return None


# ---------------------------------------------------------------- recording
def record_alert(kind: str, ticker: str, price: float | None, details: str) -> None:
    with _lock:
        a = _read(ALERTS_FILE)
        a.append({"time": dt.datetime.now().isoformat(timespec="seconds"), "type": kind,
                  "ticker": ticker, "price": price, "details": details})
        _write(ALERTS_FILE, a[-MAX_ALERTS:])


def record_close(p, sell_price: float) -> None:
    with _lock:
        c = _read(CLOSED_FILE)
        c.append({"ticker": p.ticker, "shares": p.shares, "buy_price": p.buy_price, "bought_at": p.bought_at,
                  "sell_price": sell_price, "sold_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                  "peak": p.peak, "gbpusd": GBPUSD})
        _write(CLOSED_FILE, c)


def _gbp_pl(ticker, buy, sell_or_now, shares, rate, sold: bool) -> float:
    import extras
    gross = extras.to_gbp(ticker, (sell_or_now - buy) * shares, rate)
    fees = extras.fees_gbp(CFG, ticker, buy * shares, sell_or_now * shares if sold else None, rate)
    return gross - fees


def today_pl_gbp(positions) -> float:
    """Today's profit/loss in pounds: trades closed today plus open trades now (after fees)."""
    today = dt.date.today()
    total = 0.0
    for c in _read(CLOSED_FILE):
        d = _parse(c.get("sold_at", ""))
        if d and d.date() == today and c.get("shares"):
            total += _gbp_pl(c["ticker"], c["buy_price"], c["sell_price"], c["shares"], c.get("gbpusd") or GBPUSD, True)
    for p in positions:
        if p.shares and p.last_price:
            total += _gbp_pl(p.ticker, p.buy_price, p.last_price, p.shares, GBPUSD, False)
    return total


# ---------------------------------------------------------------- workbook
def build(positions) -> str:
    """Rebuild Trades.xlsx. Returns '' on success or a short problem description."""
    from openpyxl import Workbook
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    green, red = PatternFill("solid", fgColor="E3F7E3"), PatternFill("solid", fgColor="FFD6D6")
    head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    now = dt.datetime.now().replace(microsecond=0)

    def sheet(ws, headers, rows, widths, fmts, pct_cols=(), pl_cols=()):
        ws.append(headers)
        for c in ws[1]:
            c.fill, c.font = head_fill, head_font
            c.alignment = Alignment(vertical="center", wrap_text=True)
        for r in rows:
            ws.append(r)
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        for col, f in fmts.items():
            for cell in ws[col][1:]:
                cell.number_format = f
        last = max(ws.max_row, 2)
        for col in (*pct_cols, *pl_cols):
            rng = f"{col}2:{col}{last}"
            ws.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], fill=green))
            ws.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], fill=red))
        ws.freeze_panes = "A2"
        if ws.max_row > 1:
            ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{ws.max_row}"

    wb = Workbook()

    # Open trades ------------------------------------------------------
    ws = wb.active
    ws.title = "Open trades"
    rows = []
    for p in positions:
        mkt, cur = market_of(p.ticker)
        price = p.last_price or None
        chg = (price - p.buy_price) if price else None
        pct = (price / p.buy_price - 1) if price else None
        plv = money(p.ticker, chg * p.shares) if (chg is not None and p.shares) else None
        rows.append([p.ticker, mkt, cur, p.shares or None, p.buy_price, _parse(p.bought_at), price, chg, pct,
                     plv, p.peak or None, (p.peak / p.buy_price - 1) if p.peak else None, p.advice, now])
    sheet(ws, ["Ticker", "Market", "Currency", "Shares", "Purchase price", "Bought at", "Market price",
               "Change", "% change", "Profit / loss ($ or £)", "Highest since buy", "% at highest", "Advice", "Last updated"],
          rows, [10, 9, 9, 9, 13, 17, 13, 10, 10, 13, 15, 12, 55, 17],
          {"E": "#,##0.00", "F": "dd/mm/yyyy hh:mm", "G": "#,##0.00", "H": "+#,##0.00;-#,##0.00", "I": "+0.00%;-0.00%",
           "J": "+#,##0.00;-#,##0.00", "K": "#,##0.00", "L": "+0.00%;-0.00%", "N": "dd/mm/yyyy hh:mm"},
          pct_cols=("I",), pl_cols=("J",))

    # Closed trades ----------------------------------------------------
    ws = wb.create_sheet("Closed trades")
    closed = _read(CLOSED_FILE)
    rows = []
    for c in closed:
        mkt, cur = market_of(c["ticker"])
        b, s, sh = c["buy_price"], c["sell_price"], c.get("shares") or 0
        bt, st = _parse(c.get("bought_at", "")), _parse(c.get("sold_at", ""))
        held = round((st - bt).total_seconds() / 60) if (bt and st) else None
        rows.append([c["ticker"], mkt, cur, sh or None, b, bt, s, st, s - b, s / b - 1,
                     money(c["ticker"], (s - b) * sh) if sh else None, held, c.get("peak")])
    sheet(ws, ["Ticker", "Market", "Currency", "Shares", "Purchase price", "Bought at", "Sell price", "Sold at",
               "Change", "% gain", "Profit / loss ($ or £)", "Minutes held", "Highest while held"],
          rows, [10, 9, 9, 9, 13, 17, 12, 17, 10, 10, 13, 12, 15],
          {"E": "#,##0.00", "F": "dd/mm/yyyy hh:mm", "G": "#,##0.00", "H": "dd/mm/yyyy hh:mm",
           "I": "+#,##0.00;-#,##0.00", "J": "+0.00%;-0.00%", "K": "+#,##0.00;-#,##0.00", "M": "#,##0.00"},
          pct_cols=("J",), pl_cols=("K",))

    # Alerts -----------------------------------------------------------
    ws = wb.create_sheet("Alerts")
    alerts = list(reversed(_read(ALERTS_FILE)))
    sheet(ws, ["Time", "Type", "Ticker", "Market", "Price", "Details"],
          [[_parse(a["time"]), a["type"], a["ticker"], market_of(a["ticker"])[0], a.get("price"), a["details"]]
           for a in alerts],
          [17, 12, 10, 9, 11, 110], {"A": "dd/mm/yyyy hh:mm", "E": "#,##0.00"})

    # Claude's suggestions ---------------------------------------------
    ws = wb.create_sheet("Claude")
    try:
        import ai
        recs = list(reversed(ai.load_recs()))
    except Exception:
        recs = []
    sheet(ws, ["Time", "Ticker", "Verdict", "Confidence (1-5)", "Horizon", "Price then", "Entry", "Target", "Stop",
               "Summary", "Reasons", "Risks"],
          [[_parse(r.get("time", "")), r.get("ticker"), r.get("verdict"), r.get("confidence"), r.get("horizon"),
            r.get("price"), r.get("entry_price"), r.get("target_price"), r.get("stop_price"), r.get("summary"),
            " | ".join(r.get("reasons") or []), " | ".join(r.get("risks") or [])] for r in recs],
          [17, 10, 12, 10, 14, 11, 10, 10, 10, 70, 70, 60],
          {"A": "dd/mm/yyyy hh:mm", "F": "#,##0.00", "G": "#,##0.00", "H": "#,##0.00", "I": "#,##0.00"})
    ws.cell(ws.max_row + 2, 1, "AI-generated opinions for information only, not financial advice.").font = Font(italic=True, color="B00020")

    # Summary ----------------------------------------------------------
    ws = wb.create_sheet("Summary", 0)
    ws["A1"], ws["A1"].font = "Trading summary", Font(bold=True, size=14)
    ws["A2"] = f"Updated {now:%d/%m/%Y %H:%M}"
    r = 4
    for mkt, cur in (("US", "$"), ("London", "£")):
        cs = [c for c in closed if market_of(c["ticker"])[0] == mkt]
        gains = [c["sell_price"] / c["buy_price"] - 1 for c in cs]
        pl = sum(money(c["ticker"], (c["sell_price"] - c["buy_price"]) * (c.get("shares") or 0)) for c in cs)
        open_pl = sum(money(p.ticker, ((p.last_price or p.buy_price) - p.buy_price) * (p.shares or 0))
                      for p in positions if market_of(p.ticker)[0] == mkt)
        lines = [
            (f"{mkt} ({cur})", None, None),
            ("Closed trades", len(cs), "0"),
            ("Winners", sum(g > 0 for g in gains), "0"),
            ("Win rate", (sum(g > 0 for g in gains) / len(gains)) if gains else None, "0%"),
            ("Average % per trade", (sum(gains) / len(gains)) if gains else None, "+0.00%;-0.00%"),
            ("Best trade", max(gains) if gains else None, "+0.00%;-0.00%"),
            ("Worst trade", min(gains) if gains else None, "+0.00%;-0.00%"),
            ("Realised profit / loss", pl, "+#,##0.00;-#,##0.00"),
            ("Open trades", sum(market_of(p.ticker)[0] == mkt for p in positions), "0"),
            ("Unrealised profit / loss", open_pl, "+#,##0.00;-#,##0.00"),
        ]
        for label, val, fmt in lines:
            ws.cell(r, 1, label)
            if val is None and fmt is None:
                ws.cell(r, 1).font = Font(bold=True, size=12)
            else:
                c = ws.cell(r, 2, val)
                c.number_format = fmt
                if isinstance(val, float) and "+" in fmt:
                    c.fill = green if val > 0 else red if val < 0 else PatternFill()
            r += 1
        r += 1
    # everything together, in pounds, after dealing fees
    closed_sh = [c for c in closed if c.get("shares")]
    real = sum(_gbp_pl(c["ticker"], c["buy_price"], c["sell_price"], c["shares"], c.get("gbpusd") or GBPUSD, True)
               for c in closed_sh)
    unreal = sum(_gbp_pl(p.ticker, p.buy_price, p.last_price or p.buy_price, p.shares, GBPUSD, False)
                 for p in positions if p.shares)
    fees_paid = sum(__import__("extras").fees_gbp(CFG, c["ticker"], c["buy_price"] * c["shares"],
                                                  c["sell_price"] * c["shares"], c.get("gbpusd") or GBPUSD)
                    for c in closed_sh)
    for label, val, fmt in [("All trades in £ (after fees)", None, None),
                            ("Realised profit / loss £", real, "+#,##0.00;-#,##0.00"),
                            ("Unrealised profit / loss £", unreal, "+#,##0.00;-#,##0.00"),
                            ("Total £", real + unreal, "+#,##0.00;-#,##0.00"),
                            ("Fees on closed trades £", fees_paid, "#,##0.00"),
                            ("Today £ (closed + open)", today_pl_gbp(positions), "+#,##0.00;-#,##0.00"),
                            ("Pound/dollar rate used now", GBPUSD, "0.0000")]:
        ws.cell(r, 1, label)
        if val is None:
            ws.cell(r, 1).font = Font(bold=True, size=12)
        else:
            c = ws.cell(r, 2, val)
            c.number_format = fmt
            if "+" in fmt:
                c.fill = green if val > 0 else red if val < 0 else PatternFill()
        r += 1
    r += 1
    ws.cell(r, 1, "Profit/loss needs the number of shares. London share prices are in pence, profit/loss in pounds. "
                  "US trades are converted at the rate on the day you sold (open trades: today's rate). "
                  "Fees come from 'Risk and costs' in Settings.xlsx.").font = Font(italic=True, color="777777")
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 28, 14

    tmp = XLSX.with_name("~Trades.saving.xlsx")
    with _lock:
        wb.save(tmp)
        try:
            tmp.replace(XLSX)
        except PermissionError:
            tmp.unlink(missing_ok=True)
            return "Trades.xlsx is open in Excel, close it to let it update"
    return ""
