package com.stockmonitor.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import java.time.LocalDate

/**
 * Runs in the background with a small permanent notification (Android needs that for
 * minute-by-minute checks). While a market is open it checks your trades every minute
 * and scans for stocks starting an upward run; while markets are shut it reads the news.
 */
class MonitorService : Service() {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var loop: Job? = null
    private var wake: PowerManager.WakeLock? = null
    private var lastScan = mutableMapOf<String, Long>()
    private var lastFav = 0L
    private var lastNews = 0L
    private var briefed = mutableSetOf<String>()
    private var fundsJob: Job? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        Repo.init(this)
        channels(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        ServiceCompat.startForeground(this, ONGOING_ID, ongoing("Starting..."),
            if (Build.VERSION.SDK_INT >= 34) ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE else 0)
        if (intent?.action == ACTION_CHECK_NOW) { lastScan.clear(); lastFav = 0; lastNews = 0 }
        if (intent?.action == ACTION_FUNDS_NOW) fundsDay = ""
        if (fundsJob?.isActive != true) fundsJob = scope.launch { fundsLoop() }
        if (loop?.isActive != true) loop = scope.launch { run() }
        else if (intent?.action == ACTION_CHECK_NOW) { loop?.cancel(); loop = scope.launch { run() } }
        return START_STICKY
    }

    override fun onDestroy() {
        scope.cancel()
        wake?.let { if (it.isHeld) it.release() }
        super.onDestroy()
    }

    private suspend fun run() {
        while (scope.isActive) {
            val st = Repo.settings
            val markets = st.markets.filter { it.enabled }
            val anyOpen = markets.any { it.isOpen() }
            holdWake(anyOpen)
            try {
                tick(st, markets, anyOpen)
            } catch (e: Exception) {
                Repo.status.value = "Problem: ${e.message}"
            }
            val text = markets.joinToString("  ·  ") { it.status() }.ifEmpty { "No markets switched on" }
            Repo.status.value = text
            NotificationManagerCompat.from(this).runCatching { notify(ONGOING_ID, ongoing(text)) }
            // every minute while open; while closed, wake up in time for the next open
            val sleepMin = if (anyOpen) 1.0 else (markets.minOfOrNull { it.minutesToOpen() } ?: 30.0).coerceIn(1.0, 10.0)
            delay((sleepMin * 60_000).toLong())
        }
    }

    // ------------------------------------------------------------ hedge funds, once a day
    private var fundsDay = ""

    private fun unmetered(): Boolean {
        val cm = getSystemService(android.net.ConnectivityManager::class.java)
        val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return false
        return caps.hasCapability(android.net.NetworkCapabilities.NET_CAPABILITY_NOT_METERED)
    }

    private suspend fun fundsLoop() {
        Repo.loadFunds()
        while (scope.isActive) {
            val st = Repo.settings
            val today = LocalDate.now().toString()
            if (st.fundsOn && fundsDay != today) {
                if (st.fundsWifiOnly && !unmetered()) {
                    Repo.fundsStatus.value = "Waiting for Wi-Fi to download fund filings (change this in Settings)."
                } else {
                    fundsDay = today
                    runCatching { refreshFunds(st) }.onFailure { Repo.fundsStatus.value = "Couldn't update fund data: ${it.message}" }
                }
            }
            delay(60_000)
        }
    }

    private fun refreshFunds(st: Settings) {
        val dir = Repo.fundsDir
        val sec = Funds.SEC(st.secEmail)
        val got = mutableListOf<FundReport>()
        val list = Funds.DEFAULT_FUNDS.filter { it.key !in st.fundsOff }
        for ((i, e) in list.entries.withIndex()) {
            Repo.fundsStatus.value = "Checking hedge fund filings (${i + 1} of ${list.size}): ${e.key}..."
            try {
                Funds.refreshFund(sec, dir, e.key, e.value)?.let { got += it }
            } catch (ex: Exception) {
                Repo.fundsStatus.value = "${e.key}: ${ex.message}"
            } catch (oom: OutOfMemoryError) {
                Repo.fundsStatus.value = "${e.key}: filing too big for this phone"
            }
            Repo.funds = got.toList() + Repo.funds.filter { f -> got.none { it.name == f.name } && f.name in list.keys }
            Repo.fundsChanged()
        }
        Repo.funds = got.toList()
        Repo.fundsChanged()
        Repo.fundsStatus.value = "Looking up tickers for fund holdings..."
        Repo.cusipTickers = Funds.mapTickers(dir, got.flatMap { Funds.interestingCusips(it) }, 240_000) { done, total ->
            Repo.cusipTickers = Funds.loadTickers(dir)
            Repo.fundsStatus.value = "Looking up tickers for fund holdings ($done of $total)..."
            Repo.fundsChanged()
        }
        if (st.arkOn) {
            Repo.fundsStatus.value = "Checking ARK's daily trades..."
            Repo.ark = Funds.refreshArk(dir)
        }
        Repo.fundsStatus.value = "Updated " + System.currentTimeMillis().clock()
        Repo.fundsChanged()
    }

    private fun holdWake(on: Boolean) {
        if (on && wake?.isHeld != true) {
            wake = (getSystemService(POWER_SERVICE) as PowerManager)
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "StockMonitor:market").apply { acquire(9 * 3600_000L) }
        } else if (!on && wake?.isHeld == true) wake?.release()
    }

    private fun tick(st: Settings, markets: List<MarketSettings>, anyOpen: Boolean) {
        val now = System.currentTimeMillis()
        // 1. open trades: sell checks every minute while their market is open
        val trades = Repo.trades()
        val today = LocalDate.now().toString()
        val live = trades.filter { marketFor(it.ticker, st.markets).let { m -> m.enabled && m.isOpen() } }
        if (live.isNotEmpty()) {
            val bars = Yahoo.barsMany(live.map { it.ticker }.distinct(), "1m", "2d")
            for (t in live) {
                if (t.alertedDay != today) { t.alerted.clear(); t.alertedDay = today }
                val b = bars[t.ticker]
                if (b == null) { t.advice = "No data (check ticker)"; continue }
                val mk = marketFor(t.ticker, st.markets)
                for ((key, msg) in sellCheck(t, b, st.selling, st.momentum, if (mk.isOpen()) mk.minutesToClose() else null)) {
                    if (key in t.alerted) continue
                    t.alerted += key
                    alert(t.ticker, if (msg.startsWith("SELL")) "SELL ${t.ticker}" else "${t.ticker}: consider selling", msg, "sell")
                }
            }
            Repo.updateTrades(live)
        }

        // 2. market scan for stocks starting an upward run
        if (st.scannerOn) for (mk in markets.filter { it.isOpen() }) {
            if (now - (lastScan[mk.name] ?: 0) < st.scanEveryMinutes * 60_000L) continue
            lastScan[mk.name] = now
            val found = scan(mk, st)
            val others = Repo.hits().filter { marketFor(it.ticker, st.markets).name != mk.name }
            Repo.setHits((found + others).sortedWith(compareByDescending<Hit> { it.score }.thenByDescending { it.dayPct }))
            for (h in found) {
                val last = Repo.lastHitAlert[h.ticker] ?: 0
                if (now - last < st.realertAfterMinutes * 60_000L) continue
                Repo.lastHitAlert[h.ticker] = now
                val body = "${h.price.f2()}${unit(h.ticker)}, ${h.dayPct.pct()} today, score ${h.score}: ${h.reasons.joinToString(", ")}" +
                    (if (h.flow.isNotEmpty()) ". ${h.flow}" else "")
                alert(h.ticker, "Moving up: ${h.ticker}", body, "mover", notify = st.notifyMovers)
            }
        }

        // 3. favourites prices: every 5 minutes while a market is open, hourly when shut
        if (now - lastFav > (if (anyOpen) 5 else 60) * 60_000L) {
            lastFav = now
            for (f in Repo.favourites()) Yahoo.runCatching { quote(f.ticker) }.getOrNull()?.let { (p, c) -> Repo.updateFavourite(f.ticker, p, c) }
            Repo.favouritesSaved()
        }

        // 4. news while markets are shut, plus a briefing 30 minutes before each open
        if (st.newsOn && !anyOpen && now - lastNews > 10 * 60_000L) {
            lastNews = now
            val fresh = News.fetchNew(Repo.newsSeen, Repo.watchList())
            Repo.addNews(fresh)
            for (n in fresh.filter { it.impact >= st.newsAlertImpact }.take(3))
                alert(n.tickers.firstOrNull() ?: "", "News (${n.impact}/5): ${n.source}", n.title, "news")
        }
        if (st.newsOn) for (mk in markets) {
            val mins = mk.minutesToOpen()
            val key = mk.name + LocalDate.now()
            if (mins in 0.5..30.0 && key !in briefed) {
                briefed += key
                val important = Repo.news().filter { it.impact >= st.newsMinImpact && it.time > now - 18 * 3600_000L }
                val body = if (important.isEmpty()) "Quiet night: no high-impact headlines found."
                    else "Top headlines:\n" + important.take(5).joinToString("\n") { "- ${it.title}" }
                alert("", "${mk.name} opens in ${mins.f0()} min: briefing", body, "news")
            }
        }
    }

    private fun scan(mk: MarketSettings, st: Settings): List<Hit> {
        val tickers = mk.alwaysScan.toMutableList()
        val quotes = mk.yahooLists.flatMap { runCatching { Yahoo.predefined(it, st.stocksPerList) }.getOrDefault(emptyList()) } +
            (if (mk.screenExchange.isNotEmpty())
                runCatching { Yahoo.exchangeMovers(mk.screenExchange, mk.minPrice, mk.minDayVolume, st.stocksPerList) }.getOrDefault(emptyList())
            else emptyList())
        for (q in quotes) {
            if (q.optDouble("regularMarketPrice", 0.0) < mk.minPrice) continue
            if (q.optDouble("regularMarketVolume", 0.0) < mk.minDayVolume) continue
            if (q.optString("quoteType", "EQUITY") != "EQUITY") continue
            tickers += q.optString("symbol")
        }
        val universe = tickers.filter { it.isNotBlank() }.map { it.uppercase() }.distinct()
        val bars = Yahoo.barsMany(universe, "5m", "5d")
        return bars.mapNotNull { (t, b) -> runCatching { momentumCheck(t, b, st.momentum) }.getOrNull() }
            .sortedWith(compareByDescending<Hit> { it.score }.thenByDescending { it.dayPct })
    }

    private fun alert(ticker: String, title: String, body: String, kind: String, notify: Boolean = true) {
        Repo.addAlert(AlertEntry(System.currentTimeMillis(), ticker, "$title. $body", kind))
        if (!notify) return
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java)
            .putExtra("tab", if (kind == "sell") 0 else if (kind == "mover") 1 else 4), PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val n = NotificationCompat.Builder(this, if (kind == "sell") CH_SELL else CH_ALERTS)
            .setSmallIcon(R.drawable.ic_notify)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setContentIntent(open)
            .setAutoCancel(true)
            .build()
        runCatching { NotificationManagerCompat.from(this).notify((title + now()).hashCode(), n) }
    }

    private fun now() = System.nanoTime()

    private fun ongoing(text: String): Notification {
        val open = PendingIntent.getActivity(this, 1, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        return NotificationCompat.Builder(this, CH_ONGOING)
            .setSmallIcon(R.drawable.ic_notify)
            .setContentTitle("Stock Monitor is watching")
            .setContentText(text)
            .setOngoing(true)
            .setSilent(true)
            .setContentIntent(open)
            .build()
    }

    companion object {
        const val ONGOING_ID = 1
        const val CH_ONGOING = "monitor"
        const val CH_SELL = "sell"
        const val CH_ALERTS = "alerts"
        const val ACTION_CHECK_NOW = "check_now"
        const val ACTION_FUNDS_NOW = "funds_now"

        fun channels(ctx: Context) {
            val nm = ctx.getSystemService(NotificationManager::class.java)
            nm.createNotificationChannel(NotificationChannel(CH_ONGOING, "Monitor running", NotificationManager.IMPORTANCE_LOW))
            nm.createNotificationChannel(NotificationChannel(CH_SELL, "Sell alerts", NotificationManager.IMPORTANCE_HIGH)
                .apply { description = "When to sell your open trades" })
            nm.createNotificationChannel(NotificationChannel(CH_ALERTS, "Movers and news", NotificationManager.IMPORTANCE_HIGH)
                .apply { description = "Stocks starting an upward run, big news and the pre-market briefing" })
        }

        fun start(ctx: Context, checkNow: Boolean = false, fundsNow: Boolean = false) {
            val i = Intent(ctx, MonitorService::class.java)
            if (checkNow) i.action = ACTION_CHECK_NOW
            if (fundsNow) i.action = ACTION_FUNDS_NOW
            ContextCompat.startForegroundService(ctx, i)
        }

        fun stop(ctx: Context) = ctx.stopService(Intent(ctx, MonitorService::class.java))
    }
}
