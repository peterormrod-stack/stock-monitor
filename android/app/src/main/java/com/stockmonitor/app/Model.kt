package com.stockmonitor.app

import org.json.JSONArray
import org.json.JSONObject
import java.time.DayOfWeek
import java.time.LocalTime
import java.time.ZoneId
import java.time.ZonedDateTime
import java.time.temporal.ChronoUnit

// ---------------------------------------------------------------- settings (same defaults as daytrader.yaml)
data class MomentumSettings(
    var minScore: Int = 4,
    var minDayGainPct: Double = 2.0,
    var rsiMin: Double = 55.0,
    var rsiMax: Double = 75.0,
    var relativeVolume: Double = 1.5,
    var emaFast: Int = 9,
    var emaSlow: Int = 20,
    var openingRangeMinutes: Int = 15,
    var heavySellVolumeX: Double = 3.0,
)

data class SellSettings(
    var takeProfitPct: Double = 3.0,
    var stopLossPct: Double = 1.5,
    var trailingStopPct: Double = 1.5,
    var trailActivatesPct: Double = 1.0,
    var exitBelowVwap: Boolean = true,
    var exitOnEmaCrossDown: Boolean = true,
    var alertOnHeavySelling: Boolean = true,
    var heavySellVolumeX: Double = 3.0,
    var closeBeforeEndMinutes: Int = 15,
)

data class MarketSettings(
    val name: String,
    var enabled: Boolean,
    val timezone: String,
    val open: String,
    val close: String,
    val suffix: String,
    val yahooLists: List<String>,       // Yahoo's ready-made mover lists (US)
    val screenExchange: String,         // live gainers + most active for this exchange (LSE)
    var alwaysScan: List<String>,
    var minPrice: Double,
    var minDayVolume: Double,
) {
    private val zone get() = ZoneId.of(timezone)
    private val openT get() = LocalTime.parse(open)
    private val closeT get() = LocalTime.parse(close)

    fun now(): ZonedDateTime = ZonedDateTime.now(zone)
    fun isOpen(): Boolean {
        val n = now()
        return n.dayOfWeek != DayOfWeek.SATURDAY && n.dayOfWeek != DayOfWeek.SUNDAY &&
            !n.toLocalTime().isBefore(openT) && n.toLocalTime().isBefore(closeT)
    }
    fun minutesToClose(): Double = ChronoUnit.SECONDS.between(now(), now().with(closeT)) / 60.0
    fun nextOpen(): ZonedDateTime {
        val n = now()
        var c = n.with(openT).truncatedTo(ChronoUnit.MINUTES)
        while (!c.isAfter(n) || c.dayOfWeek == DayOfWeek.SATURDAY || c.dayOfWeek == DayOfWeek.SUNDAY) c = c.plusDays(1)
        return c
    }
    fun minutesToOpen(): Double = if (isOpen()) 0.0 else ChronoUnit.SECONDS.between(now(), nextOpen()) / 60.0
    fun status(): String =
        if (isOpen()) "$name open, closes in ${minutesToClose().f0()} min"
        else "$name closed, opens " + nextOpen().withZoneSameInstant(ZoneId.systemDefault())
            .let { "%s %02d:%02d".format(it.dayOfWeek.name.take(3).lowercase().replaceFirstChar { c -> c.uppercase() }, it.hour, it.minute) }
}

fun defaultMarkets() = listOf(
    MarketSettings("US", true, "America/New_York", "09:30", "16:00", "",
        listOf("day_gainers", "most_actives"), "",
        listOf("AAPL", "MSFT", "NVDA", "TSLA", "AMD", "META", "AMZN"), 5.0, 1_000_000.0),
    MarketSettings("London", true, "Europe/London", "08:00", "16:30", ".L",
        emptyList(), "LSE",
        listOf("AZN.L", "SHEL.L", "HSBA.L", "BP.L", "RR.L", "BARC.L", "LLOY.L", "GLEN.L", "RIO.L", "BA.L", "VOD.L", "IAG.L"),
        20.0, 250_000.0),
)

data class Settings(
    var momentum: MomentumSettings = MomentumSettings(),
    var selling: SellSettings = SellSettings(),
    var markets: List<MarketSettings> = defaultMarkets(),
    var scannerOn: Boolean = true,
    var scanEveryMinutes: Int = 3,
    var stocksPerList: Int = 50,
    var realertAfterMinutes: Int = 60,
    var notifyMovers: Boolean = true,       // false = only sell alerts and warnings
    var newsOn: Boolean = true,
    var newsMinImpact: Int = 3,
    var newsAlertImpact: Int = 4,
    var fundsOn: Boolean = true,
    var arkOn: Boolean = true,
    var fundsWifiOnly: Boolean = true,       // big funds' filings can be tens of MB
    var secEmail: String = "",               // the SEC asks automated users for a contact email
    var fundsOff: MutableSet<String> = mutableSetOf(),   // funds switched off by name
)

fun marketFor(ticker: String, markets: List<MarketSettings>): MarketSettings =
    markets.firstOrNull { it.suffix.isNotEmpty() && ticker.uppercase().endsWith(it.suffix.uppercase()) }
        ?: markets.firstOrNull { it.suffix.isEmpty() } ?: markets[0]

/** London prices are in pence. */
fun unit(ticker: String) = if (ticker.uppercase().endsWith(".L")) "p" else "$"

// ---------------------------------------------------------------- trades and favourites
data class Trade(
    var ticker: String,
    var buyPrice: Double,
    var shares: Double = 0.0,
    var stop: Double = 0.0,
    var target: Double = 0.0,
    var boughtAt: Long = System.currentTimeMillis(),
    var peak: Double = 0.0,
    var lastPrice: Double = 0.0,
    var advice: String = "Watching",
    var flow: String = "",
    var alerted: MutableList<String> = mutableListOf(),
    var alertedDay: String = "",
)

data class ClosedTrade(val ticker: String, val buyPrice: Double, val sellPrice: Double, val shares: Double,
                       val boughtAt: Long, val soldAt: Long)

data class Favourite(var ticker: String, var purchasePrice: Double = 0.0, var notes: String = "",
                     var price: Double = 0.0, var changePct: Double = 0.0, var updated: Long = 0)

data class AlertEntry(val time: Long, val ticker: String, val text: String, val kind: String)

data class NewsItem(val time: Long, val source: String, val title: String, val link: String,
                    val impact: Int, val tickers: List<String>)

// ---------------------------------------------------------------- JSON
private fun JSONObject.d(k: String, def: Double) = optDouble(k, def).let { if (it.isNaN()) def else it }
private fun strings(a: JSONArray?) = (0 until (a?.length() ?: 0)).map { a!!.getString(it) }

fun Trade.toJson() = JSONObject().put("ticker", ticker).put("buyPrice", buyPrice).put("shares", shares)
    .put("stop", stop).put("target", target).put("boughtAt", boughtAt).put("peak", peak)
    .put("lastPrice", lastPrice).put("advice", advice).put("flow", flow)
    .put("alerted", JSONArray(alerted)).put("alertedDay", alertedDay)

fun tradeFrom(o: JSONObject) = Trade(o.getString("ticker"), o.d("buyPrice", 0.0), o.d("shares", 0.0),
    o.d("stop", 0.0), o.d("target", 0.0), o.optLong("boughtAt"), o.d("peak", 0.0), o.d("lastPrice", 0.0),
    o.optString("advice", "Watching"), o.optString("flow"), strings(o.optJSONArray("alerted")).toMutableList(),
    o.optString("alertedDay"))

fun ClosedTrade.toJson() = JSONObject().put("ticker", ticker).put("buyPrice", buyPrice).put("sellPrice", sellPrice)
    .put("shares", shares).put("boughtAt", boughtAt).put("soldAt", soldAt)

fun closedFrom(o: JSONObject) = ClosedTrade(o.getString("ticker"), o.d("buyPrice", 0.0), o.d("sellPrice", 0.0),
    o.d("shares", 0.0), o.optLong("boughtAt"), o.optLong("soldAt"))

fun Favourite.toJson() = JSONObject().put("ticker", ticker).put("purchasePrice", purchasePrice).put("notes", notes)
    .put("price", price).put("changePct", changePct).put("updated", updated)

fun favFrom(o: JSONObject) = Favourite(o.getString("ticker"), o.d("purchasePrice", 0.0), o.optString("notes"),
    o.d("price", 0.0), o.d("changePct", 0.0), o.optLong("updated"))

fun AlertEntry.toJson() = JSONObject().put("time", time).put("ticker", ticker).put("text", text).put("kind", kind)
fun alertFrom(o: JSONObject) = AlertEntry(o.optLong("time"), o.optString("ticker"), o.optString("text"), o.optString("kind"))

fun Hit.toJson() = JSONObject().put("ticker", ticker).put("price", price).put("dayPct", dayPct).put("score", score)
    .put("reasons", JSONArray(reasons)).put("flow", flow).put("time", time)
fun hitFrom(o: JSONObject) = Hit(o.getString("ticker"), o.d("price", 0.0), o.d("dayPct", 0.0), o.optInt("score"),
    strings(o.optJSONArray("reasons")), o.optString("flow"), o.optLong("time"))

fun NewsItem.toJson() = JSONObject().put("time", time).put("source", source).put("title", title).put("link", link)
    .put("impact", impact).put("tickers", JSONArray(tickers))
fun newsFrom(o: JSONObject) = NewsItem(o.optLong("time"), o.optString("source"), o.optString("title"),
    o.optString("link"), o.optInt("impact"), strings(o.optJSONArray("tickers")))

fun Settings.toJson(): JSONObject {
    val m = momentum; val s = selling
    return JSONObject()
        .put("momentum", JSONObject().put("minScore", m.minScore).put("minDayGainPct", m.minDayGainPct)
            .put("rsiMin", m.rsiMin).put("rsiMax", m.rsiMax).put("relativeVolume", m.relativeVolume)
            .put("emaFast", m.emaFast).put("emaSlow", m.emaSlow).put("openingRangeMinutes", m.openingRangeMinutes)
            .put("heavySellVolumeX", m.heavySellVolumeX))
        .put("selling", JSONObject().put("takeProfitPct", s.takeProfitPct).put("stopLossPct", s.stopLossPct)
            .put("trailingStopPct", s.trailingStopPct).put("trailActivatesPct", s.trailActivatesPct)
            .put("exitBelowVwap", s.exitBelowVwap).put("exitOnEmaCrossDown", s.exitOnEmaCrossDown)
            .put("alertOnHeavySelling", s.alertOnHeavySelling).put("heavySellVolumeX", s.heavySellVolumeX)
            .put("closeBeforeEndMinutes", s.closeBeforeEndMinutes))
        .put("markets", JSONObject().also { o ->
            markets.forEach { mk ->
                o.put(mk.name, JSONObject().put("enabled", mk.enabled).put("alwaysScan", JSONArray(mk.alwaysScan))
                    .put("minPrice", mk.minPrice).put("minDayVolume", mk.minDayVolume))
            }
        })
        .put("scannerOn", scannerOn).put("scanEveryMinutes", scanEveryMinutes).put("stocksPerList", stocksPerList)
        .put("realertAfterMinutes", realertAfterMinutes).put("notifyMovers", notifyMovers)
        .put("newsOn", newsOn).put("newsMinImpact", newsMinImpact).put("newsAlertImpact", newsAlertImpact)
        .put("fundsOn", fundsOn).put("arkOn", arkOn).put("fundsWifiOnly", fundsWifiOnly).put("secEmail", secEmail)
        .put("fundsOff", JSONArray(fundsOff.toList()))
}

/** Missing keys keep their defaults, so new settings appear after an update. */
fun settingsFrom(o: JSONObject): Settings {
    val st = Settings()
    o.optJSONObject("momentum")?.let { j ->
        val m = st.momentum
        m.minScore = j.optInt("minScore", m.minScore); m.minDayGainPct = j.d("minDayGainPct", m.minDayGainPct)
        m.rsiMin = j.d("rsiMin", m.rsiMin); m.rsiMax = j.d("rsiMax", m.rsiMax)
        m.relativeVolume = j.d("relativeVolume", m.relativeVolume); m.emaFast = j.optInt("emaFast", m.emaFast)
        m.emaSlow = j.optInt("emaSlow", m.emaSlow); m.openingRangeMinutes = j.optInt("openingRangeMinutes", m.openingRangeMinutes)
        m.heavySellVolumeX = j.d("heavySellVolumeX", m.heavySellVolumeX)
    }
    o.optJSONObject("selling")?.let { j ->
        val s = st.selling
        s.takeProfitPct = j.d("takeProfitPct", s.takeProfitPct); s.stopLossPct = j.d("stopLossPct", s.stopLossPct)
        s.trailingStopPct = j.d("trailingStopPct", s.trailingStopPct)
        s.trailActivatesPct = j.d("trailActivatesPct", s.trailActivatesPct)
        s.exitBelowVwap = j.optBoolean("exitBelowVwap", s.exitBelowVwap)
        s.exitOnEmaCrossDown = j.optBoolean("exitOnEmaCrossDown", s.exitOnEmaCrossDown)
        s.alertOnHeavySelling = j.optBoolean("alertOnHeavySelling", s.alertOnHeavySelling)
        s.heavySellVolumeX = j.d("heavySellVolumeX", s.heavySellVolumeX)
        s.closeBeforeEndMinutes = j.optInt("closeBeforeEndMinutes", s.closeBeforeEndMinutes)
    }
    o.optJSONObject("markets")?.let { j ->
        st.markets.forEach { mk ->
            j.optJSONObject(mk.name)?.let { x ->
                mk.enabled = x.optBoolean("enabled", mk.enabled)
                x.optJSONArray("alwaysScan")?.let { mk.alwaysScan = strings(it) }
                mk.minPrice = x.d("minPrice", mk.minPrice); mk.minDayVolume = x.d("minDayVolume", mk.minDayVolume)
            }
        }
    }
    st.scannerOn = o.optBoolean("scannerOn", st.scannerOn)
    st.scanEveryMinutes = o.optInt("scanEveryMinutes", st.scanEveryMinutes)
    st.stocksPerList = o.optInt("stocksPerList", st.stocksPerList)
    st.realertAfterMinutes = o.optInt("realertAfterMinutes", st.realertAfterMinutes)
    st.notifyMovers = o.optBoolean("notifyMovers", st.notifyMovers)
    st.newsOn = o.optBoolean("newsOn", st.newsOn)
    st.newsMinImpact = o.optInt("newsMinImpact", st.newsMinImpact)
    st.newsAlertImpact = o.optInt("newsAlertImpact", st.newsAlertImpact)
    st.fundsOn = o.optBoolean("fundsOn", st.fundsOn)
    st.arkOn = o.optBoolean("arkOn", st.arkOn)
    st.fundsWifiOnly = o.optBoolean("fundsWifiOnly", st.fundsWifiOnly)
    st.secEmail = o.optString("secEmail", st.secEmail)
    o.optJSONArray("fundsOff")?.let { st.fundsOff = strings(it).toMutableSet() }
    return st
}
