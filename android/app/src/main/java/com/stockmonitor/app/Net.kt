package com.stockmonitor.app

import org.json.JSONArray
import org.json.JSONObject
import java.net.CookieHandler
import java.net.CookieManager
import java.net.CookiePolicy
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.time.ZoneId
import java.util.concurrent.Executors
import java.util.concurrent.Future

/** Free Yahoo Finance data (the same source the Windows app uses through yfinance). */
object Yahoo {
    private const val UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36"
    private val pool = Executors.newFixedThreadPool(8)
    @Volatile private var crumb: String? = null

    init {
        if (CookieHandler.getDefault() == null) CookieHandler.setDefault(CookieManager(null, CookiePolicy.ACCEPT_ALL))
    }

    fun get(url: String, body: String? = null, timeoutMs: Int = 15000): Pair<Int, String> {
        val c = URL(url).openConnection() as HttpURLConnection
        c.connectTimeout = timeoutMs; c.readTimeout = timeoutMs
        c.setRequestProperty("User-Agent", UA)
        c.setRequestProperty("Accept", "*/*")
        if (body != null) {
            c.requestMethod = "POST"; c.doOutput = true
            c.setRequestProperty("Content-Type", "application/json")
            c.outputStream.use { it.write(body.toByteArray()) }
        }
        return try {
            val code = c.responseCode
            val text = (if (code < 400) c.inputStream else c.errorStream)?.bufferedReader()?.use { it.readText() } ?: ""
            code to text
        } finally { c.disconnect() }
    }

    private fun enc(s: String) = URLEncoder.encode(s, "UTF-8")

    /** Price bars for one ticker, e.g. interval "1m" range "2d", or "5m" / "5d". */
    fun bars(ticker: String, interval: String, range: String): Bars? {
        val (code, text) = get("https://query1.finance.yahoo.com/v8/finance/chart/${enc(ticker)}?interval=$interval&range=$range&includePrePost=false")
        if (code != 200) return null
        val res = JSONObject(text).optJSONObject("chart")?.optJSONArray("result")?.optJSONObject(0) ?: return null
        val meta = res.optJSONObject("meta") ?: JSONObject()
        val ts = res.optJSONArray("timestamp") ?: return null
        val q = res.optJSONObject("indicators")?.optJSONArray("quote")?.optJSONObject(0) ?: return null
        val o = q.optJSONArray("open"); val h = q.optJSONArray("high"); val l = q.optJSONArray("low")
        val c = q.optJSONArray("close"); val v = q.optJSONArray("volume")
        if (o == null || h == null || l == null || c == null) return null
        val keep = (0 until ts.length()).filter { !c.isNull(it) && !h.isNull(it) && !l.isNull(it) && !o.isNull(it) }
        if (keep.isEmpty()) return null
        val zone = runCatching { ZoneId.of(meta.optString("exchangeTimezoneName")) }.getOrDefault(ZoneId.of("America/New_York"))
        val prev = meta.optDouble("chartPreviousClose").takeIf { !it.isNaN() }
            ?: meta.optDouble("previousClose").takeIf { !it.isNaN() }
        return Bars(
            LongArray(keep.size) { ts.getLong(keep[it]) },
            DoubleArray(keep.size) { o.getDouble(keep[it]) },
            DoubleArray(keep.size) { h.getDouble(keep[it]) },
            DoubleArray(keep.size) { l.getDouble(keep[it]) },
            DoubleArray(keep.size) { c.getDouble(keep[it]) },
            DoubleArray(keep.size) { if (v == null || v.isNull(keep[it])) 0.0 else v.getDouble(keep[it]) },
            zone, prev,
        )
    }

    /** Bars for many tickers at once (8 at a time). Tickers with no data are left out. */
    fun barsMany(tickers: List<String>, interval: String, range: String): Map<String, Bars> {
        val jobs: List<Pair<String, Future<Bars?>>> = tickers.map { t -> t to pool.submit<Bars?> { runCatching { bars(t, interval, range) }.getOrNull() } }
        return jobs.mapNotNull { (t, f) -> runCatching { f.get() }.getOrNull()?.let { t to it } }.toMap()
    }

    /** Latest price and % change on the day (no sign-in needed). */
    fun quote(ticker: String): Pair<Double, Double>? {
        val (code, text) = get("https://query1.finance.yahoo.com/v8/finance/chart/${enc(ticker)}?interval=1d&range=5d")
        if (code != 200) return null
        val meta = JSONObject(text).optJSONObject("chart")?.optJSONArray("result")?.optJSONObject(0)?.optJSONObject("meta") ?: return null
        val price = meta.optDouble("regularMarketPrice").takeIf { !it.isNaN() } ?: return null
        val res = JSONObject(text).getJSONObject("chart").getJSONArray("result").getJSONObject(0)
        // previous day's close: second-last daily close if today is in the data, else the last
        val closes = res.optJSONObject("indicators")?.optJSONArray("quote")?.optJSONObject(0)?.optJSONArray("close")
        val list = (0 until (closes?.length() ?: 0)).filter { !closes!!.isNull(it) }.map { closes!!.getDouble(it) }
        val prev = when {
            list.size >= 2 -> list[list.size - 2]
            else -> meta.optDouble("chartPreviousClose").takeIf { !it.isNaN() } ?: price
        }
        return price to (price / prev - 1) * 100
    }

    // -------------------------------------------------------------- live mover lists
    private fun ensureCrumb(): String? {
        crumb?.let { return it }
        runCatching { get("https://fc.yahoo.com", timeoutMs = 10000) }
        val (code, text) = runCatching { get("https://query1.finance.yahoo.com/v1/test/getcrumb") }.getOrDefault(0 to "")
        if (code == 200 && text.isNotBlank() && !text.contains("<")) crumb = text.trim()
        return crumb
    }

    private fun quotesFrom(text: String): JSONArray? =
        JSONObject(text).optJSONObject("finance")?.optJSONArray("result")?.optJSONObject(0)?.optJSONArray("quotes")

    /** Yahoo's ready-made lists, e.g. day_gainers, most_actives (US). */
    fun predefined(list: String, count: Int): List<JSONObject> {
        var (code, text) = get("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=$list&count=$count")
        if (code != 200) {
            val c = ensureCrumb() ?: return emptyList()
            val r = get("https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds=$list&count=$count&crumb=${enc(c)}")
            code = r.first; text = r.second
            if (code == 401 || code == 403) crumb = null
        }
        if (code != 200) return emptyList()
        val a = quotesFrom(text) ?: return emptyList()
        return (0 until a.length()).map { a.getJSONObject(it) }
    }

    /** Live top gainers and most active for an exchange such as LSE. Needs Yahoo's sign-in token. */
    fun exchangeMovers(exchange: String, minPrice: Double, minVolume: Double, count: Int): List<JSONObject> {
        val c = ensureCrumb() ?: return emptyList()
        fun op(o: String, vararg x: Any) = JSONObject().put("operator", o).put("operands", JSONArray(x.toList()))
        val base = listOf(op("eq", "exchange", exchange), op("gte", "intradayprice", minPrice), op("gt", "dayvolume", minVolume))
        val out = mutableListOf<JSONObject>()
        for ((extra, sort) in listOf(listOf(op("gt", "percentchange", 1)) to "percentchange", emptyList<JSONObject>() to "dayvolume")) {
            val body = JSONObject().put("offset", 0).put("size", count).put("sortField", sort).put("sortType", "DESC")
                .put("quoteType", "EQUITY").put("userId", "").put("userIdType", "guid")
                .put("query", JSONObject().put("operator", "and").put("operands", JSONArray(base + extra)))
            val (code, text) = runCatching { get("https://query1.finance.yahoo.com/v1/finance/screener?crumb=${enc(c)}", body.toString()) }.getOrDefault(0 to "")
            if (code == 401 || code == 403) crumb = null
            if (code != 200) continue
            val a = quotesFrom(text) ?: continue
            for (i in 0 until a.length()) out += a.getJSONObject(i)
        }
        return out
    }
}

/** Finds the newest Android release of Stock Monitor on GitHub. */
object Updates {
    const val REPO = "peterormrod-stack/stock-monitor"

    data class Info(val version: String, val apkUrl: String, val pageUrl: String, val notes: String)

    private fun key(v: String) = Regex("\\d+").findAll(v).map { it.value.toLong() }.toList()

    fun newer(a: String, b: String): Boolean {
        val x = key(a); val y = key(b)
        for (i in 0 until maxOf(x.size, y.size)) {
            val p = x.getOrElse(i) { 0 }; val q = y.getOrElse(i) { 0 }
            if (p != q) return p > q
        }
        return false
    }

    fun latest(): Info? {
        val (code, text) = Yahoo.get("https://api.github.com/repos/$REPO/releases?per_page=30")
        if (code != 200) return null
        val a = JSONArray(text)
        for (i in 0 until a.length()) {
            val r = a.getJSONObject(i)
            val tag = r.optString("tag_name")
            if (!tag.startsWith("android-v") || r.optBoolean("draft")) continue
            val assets = r.optJSONArray("assets") ?: continue
            val apk = (0 until assets.length()).map { assets.getJSONObject(it) }.firstOrNull { it.optString("name").endsWith(".apk") } ?: continue
            return Info(tag.removePrefix("android-v"), apk.optString("browser_download_url"), r.optString("html_url"), r.optString("body"))
        }
        return null
    }
}
