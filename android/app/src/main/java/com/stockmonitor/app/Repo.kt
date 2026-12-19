package com.stockmonitor.app

import android.content.Context
import kotlinx.coroutines.flow.MutableStateFlow
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * Everything the app keeps: settings, open trades, favourites, closed trades, alerts,
 * the latest "moving up" list and news. Saved as JSON files in the app's private folder.
 * The screens redraw whenever [version] changes.
 */
object Repo {
    private lateinit var dir: File
    val version = MutableStateFlow(0)
    val status = MutableStateFlow("Not started")

    var settings = Settings(); private set
    private val trades = mutableListOf<Trade>()
    private val favourites = mutableListOf<Favourite>()
    private val closed = mutableListOf<ClosedTrade>()
    private val alerts = mutableListOf<AlertEntry>()
    private var hits = listOf<Hit>()
    private val news = mutableListOf<NewsItem>()
    val newsSeen = mutableMapOf<String, Long>()
    val lastHitAlert = mutableMapOf<String, Long>()
    var monitorOn = true; private set

    // hedge funds (kept in memory; cached as files in the funds folder)
    lateinit var fundsDir: File; private set
    @Volatile var funds: List<FundReport> = emptyList()
    @Volatile var ark: Map<String, ArkReport> = emptyMap()
    @Volatile var cusipTickers: Map<String, String> = emptyMap()
    val fundsStatus = MutableStateFlow("")
    @Volatile var fundsLoaded = false

    /** Load cached fund data (once, off the main thread). */
    fun loadFunds() {
        if (fundsLoaded) return
        fundsLoaded = true
        funds = Funds.DEFAULT_FUNDS.mapNotNull { (n, cik) -> Funds.cached(fundsDir, cik)?.copy(name = n) }
            .filter { it.name !in settings.fundsOff }
        ark = Funds.cachedArk(fundsDir)
        cusipTickers = Funds.loadTickers(fundsDir)
        version.value++
    }

    fun fundsChanged() { version.value++ }

    fun init(ctx: Context) {
        if (::dir.isInitialized) return
        dir = ctx.filesDir
        fundsDir = File(dir, "funds").apply { mkdirs() }
        synchronized(this) {
            read("settings.json")?.let { settings = settingsFrom(JSONObject(it)) }
            read("trades.json")?.let { a -> JSONArray(a).forEachObj { trades += tradeFrom(it) } }
            read("favourites.json")?.let { a -> JSONArray(a).forEachObj { favourites += favFrom(it) } }
            read("closed.json")?.let { a -> JSONArray(a).forEachObj { closed += closedFrom(it) } }
            read("alerts.json")?.let { a -> JSONArray(a).forEachObj { alerts += alertFrom(it) } }
            read("hits.json")?.let { a -> hits = JSONArray(a).mapObj { hitFrom(it) } }
            read("news.json")?.let { a -> JSONArray(a).forEachObj { news += newsFrom(it) } }
            read("news_seen.json")?.let { s -> JSONObject(s).let { o -> o.keys().forEach { newsSeen[it] = o.getLong(it) } } }
            monitorOn = ctx.getSharedPreferences("app", 0).getBoolean("monitorOn", true)
        }
    }

    // ------------------------------------------------------------ reading
    fun trades() = synchronized(this) { trades.map { it.copy(alerted = it.alerted.toMutableList()) } }
    fun favourites() = synchronized(this) { favourites.map { it.copy() } }
    fun closed() = synchronized(this) { closed.toList() }
    fun alerts() = synchronized(this) { alerts.toList() }
    fun hits() = synchronized(this) { hits }
    fun news() = synchronized(this) { news.toList() }

    /** Tickers whose news matters: open trades, favourites and the always-scan lists. */
    fun watchList(): Set<String> = synchronized(this) {
        (trades.map { it.ticker } + favourites.map { it.ticker } + settings.markets.flatMap { it.alwaysScan }).toSet()
    }

    // ------------------------------------------------------------ changes
    private fun changed(vararg files: String) {
        synchronized(this) {
            for (f in files) when (f) {
                "settings" -> write("settings.json", settings.toJson().toString(1))
                "trades" -> write("trades.json", JSONArray(trades.map { it.toJson() }).toString(1))
                "favourites" -> write("favourites.json", JSONArray(favourites.map { it.toJson() }).toString(1))
                "closed" -> write("closed.json", JSONArray(closed.map { it.toJson() }).toString(1))
                "alerts" -> write("alerts.json", JSONArray(alerts.map { it.toJson() }).toString())
                "hits" -> write("hits.json", JSONArray(hits.map { it.toJson() }).toString())
                "news" -> {
                    write("news.json", JSONArray(news.map { it.toJson() }).toString())
                    write("news_seen.json", JSONObject(newsSeen.toMap()).toString())
                }
            }
        }
        version.value++
    }

    fun saveSettings(s: Settings) {
        synchronized(this) { settings = s }
        changed("settings")
        fundsLoaded = false
        Thread { loadFunds() }.start()      // shows funds switched on or off straight away
    }

    fun setMonitorOn(ctx: Context, on: Boolean) {
        monitorOn = on
        ctx.getSharedPreferences("app", 0).edit().putBoolean("monitorOn", on).apply()
        version.value++
    }

    /** Add or replace an open trade. Also keeps it on the favourites list with its purchase price. */
    fun saveTrade(t: Trade, oldTicker: String? = null) {
        synchronized(this) {
            val i = trades.indexOfFirst { it.ticker == (oldTicker ?: t.ticker) }
            if (i >= 0) {
                val old = trades[i]
                val sameBuy = old.buyPrice == t.buyPrice && old.ticker == t.ticker
                trades[i] = t.copy(peak = if (sameBuy) old.peak else 0.0, lastPrice = old.lastPrice,
                    alerted = if (sameBuy) old.alerted else mutableListOf(), boughtAt = if (sameBuy) old.boughtAt else t.boughtAt)
            } else trades += t
            val f = favourites.firstOrNull { it.ticker == (oldTicker ?: t.ticker) }
            if (f != null) { f.ticker = t.ticker; f.purchasePrice = t.buyPrice } else favourites += Favourite(t.ticker, t.buyPrice)
        }
        changed("trades", "favourites")
    }

    /** "I sold it": records the sale and clears the purchase price (stays a favourite). */
    fun sold(ticker: String, sellPrice: Double) {
        synchronized(this) {
            val t = trades.firstOrNull { it.ticker == ticker } ?: return
            trades.remove(t)
            closed += ClosedTrade(t.ticker, t.buyPrice, sellPrice, t.shares, t.boughtAt, System.currentTimeMillis())
            favourites.firstOrNull { it.ticker == ticker }?.purchasePrice = 0.0
        }
        changed("trades", "closed", "favourites")
    }

    /** Stop watching a trade without recording a sale. */
    fun removeTrade(ticker: String) {
        synchronized(this) {
            trades.removeAll { it.ticker == ticker }
            favourites.firstOrNull { it.ticker == ticker }?.purchasePrice = 0.0
        }
        changed("trades", "favourites")
    }

    fun saveFavourite(f: Favourite, oldTicker: String? = null) {
        synchronized(this) {
            val i = favourites.indexOfFirst { it.ticker == (oldTicker ?: f.ticker) }
            if (i >= 0) favourites[i] = f else favourites += f
        }
        changed("favourites")
    }

    fun removeFavourite(ticker: String) {
        synchronized(this) { favourites.removeAll { it.ticker == ticker }; trades.removeAll { it.ticker == ticker } }
        changed("favourites", "trades")
    }

    fun deleteClosed(c: ClosedTrade) { synchronized(this) { closed.remove(c) }; changed("closed") }

    // ------------------------------------------------------------ from the monitor
    fun updateTrades(updated: List<Trade>) {
        synchronized(this) {
            for (u in updated) {
                val i = trades.indexOfFirst { it.ticker == u.ticker && it.buyPrice == u.buyPrice }
                if (i >= 0) trades[i] = u.copy(shares = trades[i].shares, stop = trades[i].stop, target = trades[i].target)
            }
        }
        changed("trades")
    }

    fun updateFavourite(ticker: String, price: Double, changePct: Double) {
        synchronized(this) {
            favourites.filter { it.ticker == ticker }.forEach {
                it.price = price; it.changePct = changePct; it.updated = System.currentTimeMillis()
            }
        }
    }

    fun favouritesSaved() = changed("favourites")

    fun setHits(h: List<Hit>) { synchronized(this) { hits = h }; changed("hits") }

    fun addAlert(a: AlertEntry) {
        synchronized(this) {
            alerts.add(0, a)
            while (alerts.size > 300) alerts.removeAt(alerts.size - 1)
        }
        changed("alerts")
    }

    fun clearAlerts() { synchronized(this) { alerts.clear() }; changed("alerts") }

    fun addNews(items: List<NewsItem>) {
        synchronized(this) {
            news.addAll(0, items)
            val cutoff = System.currentTimeMillis() - 2 * 86400_000L
            news.removeAll { it.time < cutoff }
            news.sortWith(compareByDescending<NewsItem> { it.time })
            while (news.size > 200) news.removeAt(news.size - 1)
        }
        changed("news")
    }

    // ------------------------------------------------------------ files
    private fun read(name: String): String? = runCatching { File(dir, name).takeIf { it.exists() }?.readText() }.getOrNull()

    private fun write(name: String, text: String) {
        val tmp = File(dir, "$name.tmp")
        tmp.writeText(text)
        tmp.renameTo(File(dir, name))
    }

    private inline fun JSONArray.forEachObj(f: (JSONObject) -> Unit) { for (i in 0 until length()) f(getJSONObject(i)) }
    private inline fun <T> JSONArray.mapObj(f: (JSONObject) -> T): List<T> = (0 until length()).map { f(getJSONObject(it)) }
}
