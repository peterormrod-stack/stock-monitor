package com.stockmonitor.app

import org.json.JSONArray
import org.json.JSONObject
import org.xmlpull.v1.XmlPullParser
import org.xmlpull.v1.XmlPullParserFactory
import java.io.File
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.URL
import java.time.LocalDate
import java.util.zip.GZIPInputStream

/**
 * Hedge fund tracker, ported from the Windows app's funds.py.
 *
 * Quarterly holdings of big funds from their SEC 13F filings: top holdings and what they bought,
 * added to, cut or sold compared with the quarter before. 13Fs cover US-listed long positions
 * only and are filed up to 45 days after each quarter ends. ARK publishes its ETF holdings
 * every trading day, so ARK's latest buys and sells are worked out day to day.
 * Everything is cached in the app's folder so only new filings are downloaded.
 */
object Funds {
    val DEFAULT_FUNDS = linkedMapOf(
        "Berkshire Hathaway (Buffett)" to "0001067983",
        "ARK Investment Management" to "0001697748",
        "Renaissance Technologies" to "0001037389",
        "BlackRock" to "0001364742",
        "Bridgewater Associates" to "0001350694",
        "Citadel Advisors" to "0001423053",
        "Pershing Square (Ackman)" to "0001336528",
        "Scion Asset Management (Burry)" to "0001649339",
        "Duquesne Family Office (Druckenmiller)" to "0001536411",
        "Appaloosa (Tepper)" to "0001656456",
        "Tiger Global" to "0001167483",
        "Soros Fund Management" to "0001029160",
        "Two Sigma Investments" to "0001179392",
        "D. E. Shaw" to "0001009207",
        "Coatue Management" to "0001135730",
        "Viking Global" to "0001103804",
        "Third Point (Loeb)" to "0001040273",
        "Baupost Group (Klarman)" to "0001061768",
        "Millennium Management" to "0001273087",
        "Point72 (Cohen)" to "0001603466",
        "Elliott Investment Management" to "0001791786",
        "Lone Pine Capital" to "0001061165",
        "Greenlight / DME Capital (Einhorn)" to "0001489933",
        "Icahn (Carl Icahn)" to "0000921669",
        "ValueAct" to "0001418814",
        "Jana Partners" to "0001998597",
        "Fundsmith (Terry Smith)" to "0001569205",
        "Marshall Wace" to "0001318757",
    )

    val ARK_ETFS = linkedMapOf(
        "ARKK" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_INNOVATION_ETF_ARKK_HOLDINGS.csv",
        "ARKW" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_NEXT_GENERATION_INTERNET_ETF_ARKW_HOLDINGS.csv",
        "ARKG" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_GENOMIC_REVOLUTION_ETF_ARKG_HOLDINGS.csv",
        "ARKQ" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_AUTONOMOUS_TECH._&_ROBOTICS_ETF_ARKQ_HOLDINGS.csv",
        "ARKF" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_BLOCKCHAIN_&_FINTECH_INNOVATION_ETF_ARKF_HOLDINGS.csv",
        "ARKX" to "https://assets.ark-funds.com/fund-documents/funds-etf-csv/ARK_SPACE_EXPLORATION_&_INNOVATION_ETF_ARKX_HOLDINGS.csv",
    )

    private const val BROWSER_UA = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36"

    // ------------------------------------------------------------ SEC access
    /** Polite EDGAR client: declared User-Agent, at most ~5 requests a second (SEC allows 10). */
    class SEC(contact: String) {
        private val ua = "Stock Monitor personal app ${contact.ifBlank { "stockmonitor@example.com" }}"
        private var last = 0L

        fun <T> open(url: String, read: (InputStream) -> T): T {
            val wait = 200 - (System.currentTimeMillis() - last)
            if (wait > 0) Thread.sleep(wait)
            last = System.currentTimeMillis()
            val c = URL(url).openConnection() as HttpURLConnection
            c.connectTimeout = 30000; c.readTimeout = 60000
            c.setRequestProperty("User-Agent", ua)
            c.setRequestProperty("Accept-Encoding", "gzip")
            try {
                val code = c.responseCode
                if (code == 403) throw RuntimeException("SEC refused the request. Put your email in 'SEC contact email' in Settings.")
                if (code >= 400) throw RuntimeException("SEC answered $code")
                val raw = c.inputStream
                val s = if (c.contentEncoding.equals("gzip", true)) GZIPInputStream(raw) else raw
                return s.use(read)
            } finally { c.disconnect() }
        }

        fun json(url: String) = JSONObject(open(url) { it.bufferedReader().readText() })
    }

    data class Filing(val accession: String, val filed: String, val period: String)

    /** Latest original 13F-HR filings, newest first. */
    fun filings(sec: SEC, cik: String): List<Filing> {
        val rec = sec.json("https://data.sec.gov/submissions/CIK${cik.toLong().toString().padStart(10, '0')}.json")
            .getJSONObject("filings").getJSONObject("recent")
        val form = rec.getJSONArray("form"); val acc = rec.getJSONArray("accessionNumber")
        val filed = rec.getJSONArray("filingDate"); val period = rec.getJSONArray("reportDate")
        return (0 until form.length()).filter { form.getString(it) == "13F-HR" }
            .map { Filing(acc.getString(it), filed.getString(it), period.getString(it)) }
    }

    /** Holdings in one 13F filing's XML, combined per security (CUSIP), options left out. Streams, so big filings fit. */
    fun parseInfoTable(input: InputStream): List<Holding> {
        val p = XmlPullParserFactory.newInstance().apply { isNamespaceAware = true }.newPullParser()
        p.setInput(input, null)
        val agg = LinkedHashMap<String, Holding>()
        var inRow = false
        var tag = ""
        var cusip = ""; var name = ""; var putCall = ""; var value = 0.0; var shares = 0.0
        while (true) {
            when (p.next()) {
                XmlPullParser.END_DOCUMENT -> break
                XmlPullParser.START_TAG -> {
                    tag = p.name
                    if (tag == "infoTable") { inRow = true; cusip = ""; name = ""; putCall = ""; value = 0.0; shares = 0.0 }
                }
                XmlPullParser.TEXT -> if (inRow) {
                    val t = p.text.trim()
                    if (t.isNotEmpty()) when (tag) {
                        "nameOfIssuer" -> name = t
                        "cusip" -> cusip = t.uppercase()
                        "value" -> value = t.toDoubleOrNull() ?: 0.0
                        "sshPrnamt" -> shares = t.toDoubleOrNull() ?: 0.0
                        "putCall" -> putCall = t
                    }
                }
                XmlPullParser.END_TAG -> {
                    if (p.name == "infoTable") {
                        inRow = false
                        if (putCall.isEmpty() && cusip.isNotEmpty()) {
                            val h = agg.getOrPut(cusip) { Holding(cusip, name) }
                            h.value += value; h.shares += shares
                        }
                    }
                    tag = ""
                }
            }
        }
        return agg.values.toList()
    }

    private fun infoTable(sec: SEC, cik: String, accession: String): List<Holding> {
        val folder = "https://www.sec.gov/Archives/edgar/data/${cik.toLong()}/${accession.replace("-", "")}"
        val items = sec.json("$folder/index.json").getJSONObject("directory").getJSONArray("item")
        val xml = (0 until items.length()).map { items.getJSONObject(it).getString("name") }
            .firstOrNull { it.lowercase().endsWith(".xml") && "primary_doc" !in it.lowercase() } ?: return emptyList()
        return sec.open("$folder/$xml") { parseInfoTable(it) }
    }

    fun quarter(period: String): String {
        val d = LocalDate.parse(period)
        return "Q${(d.monthValue - 1) / 3 + 1} ${d.year}"
    }

    /** Compare this quarter's holdings with the last; returns the report. */
    fun compare(name: String, cik: String, latest: Filing, prevPeriod: String?, cur: List<Holding>, prev: List<Holding>): FundReport {
        if (latest.period < "2022-12-31") cur.forEach { it.value *= 1000 }   // old filings were in $ thousands
        val total = cur.sumOf { it.value }.takeIf { it > 0 } ?: 1.0
        val before = prev.associateBy { it.cusip }.toMutableMap()
        for (h in cur) {
            val p = before.remove(h.cusip)
            h.weight = h.value / total * 100
            if (p == null) { h.action = "NEW"; h.changePct = null }
            else {
                val ch = if (p.shares > 0) (h.shares / p.shares - 1) * 100 else 0.0
                h.changePct = ch
                h.action = if (ch > 1) "ADDED" else if (ch < -1) "REDUCED" else "No change"
            }
        }
        val sold = before.values.map { Holding(it.cusip, it.name, action = "SOLD OUT", changePct = -100.0, prevValue = it.value) }
        return FundReport(name, cik, latest.accession, latest.filed, latest.period, quarter(latest.period), prevPeriod,
            total, cur.size, cur.sortedByDescending { it.value }, sold, LocalDate.now().toString())
    }

    /** Download the latest two 13Fs (unless cached) and work out what changed. */
    fun refreshFund(sec: SEC, dir: File, name: String, cik: String): FundReport? {
        val path = File(dir, "${cik.toLong()}.json")
        val cached = runCatching { fundFrom(JSONObject(path.readText())) }.getOrNull()
        val today = LocalDate.now().toString()
        if (cached != null && cached.checked == today) return cached.copy(name = name)
        val fs = filings(sec, cik)
        if (fs.isEmpty()) return null
        val latest = fs[0]
        if (cached != null && cached.accession == latest.accession) {
            val c = cached.copy(name = name, checked = today)
            path.writeText(c.toJson().toString())
            return c
        }
        val cur = infoTable(sec, cik, latest.accession)
        val prev = if (fs.size > 1) infoTable(sec, cik, fs[1].accession) else emptyList()
        val r = compare(name, cik, latest, fs.getOrNull(1)?.period, cur, prev)
        path.writeText(r.toJson().toString())
        return r
    }

    fun cached(dir: File, cik: String): FundReport? =
        runCatching { fundFrom(JSONObject(File(dir, "${cik.toLong()}.json").readText())) }.getOrNull()

    // ------------------------------------------------------------ CUSIP -> ticker (OpenFIGI, cached forever)
    fun loadTickers(dir: File): MutableMap<String, String> =
        runCatching { JSONObject(File(dir, "cusip_tickers.json").readText()).let { o -> o.keys().asSequence().associateWith { o.getString(it) }.toMutableMap() } }
            .getOrDefault(mutableMapOf())

    private fun saveTickers(dir: File, m: Map<String, String>) {
        val tmp = File(dir, "cusip_tickers.tmp"); tmp.writeText(JSONObject(m).toString()); tmp.renameTo(File(dir, "cusip_tickers.json"))
    }

    fun mapTickers(dir: File, cusips: List<String>, budgetMs: Long, progress: (Int, Int) -> Unit = { _, _ -> }): Map<String, String> {
        val known = loadTickers(dir)
        val todo = cusips.distinct().filter { it.isNotEmpty() && it !in known }
        val start = System.currentTimeMillis()
        var i = 0
        while (i < todo.size) {
            if (System.currentTimeMillis() - start > budgetMs) break
            val batch = todo.subList(i, minOf(i + 10, todo.size))
            val body = JSONArray(batch.map { JSONObject().put("idType", "ID_CUSIP").put("idValue", it).put("exchCode", "US") }).toString()
            val (code, text) = runCatching { Yahoo.get("https://api.openfigi.com/v3/mapping", body, 30000) }.getOrDefault(0 to "")
            if (code == 429) { Thread.sleep(15000); continue }
            if (code != 200) break
            val res = JSONArray(text)
            for ((k, c) in batch.withIndex()) {
                val data = res.optJSONObject(k)?.optJSONArray("data")
                known[c] = if (data != null && data.length() > 0) data.getJSONObject(0).optString("ticker") else ""
            }
            saveTickers(dir, known)
            i += batch.size
            if ((i / 10) % 6 == 0) progress(i, todo.size)
            Thread.sleep(2600)                      // stay under 25 requests a minute
        }
        return known
    }

    fun interestingCusips(f: FundReport, top: Int = 40): List<String> {
        val h = f.holdings
        return (h.take(top) +
            h.filter { it.action == "NEW" || it.action == "ADDED" }.sortedByDescending { it.value }.take(25) +
            h.filter { it.action == "REDUCED" }.sortedByDescending { it.value }.take(15) +
            f.sold.sortedByDescending { it.prevValue }.take(15)).map { it.cusip }
    }

    // ------------------------------------------------------------ ARK daily
    private fun num(s: String?): Double = (s ?: "").replace(Regex("[^0-9.\\-]"), "").toDoubleOrNull() ?: 0.0

    /** Split one CSV line, allowing quoted fields with commas. */
    fun csvLine(line: String): List<String> {
        val out = mutableListOf<String>(); val sb = StringBuilder(); var q = false; var i = 0
        while (i < line.length) {
            val ch = line[i]
            when {
                ch == '"' && q && i + 1 < line.length && line[i + 1] == '"' -> { sb.append('"'); i++ }
                ch == '"' -> q = !q
                ch == ',' && !q -> { out += sb.toString(); sb.clear() }
                else -> sb.append(ch)
            }
            i++
        }
        out += sb.toString()
        return out
    }

    /** One ETF's holdings CSV to {key: ArkRow}; returns (date, rows). */
    fun parseArk(csv: String): Pair<String, Map<String, ArkRow>>? {
        val lines = csv.removePrefix("\uFEFF").lines().filter { it.isNotBlank() }
        if (lines.isEmpty()) return null
        val head = csvLine(lines[0]).map { it.trim().lowercase() }
        fun col(prefix: String) = head.indexOfFirst { it.startsWith(prefix) }
        val cDate = col("date"); val cCo = col("company"); val cTk = col("ticker"); val cCu = col("cusip")
        val cSh = col("shares"); val cVal = col("market value"); val cW = col("weight")
        var day = ""
        val rows = LinkedHashMap<String, ArkRow>()
        for (l in lines.drop(1)) {
            val f = csvLine(l)
            fun g(i: Int) = if (i >= 0 && i < f.size) f[i].trim() else ""
            val co = g(cCo); val d = g(cDate)
            if (co.isEmpty() || d.isEmpty() || !d[0].isDigit()) continue
            if (day.isEmpty()) day = d
            val key = g(cTk).ifEmpty { g(cCu) }.ifEmpty { co }
            rows[key] = ArkRow(g(cTk), co, num(g(cSh)), num(g(cVal)), num(g(cW)))
        }
        return if (rows.isEmpty()) null else day to rows
    }

    private fun dayKey(d: String): String =
        if ('/' in d) d.split('/').let { (m, dd, y) -> "%s-%02d-%02d".format(y, m.toInt(), dd.toInt()) } else d

    fun arkTrades(etf: String, days: Map<String, Map<String, ArkRow>>): ArkReport {
        val keep = days.keys.sortedBy { dayKey(it) }.takeLast(2)
        val trades = mutableListOf<ArkTrade>()
        if (keep.size == 2) {
            val a = days.getValue(keep[0]); val b = days.getValue(keep[1])
            for (k in a.keys + b.keys) {
                val sa = a[k]?.shares ?: 0.0; val sb = b[k]?.shares ?: 0.0
                if (Math.abs(sb - sa) > 0.5) {
                    val x = b[k] ?: a.getValue(k)
                    val px = if (x.shares > 0) x.value / x.shares else 0.0
                    trades += ArkTrade(x.ticker, x.name,
                        if (sa == 0.0) "BUY (new)" else if (sb == 0.0) "SELL (all)" else if (sb > sa) "BUY" else "SELL",
                        sb - sa, if (sa > 0) (sb / sa - 1) * 100 else null, (sb - sa) * px, b[k]?.weight ?: 0.0)
                }
            }
            trades.sortByDescending { Math.abs(it.valueChange) }
        }
        return ArkReport(etf, keep.lastOrNull() ?: "", if (keep.size == 2) keep[0] else null, trades, keep.associateWith { days.getValue(it) })
    }

    fun refreshArk(dir: File): Map<String, ArkReport> {
        val out = LinkedHashMap<String, ArkReport>()
        for ((etf, url) in ARK_ETFS) {
            val path = File(dir, "ark_$etf.json")
            val hist = runCatching { arkFrom(JSONObject(path.readText())) }.getOrNull()
            val text = runCatching {
                val c = URL(url).openConnection() as HttpURLConnection
                c.setRequestProperty("User-Agent", BROWSER_UA); c.connectTimeout = 30000; c.readTimeout = 30000
                try { if (c.responseCode == 200) c.inputStream.bufferedReader().readText() else null } finally { c.disconnect() }
            }.getOrNull()
            val parsed = text?.let { parseArk(it) }
            if (parsed == null) { if (hist != null) out[etf] = hist; continue }
            val days = (hist?.days ?: emptyMap()).toMutableMap()
            days[parsed.first] = parsed.second
            val r = arkTrades(etf, days)
            out[etf] = r
            path.writeText(r.toJson().toString())
        }
        return out
    }

    fun cachedArk(dir: File): Map<String, ArkReport> =
        ARK_ETFS.keys.mapNotNull { etf -> runCatching { etf to arkFrom(JSONObject(File(dir, "ark_$etf.json").readText())) }.getOrNull() }.toMap()

    // ------------------------------------------------------------ summaries
    private fun short(name: String) = name.substringBefore(" (")

    /** Stocks the most tracked funds opened or added to last quarter. */
    fun consensus(funds: List<FundReport>, tickers: Map<String, String>, top: Int = 60): List<Consensus> {
        val agg = LinkedHashMap<String, Consensus>()
        for (f in funds) for (h in f.holdings) if (h.action == "NEW" || h.action == "ADDED") {
            val a = agg.getOrPut(h.cusip) { Consensus(h.cusip, h.name, tickers[h.cusip] ?: "") }
            a.who += short(f.name); a.value += h.value
        }
        return agg.values.sortedWith(compareByDescending<Consensus> { it.who.size }.thenByDescending { it.value }).take(top)
    }

    /** Stocks the most tracked funds sold out of or cut back, with an estimate of the value sold. */
    fun consensusSells(funds: List<FundReport>, tickers: Map<String, String>, top: Int = 60): List<Consensus> {
        val agg = LinkedHashMap<String, Consensus>()
        for (f in funds) {
            val who = short(f.name)
            for (h in f.holdings) {
                val ch = h.changePct ?: continue
                if (h.action != "REDUCED" || ch <= -100) continue
                val a = agg.getOrPut(h.cusip) { Consensus(h.cusip, h.name, tickers[h.cusip] ?: "") }
                a.who += "$who (${String.format("%+.0f", ch)}%)"
                a.value += h.value * (-ch / 100) / (1 + ch / 100)
            }
            for (h in f.sold) {
                val a = agg.getOrPut(h.cusip) { Consensus(h.cusip, h.name, tickers[h.cusip] ?: "") }
                a.who += "$who (sold all)"; a.soldOut++; a.value += h.prevValue
            }
        }
        return agg.values.sortedWith(compareByDescending<Consensus> { it.who.size }.thenByDescending { it.value }).take(top)
    }
}

// ---------------------------------------------------------------- data
data class Holding(
    val cusip: String, val name: String,
    var value: Double = 0.0, var shares: Double = 0.0, var weight: Double = 0.0,
    var action: String = "", var changePct: Double? = null, var prevValue: Double = 0.0,
)

data class FundReport(
    val name: String, val cik: String, val accession: String, val filed: String, val period: String,
    val quarter: String, val prevPeriod: String?, val totalValue: Double, val positions: Int,
    val holdings: List<Holding>, val sold: List<Holding>, val checked: String,
)

data class Consensus(val cusip: String, val name: String, val ticker: String,
                     val who: MutableList<String> = mutableListOf(), var value: Double = 0.0, var soldOut: Int = 0)

data class ArkRow(val ticker: String, val name: String, val shares: Double, val value: Double, val weight: Double)
data class ArkTrade(val ticker: String, val name: String, val action: String, val sharesChange: Double,
                    val changePct: Double?, val valueChange: Double, val weight: Double)
data class ArkReport(val etf: String, val date: String, val prevDate: String?, val trades: List<ArkTrade>,
                     val days: Map<String, Map<String, ArkRow>>)

private fun Holding.toJson() = JSONObject().put("c", cusip).put("n", name).put("v", value).put("s", shares)
    .put("w", weight).put("a", action).put("ch", changePct ?: JSONObject.NULL).put("pv", prevValue)
private fun holdingFrom(o: JSONObject) = Holding(o.getString("c"), o.optString("n"), o.optDouble("v", 0.0),
    o.optDouble("s", 0.0), o.optDouble("w", 0.0), o.optString("a"), if (o.isNull("ch")) null else o.optDouble("ch"),
    o.optDouble("pv", 0.0))

fun FundReport.toJson() = JSONObject().put("name", name).put("cik", cik).put("accession", accession).put("filed", filed)
    .put("period", period).put("quarter", quarter).put("prevPeriod", prevPeriod ?: JSONObject.NULL)
    .put("totalValue", totalValue).put("positions", positions)
    .put("holdings", JSONArray(holdings.map { it.toJson() })).put("sold", JSONArray(sold.map { it.toJson() }))
    .put("checked", checked)

fun fundFrom(o: JSONObject): FundReport {
    val h = o.getJSONArray("holdings"); val s = o.getJSONArray("sold")
    return FundReport(o.getString("name"), o.getString("cik"), o.getString("accession"), o.optString("filed"),
        o.optString("period"), o.optString("quarter"), if (o.isNull("prevPeriod")) null else o.optString("prevPeriod"),
        o.optDouble("totalValue", 0.0), o.optInt("positions"),
        (0 until h.length()).map { holdingFrom(h.getJSONObject(it)) }, (0 until s.length()).map { holdingFrom(s.getJSONObject(it)) },
        o.optString("checked"))
}

private fun ArkRow.toJson() = JSONObject().put("t", ticker).put("n", name).put("s", shares).put("v", value).put("w", weight)
private fun ArkTrade.toJson() = JSONObject().put("t", ticker).put("n", name).put("a", action).put("sc", sharesChange)
    .put("ch", changePct ?: JSONObject.NULL).put("vc", valueChange).put("w", weight)

fun ArkReport.toJson() = JSONObject().put("etf", etf).put("date", date).put("prevDate", prevDate ?: JSONObject.NULL)
    .put("trades", JSONArray(trades.map { it.toJson() }))
    .put("days", JSONObject().also { o -> days.forEach { (d, rows) -> o.put(d, JSONObject().also { r -> rows.forEach { (k, v) -> r.put(k, v.toJson()) } }) } })

fun arkFrom(o: JSONObject): ArkReport {
    val t = o.getJSONArray("trades"); val d = o.getJSONObject("days")
    return ArkReport(o.getString("etf"), o.optString("date"), if (o.isNull("prevDate")) null else o.optString("prevDate"),
        (0 until t.length()).map { t.getJSONObject(it).let { x ->
            ArkTrade(x.optString("t"), x.optString("n"), x.optString("a"), x.optDouble("sc", 0.0),
                if (x.isNull("ch")) null else x.optDouble("ch"), x.optDouble("vc", 0.0), x.optDouble("w", 0.0)) } },
        d.keys().asSequence().associateWith { day ->
            d.getJSONObject(day).let { r -> r.keys().asSequence().associateWith { k -> r.getJSONObject(k).let { x ->
                ArkRow(x.optString("t"), x.optString("n"), x.optDouble("s", 0.0), x.optDouble("v", 0.0), x.optDouble("w", 0.0)) } } }
        })
}
