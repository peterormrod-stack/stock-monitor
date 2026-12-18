"""
Hedge fund tracker.

* Quarterly holdings of big / high-performing funds from their SEC 13F filings
  (BlackRock, ARK, Renaissance, Berkshire, Bridgewater, Citadel, Pershing Square,
  Scion, Duquesne, Appaloosa, Tiger Global, Soros, Two Sigma, D. E. Shaw ...).
  For each fund: top holdings, and what they bought, added to, cut or sold
  compared with the quarter before.
  Note: 13Fs cover US-listed long positions only and are filed up to 45 days
  after each quarter ends, so they show what funds held, not what they're doing today.
* ARK Invest publishes its ETF holdings every trading day, so the monitor
  compares day to day to show ARK's latest buys and sells.

Everything is cached in Documents\\Stock Monitor\\funds so it only downloads what's new.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import time
import xml.etree.ElementTree as ET

from paths import DATA, YF_LOCK

CACHE = DATA / "funds"
CACHE.mkdir(exist_ok=True)
CUSIP_FILE = CACHE / "cusip_tickers.json"

DEFAULT_FUNDS = [
    ("Berkshire Hathaway (Buffett)", "0001067983"),
    ("ARK Investment Management", "0001697748"),
    ("Renaissance Technologies", "0001037389"),
    ("BlackRock", "0001364742"),
    ("Bridgewater Associates", "0001350694"),
    ("Citadel Advisors", "0001423053"),
    ("Pershing Square (Ackman)", "0001336528"),
    ("Scion Asset Management (Burry)", "0001649339"),
    ("Duquesne Family Office (Druckenmiller)", "0001536411"),
    ("Appaloosa (Tepper)", "0001656456"),
    ("Tiger Global", "0001167483"),
    ("Soros Fund Management", "0001029160"),
    ("Two Sigma Investments", "0001179392"),
    ("D. E. Shaw", "0001009207"),
    ("Coatue Management", "0001135730"),
    ("Viking Global", "0001103804"),
    ("Third Point (Loeb)", "0001040273"),
    ("Baupost Group (Klarman)", "0001061768"),
    ("Millennium Management", "0001273087"),
    ("Point72 (Cohen)", "0001603466"),
    ("Elliott Investment Management", "0001791786"),
    ("Lone Pine Capital", "0001061165"),
    ("Greenlight / DME Capital (Einhorn)", "0001489933"),
    ("Icahn (Carl Icahn)", "0000921669"),
    ("ValueAct", "0001418814"),
    ("Jana Partners", "0001998597"),
    ("Fundsmith (Terry Smith)", "0001569205"),
    ("Marshall Wace", "0001318757"),
]

# added in 2026.12.18-8: put into existing users' lists once (unless they switched them off)
ADDED_FUNDS = {'Millennium Management': '0001273087', 'Point72 (Cohen)': '0001603466', 'Elliott Investment Management': '0001791786', 'Lone Pine Capital': '0001061165', 'Greenlight / DME Capital (Einhorn)': '0001489933', 'Icahn (Carl Icahn)': '0000921669', 'ValueAct': '0001418814', 'Jana Partners': '0001998597', 'Fundsmith (Terry Smith)': '0001569205', 'Marshall Wace': '0001318757'}

ARK_ETFS = {
    "ARKK": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_INNOVATION_ETF_ARKK_HOLDINGS.csv",
    "ARKW": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_NEXT_GENERATION_INTERNET_ETF_ARKW_HOLDINGS.csv",
    "ARKG": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_GENOMIC_REVOLUTION_ETF_ARKG_HOLDINGS.csv",
    "ARKQ": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_AUTONOMOUS_TECH._&_ROBOTICS_ETF_ARKQ_HOLDINGS.csv",
    "ARKF": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_BLOCKCHAIN_&_FINTECH_INNOVATION_ETF_ARKF_HOLDINGS.csv",
    "ARKX": "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_SPACE_EXPLORATION_&_INNOVATION_ETF_ARKX_HOLDINGS.csv",
}

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def _log(msg: str) -> None:
    try:
        from daytrader import log
        log(msg)
    except Exception:
        print(msg)


# ---------------------------------------------------------------- SEC access
class SEC:
    """Polite EDGAR client: declared User-Agent, max ~5 requests/second (SEC allows 10)."""

    def __init__(self, contact: str):
        import requests
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": f"Stock Monitor personal app {contact or 'stockmonitor@example.com'}",
                               "Accept-Encoding": "gzip, deflate"})
        self.last = 0.0

    def get(self, url: str):
        wait = 0.2 - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        self.last = time.time()
        r = self.s.get(url, timeout=30)
        if r.status_code == 403:
            raise RuntimeError("SEC refused the request. Put your email in 'SEC contact email' in Settings.xlsx.")
        r.raise_for_status()
        return r


def _filings_13f(sec: SEC, cik: str) -> list[dict]:
    """Latest original 13F-HR filings, newest first."""
    data = sec.get(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json").json()
    rec = data["filings"]["recent"]
    out = []
    for form, acc, filed, period in zip(rec["form"], rec["accessionNumber"], rec["filingDate"], rec["reportDate"]):
        if form == "13F-HR":
            out.append({"accession": acc, "filed": filed, "period": period})
    return out


def _info_table(sec: SEC, cik: str, accession: str) -> list[dict]:
    """Holdings from one 13F filing, combined per security (CUSIP), options left out."""
    folder = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}"
    items = sec.get(folder + "/index.json").json()["directory"]["item"]
    xmls = [i["name"] for i in items if i["name"].lower().endswith(".xml") and "primary_doc" not in i["name"].lower()]
    if not xmls:
        return []
    root = ET.fromstring(sec.get(f"{folder}/{xmls[0]}").content)
    strip = lambda tag: tag.split("}")[-1]
    agg: dict[str, dict] = {}
    for it in root.iter():
        if strip(it.tag) != "infoTable":
            continue
        f = {strip(c.tag): c for c in it}
        if "putCall" in f and (f["putCall"].text or "").strip():
            continue                                    # skip option positions
        cusip = (f["cusip"].text or "").strip().upper()
        shares_el = next((c for c in it.iter() if strip(c.tag) == "sshPrnamt"), None)
        shares = float(shares_el.text) if shares_el is not None and shares_el.text else 0.0
        value = float(f["value"].text or 0) if "value" in f else 0.0
        a = agg.setdefault(cusip, {"cusip": cusip, "name": (f["nameOfIssuer"].text or "").strip(),
                                   "class": (f.get("titleOfClass").text or "").strip() if f.get("titleOfClass") is not None else "",
                                   "value": 0.0, "shares": 0.0})
        a["value"] += value
        a["shares"] += shares
    return list(agg.values())


def _quarter(period: str) -> str:
    d = dt.date.fromisoformat(period)
    return f"Q{(d.month - 1) // 3 + 1} {d.year}"


def refresh_fund(sec: SEC, name: str, cik: str) -> dict | None:
    """Download the latest two 13Fs (if not cached) and work out what changed."""
    path = CACHE / f"{int(cik)}.json"
    cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if cached.get("checked") == dt.date.today().isoformat():
        return cached
    filings = _filings_13f(sec, cik)
    if not filings:
        return None
    latest = filings[0]
    if cached.get("accession") == latest["accession"]:
        cached["checked"] = dt.date.today().isoformat()
        path.write_text(json.dumps(cached), encoding="utf-8")
        return cached
    cur = _info_table(sec, cik, latest["accession"])
    prev = _info_table(sec, cik, filings[1]["accession"]) if len(filings) > 1 else []
    # Very old filings reported value in $ thousands; from 2023 in dollars
    if latest["period"] < "2022-12-31":
        for h in cur:
            h["value"] *= 1000
    total = sum(h["value"] for h in cur) or 1
    before = {h["cusip"]: h for h in prev}
    for h in cur:
        p = before.pop(h["cusip"], None)
        h["weight"] = h["value"] / total * 100
        if p is None:
            h["action"], h["change_pct"] = "NEW", None
        else:
            ch = (h["shares"] / p["shares"] - 1) * 100 if p["shares"] else 0
            h["change_pct"] = ch
            h["action"] = "ADDED" if ch > 1 else "REDUCED" if ch < -1 else "No change"
    sold = [{"cusip": p["cusip"], "name": p["name"], "class": p.get("class", ""), "value": 0.0, "shares": 0.0,
             "weight": 0.0, "action": "SOLD OUT", "change_pct": -100.0, "prev_value": p["value"]}
            for p in before.values()]
    cur.sort(key=lambda h: -h["value"])
    out = {"name": name, "cik": cik, "accession": latest["accession"], "filed": latest["filed"],
           "period": latest["period"], "quarter": _quarter(latest["period"]),
           "prev_period": filings[1]["period"] if len(filings) > 1 else None,
           "total_value": total, "positions": len(cur), "holdings": cur, "sold": sold,
           "checked": dt.date.today().isoformat()}
    path.write_text(json.dumps(out), encoding="utf-8")
    return out


# ---------------------------------------------------------------- CUSIP -> ticker
def _cusips() -> dict:
    try:
        return json.loads(CUSIP_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def map_tickers(cusips: list[str], budget_seconds: float = 60, progress=None) -> dict:
    """Look up tickers for CUSIPs with OpenFIGI (free, rate limited). Cached forever.
    Saved after every batch, so closing the app part-way loses nothing. progress(done, total) is
    called now and then so the window can show the tickers found so far."""
    import requests
    known = _cusips()
    todo = [c for c in dict.fromkeys(cusips) if c and c not in known]
    start = time.time()
    for i in range(0, len(todo), 10):
        if time.time() - start > budget_seconds:
            break
        batch = todo[i:i + 10]
        try:
            r = requests.post("https://api.openfigi.com/v3/mapping", timeout=30,
                              json=[{"idType": "ID_CUSIP", "idValue": c, "exchCode": "US"} for c in batch])
            if r.status_code == 429:
                time.sleep(15)
                continue
            r.raise_for_status()
            for c, res in zip(batch, r.json()):
                data = res.get("data") or []
                known[c] = data[0].get("ticker", "") if data else ""
            _save_cusips(known)
            if progress and (i // 10) % 12 == 11:
                progress(i + len(batch), len(todo))
        except Exception as e:
            _log(f"Ticker lookup failed: {e}")
            break
        time.sleep(2.6)                              # stay under 25 requests a minute
    _save_cusips(known)
    return known


def _save_cusips(known: dict) -> None:
    tmp = CUSIP_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(known), encoding="utf-8")
    tmp.replace(CUSIP_FILE)


def interesting_cusips(fund: dict, top: int = 40) -> list[str]:
    h = fund.get("holdings", [])
    picks = h[:top]
    picks += sorted([x for x in h if x["action"] in ("NEW", "ADDED")], key=lambda x: -x["value"])[:25]
    picks += sorted([x for x in h if x["action"] == "REDUCED"], key=lambda x: -x["value"])[:15]
    picks += sorted(fund.get("sold", []), key=lambda x: -x.get("prev_value", 0))[:15]
    return [x["cusip"] for x in picks]


def with_tickers(fund: dict) -> dict:
    m = _cusips()
    for x in fund.get("holdings", []) + fund.get("sold", []):
        x["ticker"] = m.get(x["cusip"], "")
    return fund


# ---------------------------------------------------------------- ARK daily
def _num(s: str) -> float:
    s = re.sub(r"[^0-9.\-]", "", s or "")
    return float(s) if s not in ("", "-", ".") else 0.0


def refresh_ark(etfs: dict | None = None) -> dict:
    """Today's ARK ETF holdings vs the previous trading day. Returns {etf: {...}}."""
    import requests
    out = {}
    for etf, url in (etfs or ARK_ETFS).items():
        path = CACHE / f"ark_{etf}.json"
        hist = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        try:
            r = requests.get(url, headers={"User-Agent": BROWSER_UA}, timeout=30)
            r.raise_for_status()
            rows = [row for row in csv.DictReader(io.StringIO(r.content.decode("utf-8-sig", "replace")))
                    if (row.get("company") or "").strip() and (row.get("date") or "").strip()[:1].isdigit()]
        except Exception as e:
            _log(f"ARK {etf} holdings download failed: {e}")
            if hist:
                out[etf] = hist
            continue
        if not rows:
            continue
        day = rows[0]["date"].strip()
        snap = {}
        for row in rows:
            key = (row.get("ticker") or row.get("cusip") or row["company"]).strip()
            snap[key] = {"ticker": (row.get("ticker") or "").strip(), "name": row["company"].strip(),
                         "shares": _num(row.get("shares", "")),
                         "value": _num(next((v for k, v in row.items() if k and k.startswith("market value")), "")),
                         "weight": _num(next((v for k, v in row.items() if k and k.startswith("weight")), ""))}
        days = hist.get("days", {})
        days[day] = snap
        keep = sorted(days, key=lambda d: dt.datetime.strptime(d, "%m/%d/%Y") if "/" in d else d)[-2:]
        days = {d: days[d] for d in keep}
        trades = []
        if len(keep) == 2:
            a, b = days[keep[0]], days[keep[1]]
            for k in set(a) | set(b):
                sa, sb = a.get(k, {}).get("shares", 0), b.get(k, {}).get("shares", 0)
                if abs(sb - sa) > 0.5:
                    x = b.get(k) or a.get(k)
                    px = x["value"] / x["shares"] if x.get("shares") else 0
                    trades.append({"ticker": x["ticker"], "name": x["name"], "value_change": (sb - sa) * px,
                                   "action": "BUY (new)" if sa == 0 else "SELL (all)" if sb == 0 else "BUY" if sb > sa else "SELL",
                                   "shares_change": sb - sa, "change_pct": ((sb / sa - 1) * 100) if sa else None,
                                   "weight": b.get(k, {}).get("weight", 0)})
            trades.sort(key=lambda t: -abs(t["value_change"]))
        out[etf] = {"etf": etf, "days": days, "date": keep[-1], "prev_date": keep[0] if len(keep) == 2 else None,
                    "trades": trades}
        path.write_text(json.dumps(out[etf]), encoding="utf-8")
    return out


# ---------------------------------------------------------------- summaries
def consensus(funds: list[dict], top: int = 40) -> list[dict]:
    """Stocks the most tracked funds opened or added to last quarter."""
    agg: dict[str, dict] = {}
    for f in funds:
        for h in f.get("holdings", []):
            if h["action"] in ("NEW", "ADDED"):
                a = agg.setdefault(h["cusip"], {"cusip": h["cusip"], "name": h["name"], "ticker": h.get("ticker", ""),
                                                "buyers": [], "value": 0.0})
                a["buyers"].append(f["name"].split(" (")[0])
                a["value"] += h["value"]
    rows = sorted(agg.values(), key=lambda a: (-len(a["buyers"]), -a["value"]))[:top]
    for r in rows:
        r["funds"] = len(r["buyers"])
    return rows


def consensus_sells(funds: list[dict], top: int = 40) -> list[dict]:
    """Stocks the most tracked funds sold out of or cut back in their latest 13F, with an estimate
    of the dollar value sold (from the change in shares)."""
    agg: dict[str, dict] = {}
    for f in funds:
        who = f["name"].split(" (")[0]
        for h in f.get("holdings", []):
            if h["action"] == "REDUCED" and h.get("change_pct") is not None and h["change_pct"] > -100:
                ch = h["change_pct"] / 100
                a = agg.setdefault(h["cusip"], {"cusip": h["cusip"], "name": h["name"], "ticker": h.get("ticker", ""),
                                                "sellers": [], "sold_out": 0, "value": 0.0})
                a["sellers"].append(f"{who} ({h['change_pct']:+.0f}%)")
                a["value"] += h["value"] * (-ch) / (1 + ch)
        for h in f.get("sold", []):
            a = agg.setdefault(h["cusip"], {"cusip": h["cusip"], "name": h["name"], "ticker": h.get("ticker", ""),
                                            "sellers": [], "sold_out": 0, "value": 0.0})
            a["sellers"].append(f"{who} (sold all)")
            a["sold_out"] += 1
            a["value"] += h.get("prev_value", 0)
    rows = sorted(agg.values(), key=lambda a: (-len(a["sellers"]), -a["value"]))[:top]
    for r in rows:
        r["funds"] = len(r["sellers"])
    return rows


def notes_for(ticker: str, funds: list[dict], ark: dict) -> list[str]:
    """One-line notes on what tracked funds did with this stock (for Claude and the app)."""
    t = ticker.upper()
    out = []
    for f in funds:
        for h in f.get("holdings", []) + f.get("sold", []):
            if h.get("ticker", "").upper() == t:
                ch = "" if h.get("change_pct") is None else f" ({h['change_pct']:+.0f}% shares)"
                out.append(f"{f['name']}: {h['action']}{ch} in {f['quarter']} 13F, "
                           f"{h['weight']:.2f}% of portfolio, ${h['value'] / 1e6:,.0f}m")
    for etf, d in ark.items():
        for tr in d.get("trades", []):
            if tr["ticker"].upper() == t:
                out.append(f"ARK {etf} daily holdings {d['date']}: {tr['action']} {abs(tr['shares_change']):,.0f} shares")
    return out


# ---------------------------------------------------------------- Excel export
def _yahoo_symbol(t: str) -> str:
    """13F/OpenFIGI style (BRK/B, BF.B) to Yahoo style (BRK-B)."""
    t = t.strip().upper()
    return t if t.endswith(".L") else t.replace("/", "-").replace(".", "-")


def price_changes(tickers: list[str]) -> dict[str, dict]:
    """Latest price and % change vs yesterday's close, a week ago and a month ago.
    Returns {ticker: {price, day, week, month}} (the changes are % numbers, None if unknown)."""
    import pandas as pd
    import yfinance as yf

    out: dict[str, dict] = {}
    tickers = [t for t in dict.fromkeys(tickers) if t]
    for i in range(0, len(tickers), 100):
        chunk = tickers[i:i + 100]
        sym = {t: _yahoo_symbol(t) for t in chunk}
        try:
            with YF_LOCK:
                df = yf.download(list(dict.fromkeys(sym.values())), period="3mo", interval="1d", group_by="ticker",
                                 threads=True, progress=False, auto_adjust=False)
        except Exception:
            continue
        for t, y in sym.items():
            try:
                sub = df[y] if isinstance(df.columns, pd.MultiIndex) else df
                close = sub["Close"].dropna()
            except KeyError:
                continue
            if close.empty:
                continue
            price = float(close.iloc[-1])
            last = close.index[-1]

            def pct(ref):
                return None if ref is None or ref <= 0 else (price / ref - 1) * 100

            def close_on_or_before(when):
                before = close[close.index <= when]
                return float(before.iloc[-1]) if len(before) else None

            out[t] = {
                "price": price,
                "day": pct(float(close.iloc[-2]) if len(close) >= 2 else None),
                "week": pct(close_on_or_before(last - pd.Timedelta(days=7))),
                "month": pct(close_on_or_before(last - pd.DateOffset(months=1))),
            }
    return out


def write_excel(funds: list[dict], ark: dict) -> str:
    """Documents\\Stock Monitor\\Hedge Funds.xlsx. Returns '' or a problem."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.formatting.rule import CellIsRule

    head_fill, head_font = PatternFill("solid", fgColor="1F3864"), Font(bold=True, color="FFFFFF")
    green, red = PatternFill("solid", fgColor="E3F7E3"), PatternFill("solid", fgColor="FFD6D6")

    def sheet(ws, title, headers, rows, widths, fmts=None, colour_col=None):
        ws.append([title])
        ws["A1"].font = Font(bold=True, size=12)
        ws.append(headers)
        for c in ws[2]:
            c.fill, c.font = head_fill, head_font
        for r in rows:
            ws.append(r)
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w
        for col, f in (fmts or {}).items():
            for cell in ws[col][2:]:
                cell.number_format = f
        if colour_col and ws.max_row > 2:
            rng = f"{colour_col}3:{colour_col}{ws.max_row}"
            ws.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=["0"], fill=green))
            ws.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=["0"], fill=red))
        ws.freeze_panes = "A3"

    wb = Workbook()
    ws = wb.active
    ws.title = "Most bought"
    sheet(ws, "Stocks most tracked funds opened or added to in their latest 13F (quarterly, up to 45 days old)",
          ["Ticker", "Company", "Funds buying", "Which funds", "Combined value $m"],
          [[c.get("ticker"), c["name"], c["funds"], ", ".join(c["buyers"]), c["value"] / 1e6] for c in consensus(funds, 60)],
          [10, 34, 13, 90, 18], {"E": "#,##0"})
    ws = wb.create_sheet("Most sold")
    sheet(ws, "Stocks most tracked funds sold out of or cut back in their latest 13F (value sold is an estimate)",
          ["Ticker", "Company", "Funds selling", "Sold out", "Which funds", "Value sold $m"],
          [[c.get("ticker"), c["name"], c["funds"], c["sold_out"], ", ".join(c["sellers"]), c["value"] / 1e6]
           for c in consensus_sells(funds, 60)],
          [10, 34, 13, 10, 90, 16], {"F": "#,##0"})
    ws = wb.create_sheet("ARK daily trades")
    rows = []
    for etf, d in ark.items():
        for t in d.get("trades", []):
            rows.append([d["date"], etf, t["ticker"], t["name"], t["action"], t["shares_change"],
                         None if t["change_pct"] is None else t["change_pct"] / 100, t["weight"] / 100])
    sheet(ws, "ARK Invest ETF holdings, latest trading day vs the day before",
          ["Date", "ETF", "Ticker", "Company", "Action", "Shares change", "% change", "Weight now"],
          rows, [12, 7, 9, 34, 12, 15, 11, 11], {"F": "+#,##0;-#,##0", "G": "+0.0%;-0.0%", "H": "0.00%"}, "F")
    for f in funds:
        title = re.sub(r"[\\/*?:\[\]]", "", f["name"])[:31]
        ws = wb.create_sheet(title)
        rows = [[h.get("ticker"), h["name"], h["action"], None if h.get("change_pct") is None else h["change_pct"] / 100,
                 h["value"] / 1e6, h["weight"] / 100, h["shares"]] for h in f["holdings"][:150]]
        rows += [[h.get("ticker"), h["name"], "SOLD OUT", -1.0, 0, 0, 0]
                 for h in sorted(f["sold"], key=lambda x: -x.get("prev_value", 0))[:40]]
        sheet(ws, f"{f['name']}: 13F for {f['quarter']} (filed {f['filed']}), {f['positions']} positions, "
                  f"${f['total_value'] / 1e9:,.1f}bn",
              ["Ticker", "Company", "Action vs last quarter", "% change in shares", "Value $m", "% of portfolio", "Shares"],
              rows, [9, 36, 20, 17, 12, 14, 16],
              {"D": "+0.0%;-0.0%", "E": "#,##0.0", "F": "0.00%", "G": "#,##0"}, "D")
    path = DATA / "Hedge Funds.xlsx"
    tmp = DATA / "~HedgeFunds.saving.xlsx"
    wb.save(tmp)
    try:
        tmp.replace(path)
    except PermissionError:
        tmp.unlink(missing_ok=True)
        return "Hedge Funds.xlsx is open in Excel; it will update once you close it"
    return ""
