# Stock Monitor

## Install it as a Windows app (recommended)
1. Close Stock Monitor / the monitor window and Excel if they're open.
2. Double-click **`Install Stock Monitor.bat`**. It builds `Stock Monitor.exe` (needs Python once, for the
   build only), installs it, and puts a **Stock Monitor** icon on your Desktop and in the Start menu.
3. Your data moves to **Documents\Stock Monitor**: Settings.xlsx, Trades.xlsx, your open trades and history.
   The *Open data folder* button in the app takes you there.
4. Tick **Start with Windows** in the app if you want it running (and watching the news) from when you log in.

To remove it: `Uninstall Stock Monitor.bat` (your data in Documents\Stock Monitor is kept).
After that, this folder is only needed to install future updates.


## 1. Day-Trading Monitor (live, during market hours)  ->  double-click `run_daytrader.bat`

A window that stays open while the **US** and **London (LSE)** markets are open and:

- **Scans each open market every 3 minutes** for stocks starting an upward run (Yahoo's live
  top gainers and most active lists for the US and the LSE, plus your favourites in each).
  London: 08:00-16:30 UK time, tickers end in `.L` (e.g. `LLOY.L`) and prices are in pence.
  US: 14:30-21:00 UK time. A stock is flagged when at least 4 of these are true:
  up 2%+ today, above VWAP, 9-period EMA above 20-period EMA, RSI 55-75, volume surging,
  broke above the first 15 minutes' high, rising over the last 30 minutes.
  You get a Windows pop-up and a beep. Double-click a row to fill in the buy form.
- **Watches what you bought.** Type the ticker and the price you paid and click *Start watching it*.
  Every minute it checks and tells you to sell when: profit target (+3%), stop loss (-1.5%),
  trailing stop (drops 1.5% from its high once you're up 1%), it falls below VWAP, the
  short-term trend turns down, or the market closes in 15 minutes.
  Click *I sold it* to remove a trade.

- **Watches the news while both markets are closed** (21:00-08:00 UK time and weekends). Every 10 minutes
  it reads CNBC, MarketWatch, Yahoo Finance, Nasdaq, Federal Reserve, BBC Business, Guardian Business and Bank of England feeds, plus Yahoo news for
  your trades and favourite stocks. Each headline gets an impact rating (0-5) and a likely direction;
  important ones appear in the *Market news* tab and big ones (4+) pop up. 30 minutes before each
  market opens you get a *Pre-market briefing*. Ratings use keyword rules; set `use_claude: true` and an
  `ANTHROPIC_API_KEY` environment variable to have Claude rate them and write the briefing instead.

- **Keeps an Excel spreadsheet, `Trades.xlsx`**, updated every minute (button *Open spreadsheet*):
  *Summary* (trades, win rate, average/best/worst %, realised and unrealised profit/loss for US and London),
  *Open trades* (purchase price, market price, change, % change, profit/loss, highest since buying, advice),
  *Closed trades* (buy and sell price, % gain, profit/loss, minutes held) and *Alerts* (every buy idea,
  sell alert, buy and sale). When you click *I sold it* it asks for your sell price. Excel locks a file
  while it's open, so the sheet catches up when you close it.

- **Settings in Excel: `Settings.xlsx`** (button *Edit settings (Excel)*). Change any yellow cell (sell
  targets, stop loss, momentum rules, market hours, news options), add or remove favourite stocks (with your purchase price; the monitor fills in the current price,
  % change and next earnings date, or TBC), or switch
  news sources on/off, then **Save**. Within a few seconds the monitor copies the changes into
  `daytrader.yaml` and starts using them, no restart needed. A bad value (e.g. text where a number goes)
  is ignored, the old value kept, and the window tells you which cell.

All numbers end up in `daytrader.yaml`, but edit them in `Settings.xlsx`. Leave the window open overnight to collect the news. Data note: Yahoo's US prices are close to real-time but can
lag by up to a minute or so; London prices on Yahoo may be delayed by up to 15 minutes, so treat alerts as prompts to look, not as exact fills.

### One shared list
The *Favourite stocks* sheet in Settings.xlsx and the window are the same list. A favourite with a
**purchase price** is a stock you hold: it appears under *My open trades* and gets sell alerts.
Buying in the window adds it to the sheet with its purchase price; *I sold it* clears the purchase
price (the stock stays a favourite) and records the sale in Trades.xlsx. Clearing the purchase price in
Excel simply stops watching it (no sale recorded). The window's *Favourite stocks* tab shows the same list.

### Claude's view (AI suggestions, not financial advice)
Click **Claude settings** once and paste an Anthropic API key (console.anthropic.com > API keys). Then
*Ask Claude* about any ticker, or *Review all my open trades*. Claude gets the monitor's data (prices,
trend and momentum, valuation, analyst targets, earnings date, your position and sell rules, headlines,
hedge-fund activity), searches the web for the latest news, and gives a verdict (Strong buy ... Avoid)
with confidence, horizon, entry/target/stop, reasons and risks. Saved in Trades.xlsx (sheet *Claude*).
Optional automatic reviews of new momentum alerts and of sell alerts, and a daily cap, in Settings.xlsx.

### Hedge funds
Quarterly SEC 13F holdings of 18 well-known funds (Berkshire, ARK, Renaissance, BlackRock, Bridgewater,
Citadel, Pershing Square, Scion, Duquesne, Appaloosa, Tiger Global, Soros, Two Sigma, D. E. Shaw, Coatue,
Viking, Third Point, Baupost): top holdings, what they bought/added/cut/sold, and the stocks most funds
are buying. Plus ARK's daily ETF trades. Edit the list in Settings.xlsx (*Hedge funds* sheet).
Also saved to *Hedge Funds.xlsx*. 13Fs are filed up to 45 days after each quarter.

## 2. Daily swing alerts (once a day)  ->  `run_now.bat` / `schedule.bat`


A small program that runs on your Windows laptop every weekday evening, checks your
stocks using free public data from Yahoo Finance, and alerts you when:

- **a watchlist stock looks attractively priced**: several "buy" signals at once
  (oversold, well off its high, near its 52-week low, below its 200-day average,
  big analyst upside, cheap forward P/E, or below your own target price)
- **a stock you own hits an exit rule**: stop loss, trailing stop, take-profit target,
  overbought, or a break below its 200-day average

It never logs in to or trades on any platform. The signals are rules you control, not advice.

## Setup (about 5 minutes)

1. Install Python 3.11+ from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"**.
2. Edit `config.yaml`: put in your watchlist, your holdings with buy price and date, and adjust the rules.
3. Double-click `setup.bat`. It installs everything and runs a first test check of the daily alerts.
4. Double-click `schedule.bat` to run it automatically every weekday at 22:00.

Run a check any time with `run_now.bat` (add `--test` to re-show alerts you've already seen).

## How you're alerted
- Windows pop-up notification (click it to open the report)
- `reports/latest.html`, a table of every stock with highlighted alerts (a dated copy is kept)
- Optional email: set `email.enabled: true` in config.yaml and set the Windows environment
  variable `STOCK_AGENT_EMAIL_PASSWORD` to a Gmail App Password
- Optional AI commentary from Claude: set `ai_summary.enabled: true` and the environment
  variable `ANTHROPIC_API_KEY`

The same alert isn't repeated for 3 days (`repeat_same_alert_after_days`). `agent.log` keeps a history.

## Updating to a new version
Use `stock-alert-agent-UPDATE.zip`: it holds only program files, never your settings, trades or
spreadsheets, so you can extract it over your folder and click "Replace" for everything.
