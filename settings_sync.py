"""
Settings.xlsx  <->  daytrader.yaml

Edit your settings in Settings.xlsx and press Save: within a few seconds the
monitor writes the changes into daytrader.yaml and starts using them, with no
restart needed.

Sheets:
  * Settings        - every rule and limit, one per row, with an explanation
  * Favourite stocks - stocks always scanned and followed in the news (US and London), with your
                       purchase price, live price, % change and next earnings date
  * News sources    - the news feeds to read, each can be switched on/off

If someone edits daytrader.yaml by hand instead, the spreadsheet is rebuilt
from it the next time the monitor starts, so nothing is lost either way.
"""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path

import yaml

from paths import DATA as HERE
XLSX = HERE / "Settings.xlsx"
YAML = HERE / "daytrader.yaml"

# (yaml path, type, what it does). Types: int, float, bool, time, text, list
SCHEMA = [
    ("Selling", [
        ("selling.take_profit_pct", "float", "Sell when you're up this many %"),
        ("selling.stop_loss_pct", "float", "Sell when you're down this many %"),
        ("selling.trailing_stop_pct", "float", "Once in profit, sell if it drops this % from its high"),
        ("selling.trail_activates_pct", "float", "Trailing stop only starts once you're up this %"),
        ("selling.exit_below_vwap", "bool", "Warn when the price falls below its volume-weighted average (momentum fading)"),
        ("selling.exit_on_ema_cross_down", "bool", "Warn when the short-term trend turns down"),
        ("selling.close_before_end_minutes", "int", "Remind you to close day trades this many minutes before the market shuts"),
        ("selling.check_every_seconds", "int", "How often your open trades are checked"),
        ("selling.alert_on_heavy_selling", "bool", "Warn when your stock drops on unusually big volume (people offloading)"),
        ("selling.heavy_sell_volume_x", "float", "Big selling = a falling 5-minute bar with this many times normal volume"),
    ]),
    ("Finding stocks moving up", [
        ("momentum.min_score", "int", "How many of the 7 momentum signs must be true to alert you"),
        ("momentum.min_day_gain_pct", "float", "Stock must be up at least this % today"),
        ("momentum.rsi_min", "float", "RSI lower limit (strength)"),
        ("momentum.rsi_max", "float", "RSI upper limit (not overheated)"),
        ("momentum.relative_volume", "float", "Recent volume must be this many times today's average pace"),
        ("momentum.opening_range_minutes", "int", "Breakout above the high of the first N minutes"),
        ("momentum.ema_fast", "int", "Fast trend line (bars)"),
        ("momentum.ema_slow", "int", "Slow trend line (bars)"),
        ("momentum.volume_window_minutes", "int", "Buy vs sell volume estimate covers the last N minutes"),
        ("momentum.heavy_sell_volume_x", "float", "Flag BIG SELLING in the lists at this many times normal volume"),
        ("scanner.every_minutes", "int", "How often each open market is scanned"),
        ("scanner.stocks_per_list", "int", "How many stocks to take from each Yahoo movers list"),
        ("scanner.realert_after_minutes", "int", "Don't alert the same stock again within this many minutes"),
    ]),
    ("US market", [
        ("markets.US.enabled", "bool", "Watch the US market"),
        ("markets.US.open", "time", "Opening time, New York time"),
        ("markets.US.close", "time", "Closing time, New York time"),
        ("markets.US.min_price", "float", "Ignore stocks cheaper than this ($)"),
        ("markets.US.min_day_volume", "int", "Ignore stocks trading fewer shares than this today"),
        ("markets.US.min_market_cap_millions", "float", "Ignore companies smaller than this ($ millions); 0 = no limit"),
        ("markets.US.max_day_gain_pct", "float", "Ignore stocks already up more than this % today (too jumpy); 0 = no limit"),
        ("markets.US.yahoo_lists", "list", "Yahoo live lists to scan: day_gainers, most_actives, small_cap_gainers, aggressive_small_caps"),
    ]),
    ("London market", [
        ("markets.London.enabled", "bool", "Watch the London Stock Exchange"),
        ("markets.London.open", "time", "Opening time, UK time"),
        ("markets.London.close", "time", "Closing time, UK time"),
        ("markets.London.min_price", "float", "Ignore stocks cheaper than this (PENCE)"),
        ("markets.London.min_day_volume", "int", "Ignore stocks trading fewer shares than this today"),
        ("markets.London.min_market_cap_millions", "float", "Ignore companies smaller than this (£ millions); 0 = no limit"),
        ("markets.London.max_day_gain_pct", "float", "Ignore stocks already up more than this % today (too jumpy); 0 = no limit"),
    ]),
    ("News", [
        ("news.enabled", "bool", "Watch the news"),
        ("news.only_when_market_closed", "bool", "Only while both markets are shut (FALSE = all the time)"),
        ("news.every_minutes", "int", "How often to check the news"),
        ("news.min_impact", "int", "Show headlines rated at least this (0-5)"),
        ("news.alert_impact", "int", "Pop-up for headlines rated at least this (0-5)"),
        ("news.briefing_minutes_before_open", "int", "Briefing this many minutes before each market opens"),
        ("news.max_age_hours", "int", "Ignore articles older than this"),
        ("news.per_stock_news", "bool", "Also fetch news for your trades and favourite stocks"),
        ("news.use_claude", "bool", "Let Claude rate headlines (needs ANTHROPIC_API_KEY)"),
        ("news.claude_model", "text", "Claude model to use"),
    ]),
    ("Claude AI suggestions (information only, not financial advice)", [
        ("ai.enabled", "bool", "Allow Claude analyses (needs an API key: 'Claude settings' button in the app)"),
        ("ai.model", "text", "Claude model (claude-opus-5-5 is the most capable for this; claude-sonnet-5-5 is cheaper)"),
        ("ai.effort", "text", "How hard Claude thinks: low, medium or high"),
        ("ai.use_web_search", "bool", "Let Claude search the web for the latest news"),
        ("ai.max_calls_per_day", "int", "Maximum Claude analyses per day (cost guard)"),
        ("ai.auto_review_momentum", "bool", "Automatically ask Claude about each new 'moving up' alert"),
        ("ai.auto_review_sell_alerts", "bool", "Automatically ask Claude when a sell alert fires on your trades"),
    ]),
    ("Hedge funds", [
        ("funds.enabled", "bool", "Track big funds' holdings (SEC 13F filings, quarterly)"),
        ("funds.ark_daily", "bool", "Track ARK Invest's daily buys and sells"),
        ("funds.sec_contact_email", "text", "The SEC asks automated users for a contact email; add yours if fund downloads fail"),
    ]),
    ("Alerts", [
        ("alerts.windows_notification", "bool", "Windows pop-up notifications"),
        ("alerts.sound", "bool", "Beep with each alert"),
        ("alerts.phone", "text", "Phone notifications: off, ntfy or telegram"),
        ("alerts.phone_what", "text", "Which alerts go to the phone: sell (sell alerts and warnings only) or all"),
        ("alerts.ntfy_topic", "text", "ntfy: your private topic name (install the free ntfy app and subscribe to it)"),
        ("alerts.telegram_token", "text", "Telegram: your bot's token (from @BotFather)"),
        ("alerts.telegram_chat_id", "text", "Telegram: your chat id"),
        ("data.stale_minutes", "int", "Warn if a market's prices are older than this many minutes while it's open"),
    ]),
    ("Risk and costs", [
        ("risk.daily_loss_limit_gbp", "float", "Warn when today's loss (closed + open trades) reaches this many £; 0 = off"),
        ("fees.per_deal_gbp", "float", "Your broker's fee per buy or sell (£), used in the £ totals"),
        ("fees.fx_fee_pct", "float", "Your broker's currency conversion fee on US trades (%), used in the £ totals"),
    ]),
]


def _get(cfg: dict, path: str):
    cur = cfg
    for k in path.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def _set(cfg: dict, path: str, value) -> None:
    keys = path.split(".")
    cur = cfg
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    cur[keys[-1]] = value


def _to_cell(value, typ):
    if typ == "list":
        return ", ".join(value or [])
    return value


def _from_cell(raw, typ):
    """Convert what Excel gives us back to the right type. Raises ValueError if it can't."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if typ == "text":
            return ""
        raise ValueError("is empty")
    if typ == "bool":
        if isinstance(raw, bool):
            return raw
        t = str(raw).strip().lower()
        if t in ("true", "yes", "y", "1", "on"):
            return True
        if t in ("false", "no", "n", "0", "off"):
            return False
        raise ValueError("should be TRUE or FALSE")
    if typ == "int":
        return int(round(float(raw)))
    if typ == "float":
        return float(raw)
    if typ == "time":
        if isinstance(raw, (dt.time, dt.datetime)):
            return f"{raw.hour:02d}:{raw.minute:02d}"
        if isinstance(raw, float):  # Excel fraction of a day
            mins = round(raw * 24 * 60)
            return f"{mins // 60:02d}:{mins % 60:02d}"
        t = dt.time.fromisoformat(str(raw).strip().zfill(5))
        return f"{t.hour:02d}:{t.minute:02d}"
    if typ == "list":
        return [x.strip() for x in str(raw).split(",") if x.strip()]
    return str(raw).strip()


# ---------------------------------------------------------------- yaml -> xlsx
def build_workbook(cfg: dict) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    sec_fill = PatternFill("solid", fgColor="D9E1F2")
    edit_fill = PatternFill("solid", fgColor="FFF2CC")

    def header(ws, cols, widths):
        ws.append(cols)
        for c in ws[1]:
            c.fill, c.font = head_fill, head_font
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w
        ws.freeze_panes = "A2"

    wb = Workbook()
    ws = wb.active
    ws.title = "Settings"
    header(ws, ["Setting", "Value", "What it does", "(internal name, don't change)"], [34, 18, 90, 34])
    bools = DataValidation(type="list", formula1='"TRUE,FALSE"', allow_blank=False)
    ws.add_data_validation(bools)
    for section, rows in SCHEMA:
        ws.append([section])
        r = ws.max_row
        for col in range(1, 5):
            ws.cell(r, col).fill = sec_fill
        ws.cell(r, 1).font = Font(bold=True)
        for path, typ, desc in rows:
            label = path.split(".")[-1].replace("_", " ").replace("pct", "%").capitalize()
            ws.append([label, _to_cell(_get(cfg, path), typ), desc, path])
            c = ws.cell(ws.max_row, 2)
            c.fill = edit_fill
            c.alignment = Alignment(horizontal="left")
            if typ in ("time", "text", "list"):
                c.number_format = "@"
            if typ == "bool":
                bools.add(c)
            ws.cell(ws.max_row, 4).font = Font(color="999999")
    ws.append([])
    ws.append(["Edit the yellow cells, then Save. The monitor picks up changes within a few seconds."])
    ws.cell(ws.max_row, 1).font = Font(italic=True, color="777777")

    ws = wb.create_sheet("Favourite stocks")
    _write_fav_sheet(ws, fav_rows_from_cfg(cfg))

    ws = wb.create_sheet("News sources")
    header(ws, ["Name", "Feed address (RSS)", "Use it?"], [26, 100, 10])
    yn = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
    ws.add_data_validation(yn)
    for name, url in (_get(cfg, "news.feeds") or {}).items():
        ws.append([name, url, "Yes"])
    for name, url in (_get(cfg, "news.feeds_off") or {}).items():
        ws.append([name, url, "No"])
    yn.add("C2:C200")

    ws = wb.create_sheet("Hedge funds")
    header(ws, ["Fund", "SEC CIK number", "Track it?"], [42, 18, 10])
    yn2 = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
    ws.add_data_validation(yn2)
    for name, cik in (_get(cfg, "funds.list") or {}).items():
        ws.append([name, str(cik), "Yes"])
    for name, cik in (_get(cfg, "funds.list_off") or {}).items():
        ws.append([name, str(cik), "No"])
    for row in ws.iter_rows(min_row=2, min_col=2, max_col=2):
        row[0].number_format = "@"
    yn2.add("C2:C200")
    ws["E1"] = "Funds whose quarterly SEC 13F filings are tracked. Add any fund: find its CIK number on sec.gov (EDGAR)."
    ws["E1"].font = Font(italic=True, color="777777")

    wb.save(XLSX)


FAV_COLS = ["Ticker", "Market", "Purchase price", "Shares", "Current price", "% change", "Next earnings",
            "Price updated", "Notes", "Stop", "Target"]
FAV_WIDTHS = [12, 12, 15, 10, 14, 11, 26, 17, 50, 11, 11]


def fav_rows_from_cfg(cfg: dict) -> list[dict]:
    """The favourites list (one shared list for Excel and the window) from the settings."""
    info = cfg.get("favourites_info") or {}
    rows = []
    for mname in ("US", "London"):
        for t in _get(cfg, f"markets.{mname}.always_scan") or []:
            rows.append({"ticker": t, "market": mname, **info.get(t, {})})
    for t in _get(cfg, "news.extra_tickers") or []:
        rows.append({"ticker": t, "market": "News only", **info.get(t, {})})
    return rows


def set_favourite(cfg: dict, ticker: str, purchase: float | None, shares: float | None = None,
                  stop: float | None = None, target: float | None = None) -> None:
    """Add/update a favourite and its purchase price (None = clear it, i.e. not holding it)."""
    t = ticker.upper()
    mk = "London" if t.endswith(".L") else "US"
    lists = [_get(cfg, "markets.US.always_scan") or [], _get(cfg, "markets.London.always_scan") or [],
             _get(cfg, "news.extra_tickers") or []]
    if not any(t in l for l in lists):
        _set(cfg, f"markets.{mk}.always_scan", list(_get(cfg, f"markets.{mk}.always_scan") or []) + [t])
    info = cfg.setdefault("favourites_info", {})
    entry = dict(info.get(t, {}))
    if purchase is None:
        for k in ("purchase", "shares", "stop", "target"):
            entry.pop(k, None)
    else:
        entry["purchase"] = float(purchase)
        if shares:
            entry["shares"] = float(shares)
        for k, v in (("stop", stop), ("target", target)):
            if v:
                entry[k] = float(v)
            else:
                entry.pop(k, None)
    if entry:
        info[t] = entry
    else:
        info.pop(t, None)


def remove_favourite(cfg: dict, ticker: str) -> None:
    """Take a stock off the shared list completely (no sale is recorded)."""
    t = ticker.upper()
    for path in ("markets.US.always_scan", "markets.London.always_scan", "news.extra_tickers"):
        lst = list(_get(cfg, path) or [])
        if t in lst:
            _set(cfg, path, [x for x in lst if x != t])
    (cfg.get("favourites_info") or {}).pop(t, None)


def edit_favourite(cfg: dict, old: str, new: str, market: str, purchase: float | None,
                   shares: float | None, notes: str, stop: float | None = None, target: float | None = None) -> None:
    """Change a favourite: ticker, market (US / London / News only), purchase price, shares, notes."""
    old, new = old.upper(), new.strip().upper()
    path = {"US": "markets.US.always_scan", "London": "markets.London.always_scan"}.get(market, "news.extra_tickers")
    lst = list(_get(cfg, path) or [])
    spot = lst.index(old) if old in lst else len(lst)   # keep its place in the list
    remove_favourite(cfg, old)
    if new != old:
        remove_favourite(cfg, new)
    lst = list(_get(cfg, path) or [])
    lst.insert(min(spot, len(lst)), new)
    _set(cfg, path, lst)
    entry = {}
    if purchase:
        entry["purchase"] = float(purchase)
        if shares:
            entry["shares"] = float(shares)
        if stop:
            entry["stop"] = float(stop)
        if target:
            entry["target"] = float(target)
    if notes and notes.strip():
        entry["notes"] = notes.strip()
    if entry:
        cfg.setdefault("favourites_info", {})[new] = entry


def _write_fav_sheet(ws, rows: list[dict]) -> None:
    """(Re)write the Favourite stocks sheet. rows: ticker, market, purchase, price, earnings, updated, notes."""
    from openpyxl.formatting.rule import CellIsRule
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    ws.delete_rows(1, ws.max_row + 1)
    ws.data_validations.dataValidation = []
    ws.conditional_formatting = type(ws.conditional_formatting)()
    ws.append(FAV_COLS)
    for c in ws[1]:
        c.fill, c.font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    for i, w in enumerate(FAV_WIDTHS):
        ws.column_dimensions[chr(65 + i)].width = w
    edit = PatternFill("solid", fgColor="FFF2CC")
    for r in rows:
        ws.append([r.get("ticker"), r.get("market"), r.get("purchase"), r.get("shares"), r.get("price"), None,
                   r.get("earnings") or ("TBC" if r.get("price") is not None else None), r.get("updated"),
                   r.get("notes"), r.get("stop"), r.get("target")])
        n = ws.max_row
        ws.cell(n, 6).value = f'=IF(AND(ISNUMBER(C{n}),ISNUMBER(E{n}),C{n}<>0),E{n}/C{n}-1,"")'
    last = max(ws.max_row, 2) + 200     # room to add rows; formula is filled in for new rows on next refresh
    for n in range(2, ws.max_row + 1):
        for col in (1, 2, 3, 4, 9, 10, 11):
            ws.cell(n, col).fill = edit
        ws.cell(n, 10).number_format = ws.cell(n, 11).number_format = "#,##0.00"
        ws.cell(n, 3).number_format = "#,##0.00"
        ws.cell(n, 4).number_format = "#,##0"
        ws.cell(n, 5).number_format = "#,##0.00"
        ws.cell(n, 6).number_format = "+0.00%;-0.00%"
        ws.cell(n, 8).number_format = "dd/mm/yyyy hh:mm"
    green, red = PatternFill("solid", fgColor="E3F7E3"), PatternFill("solid", fgColor="FFD6D6")
    ws.conditional_formatting.add(f"F2:F{last}", CellIsRule(operator="greaterThan", formula=["0"], fill=green))
    ws.conditional_formatting.add(f"F2:F{last}", CellIsRule(operator="lessThan", formula=["0"], fill=red))
    mv = DataValidation(type="list", formula1='"US,London,News only"', allow_blank=True)
    ws.add_data_validation(mv)
    mv.add(f"B2:B{last}")
    ws.freeze_panes = "A2"
    ws["M1"] = "Yellow columns are yours: Ticker, Market (US / London / News only), Purchase price, Shares, Notes, Stop, Target."
    ws["M2"] = "A Purchase price means you hold it: it appears under 'My open trades' in the window and gets sell alerts."
    ws["M3"] = "Clear the Purchase price (or click 'I sold it' in the window) when you've sold it."
    ws["M4"] = "Current price, % change, Next earnings are filled in by the monitor (London prices in pence)."
    ws["M5"] = "Stop / Target: your own sell-below and sell-above prices for that trade (same units as the price)."
    for c in ("M1", "M2", "M3", "M4", "M5"):
        ws[c].font = Font(italic=True, color="777777")


def _read_fav_rows(ws) -> list[dict]:
    """Read Favourite stocks by column name, so older layouts still work."""
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    head = [str(h or "").strip().lower() for h in rows[0]]

    def col(*names):
        for nm in names:
            if nm in head:
                return head.index(nm)
        return None

    ci = {k: col(*v) for k, v in {
        "ticker": ("ticker",), "market": ("market",), "purchase": ("purchase price", "bought at", "buy price"),
        "shares": ("shares",),
        "price": ("current price",), "earnings": ("next earnings",), "updated": ("price updated",),
        "notes": ("notes",), "stop": ("stop", "stop loss"), "target": ("target",)}.items()}
    out = []
    for r in rows[1:]:
        get = lambda k: r[ci[k]] if ci[k] is not None and ci[k] < len(r) else None
        t = str(get("ticker") or "").strip().upper()
        if not t:
            continue
        m = str(get("market") or "").strip().lower()
        m = "News only" if m.startswith("news") else "London" if (m == "london" or (not m and t.endswith(".L"))) else "US"
        if m == "London" and not t.endswith(".L"):
            t += ".L"
        def num(v):
            try:
                return float(v) if v not in (None, "") else None
            except (TypeError, ValueError):
                return None
        out.append({"ticker": t, "market": m, "purchase": num(get("purchase")), "shares": num(get("shares")),
                    "price": get("price"),
                    "earnings": get("earnings"), "updated": get("updated"), "notes": get("notes"),
                    "stop": num(get("stop")), "target": num(get("target"))})
    return out


def refresh_favourites(cfg: dict, quotes: dict | None = None) -> str:
    """Write current prices / earnings dates into Settings.xlsx.
    quotes: {ticker: {"price": float|None, "earnings": str}}. Returns '' or a problem."""
    from openpyxl import load_workbook
    if not XLSX.exists():
        return ""
    try:
        with open(XLSX, "r+b"):
            pass                      # fails if Excel has the file open
    except PermissionError:
        return "Settings.xlsx is open in Excel; prices will be filled in once you close it"
    wb = load_workbook(XLSX)
    if "Favourite stocks" not in wb.sheetnames:
        return ""
    ws = wb["Favourite stocks"]
    old = {r["ticker"]: r for r in _read_fav_rows(ws)}
    rows = fav_rows_from_cfg(cfg)
    quotes = quotes or {}
    now = dt.datetime.now().replace(microsecond=0)
    for r in rows:
        for k in ("price", "earnings", "updated"):
            r.setdefault(k, (old.get(r["ticker"]) or {}).get(k))
        q = quotes.get(r["ticker"])
        if q:
            if q.get("price") is not None:
                r["price"], r["updated"] = q["price"], now
            r["earnings"] = q.get("earnings") or "TBC"
    _write_fav_sheet(ws, rows)
    tmp = XLSX.with_name("~Settings.saving.xlsx")
    wb.save(tmp)
    try:
        tmp.replace(XLSX)
    except PermissionError:
        tmp.unlink(missing_ok=True)
        return "Settings.xlsx is open in Excel; prices will be filled in once you close it"
    return ""


def favourite_tickers(cfg: dict) -> list[str]:
    t = list(_get(cfg, "markets.US.always_scan") or []) + list(_get(cfg, "markets.London.always_scan") or [])
    return t + list(_get(cfg, "news.extra_tickers") or [])


# ---------------------------------------------------------------- xlsx -> yaml
def read_workbook(cfg: dict) -> tuple[dict, list[str]]:
    """Return (updated config, list of problems). Bad cells keep their old value."""
    import copy
    from openpyxl import load_workbook

    new = copy.deepcopy(cfg)
    problems: list[str] = []
    wb = load_workbook(XLSX, data_only=True, read_only=True)
    types = {p: t for _, rows in SCHEMA for p, t, _ in rows}

    if "Settings" in wb.sheetnames:
        for row in wb["Settings"].iter_rows(min_row=2, values_only=True):
            row = list(row) + [None] * 4
            label, raw, path = row[0], row[1], row[3]
            if not path or path not in types:
                continue
            try:
                _set(new, path, _from_cell(raw, types[path]))
            except (ValueError, TypeError) as e:
                problems.append(f"'{label}' {e if str(e).startswith(('is', 'should')) else 'is not valid'}, kept the old value")

    if "Favourite stocks" in wb.sheetnames:
        fav = {"US": [], "London": [], "News only": []}
        info = {}
        for r in _read_fav_rows(wb["Favourite stocks"]):
            if r["ticker"] not in fav[r["market"]]:
                fav[r["market"]].append(r["ticker"])
            extra = {k: r[k] for k in ("purchase", "shares", "notes", "stop", "target") if r[k] not in (None, "")}
            if extra:
                info[r["ticker"]] = extra
        _set(new, "markets.US.always_scan", fav["US"])
        _set(new, "markets.London.always_scan", fav["London"])
        _set(new, "news.extra_tickers", fav["News only"])
        new["favourites_info"] = info

    if "News sources" in wb.sheetnames:
        on, off = {}, {}
        for row in wb["News sources"].iter_rows(min_row=2, max_col=3, values_only=True):
            name, url, use = (str(x or "").strip() for x in row)
            if not url.startswith("http"):
                if name or url:
                    problems.append(f"News source '{name or url}' needs an address starting with http")
                continue
            (off if use.lower() in ("no", "n", "false") else on)[name or url] = url
        _set(new, "news.feeds", on)
        _set(new, "news.feeds_off", off)

    if "Hedge funds" in wb.sheetnames:
        on, off = {}, {}
        for row in wb["Hedge funds"].iter_rows(min_row=2, max_col=3, values_only=True):
            name, cik, use = (str(x if x is not None else "").strip() for x in row)
            digits = "".join(ch for ch in cik if ch.isdigit())
            if not digits:
                if name:
                    problems.append(f"Hedge fund '{name}' needs its SEC CIK number")
                continue
            (off if use.lower() in ("no", "n", "false") else on)[name or digits] = digits.zfill(10)
        _set(new, "funds.list", on)
        _set(new, "funds.list_off", off)
    wb.close()
    return new, problems


def write_yaml(cfg: dict) -> None:
    text = ("# Generated from Settings.xlsx. Edit the spreadsheet rather than this file\n"
            "# (if you do edit this file, the spreadsheet is rebuilt from it at next start).\n"
            + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=200))
    tmp = YAML.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(YAML)
    # give the yaml the spreadsheet's timestamp so it isn't seen as "edited by hand"
    m = mtime()
    if m:
        os.utime(YAML, (m, m))


def add_new_funds(cfg: dict) -> bool:
    """Funds added in an update go into your own list once (not if you switched them off)."""
    try:
        from funds import ADDED_FUNDS
    except Exception:
        return False
    f = cfg.setdefault("funds", {})
    lst = f.get("list")
    if lst is None:
        lst = f["list"] = {}
    have = {str(c).zfill(10) for c in list(lst.values()) + list((f.get("list_off") or {}).values())}
    added = False
    for name, cik in ADDED_FUNDS.items():
        if cik not in have and name not in lst and name not in (f.get("list_off") or {}):
            lst[name] = cik
            added = True
    return added


def startup(cfg: dict) -> dict:
    """At start: create Settings.xlsx if missing; pick whichever of the two files is newer."""
    if not XLSX.exists() or YAML.stat().st_mtime > XLSX.stat().st_mtime + 2:
        try:
            build_workbook(cfg)
            os.utime(YAML, (mtime(), mtime()))
        except PermissionError:
            pass  # Settings.xlsx is open in Excel; keep using the yaml
        return cfg
    new, _ = read_workbook(cfg)
    fresh_funds = add_new_funds(new)
    if new != cfg or fresh_funds:
        write_yaml(new)
    if fresh_funds or _workbook_outdated():
        try:
            build_workbook(new)          # add settings introduced by an update, keeping your values
            os.utime(YAML, (mtime(), mtime()))
        except PermissionError:
            pass
    return new


def _workbook_outdated() -> bool:
    from openpyxl import load_workbook
    try:
        wb = load_workbook(XLSX, read_only=True)
        paths_in = {r[3] for r in wb["Settings"].iter_rows(min_row=2, values_only=True) if len(r) > 3 and r[3]}
        missing_sheet = any(n not in wb.sheetnames for n in ("Favourite stocks", "News sources", "Hedge funds"))
        wb.close()
    except Exception:
        return False
    return missing_sheet or any(p not in paths_in for _, rows in SCHEMA for p, _, _ in rows)


def mtime() -> float:
    try:
        return XLSX.stat().st_mtime
    except OSError:
        return 0.0
