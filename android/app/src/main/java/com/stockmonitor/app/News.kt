package com.stockmonitor.app

import org.w3c.dom.Element
import java.io.ByteArrayInputStream
import java.time.OffsetDateTime
import java.time.ZonedDateTime
import java.time.format.DateTimeFormatter
import javax.xml.parsers.DocumentBuilderFactory

/** Market news from RSS feeds, rated 0-5 with the same keyword rules as the Windows app. */
object News {
    val FEEDS = linkedMapOf(
        "CNBC Top News" to "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
        "CNBC Markets" to "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
        "MarketWatch Top Stories" to "https://feeds.content.dowjones.io/public/rss/mw_topstories",
        "MarketWatch Breaking" to "https://feeds.content.dowjones.io/public/rss/mw_bulletins",
        "Yahoo Finance" to "https://finance.yahoo.com/news/rssindex",
        "Federal Reserve" to "https://www.federalreserve.gov/feeds/press_all.xml",
        "BBC Business" to "https://feeds.bbci.co.uk/news/business/rss.xml",
        "Guardian Business" to "https://www.theguardian.com/uk/business/rss",
        "Bank of England" to "https://www.bankofengland.co.uk/rss/news",
        "Yahoo UK Finance" to "https://uk.finance.yahoo.com/news/rssindex",
    )

    private val MACRO = mapOf(
        "\\bfed\\b|federal reserve|fomc|powell|rate (cut|hike)|interest rates?" to 3,
        "\\bcpi\\b|inflation|\\bpce\\b|jobs report|payrolls|unemployment rate|\\bgdp\\b|recession" to 3,
        "tariff|trade war|sanction|export ban|government shutdown|debt ceiling" to 3,
        "\\bwar\\b|invasion|missile|attack|ceasefire|opec|oil prices?" to 2,
        "treasury yields?|bond yields?|dollar (surges|slumps|falls|rises)" to 2,
        "futures (jump|rise|rally|fall|slide|drop|tumble|sink)|stocks? futures|pre-?market" to 2,
        "bank of england|\\bboe\\b|gilts?\\b|sterling|the pound|ftse|chancellor|budget|reeves" to 2,
        "china|bank of japan|ecb" to 1,
    )
    private val COMPANY = mapOf(
        "earnings|quarterly results|revenue|profit (warning|jumps|falls)|guidance|outlook" to 2,
        "beats? (estimates|expectations)|miss(es|ed)? (estimates|expectations)" to 3,
        "upgrade[sd]?|downgrade[sd]?|price target" to 2,
        "acqui(re|res|sition)|merger|takeover|buyout|to buy .* for \\$" to 3,
        "fda (approval|approves|rejects)|clinical trial|phase [123]" to 3,
        "bankrupt|chapter 11|delist|sec (probe|investigation|charges)|fraud|recall|lawsuit" to 3,
        "stock split|buyback|share repurchase|dividend (hike|cut)|layoffs?|ceo (resigns|steps down|out)" to 2,
        "surges?|soars?|plunges?|plummets?|skyrockets?|tanks?|jumps? \\d+%|falls? \\d+%" to 2,
    )
    private val rules = (MACRO + COMPANY).map { (k, v) -> Regex(k) to v }

    fun score(title: String, watch: Set<String>): Pair<Int, List<String>> {
        val t = title.lowercase()
        var s = rules.sumOf { (r, w) -> if (r.containsMatchIn(t)) w else 0 }
        val mentioned = watch.filter { sym ->
            val base = sym.substringBefore(".")
            base.length > 1 && Regex("(?<![A-Za-z])\\$?${Regex.escape(base)}(?![A-Za-z])").containsMatchIn(title)
        }
        if (mentioned.isNotEmpty()) s += 2
        return minOf(5, (s + 1) / 2) to mentioned.sorted()
    }

    private fun parseTime(s: String): Long? {
        val x = s.trim()
        return runCatching { ZonedDateTime.parse(x, DateTimeFormatter.RFC_1123_DATE_TIME).toInstant().toEpochMilli() }.getOrNull()
            ?: runCatching { OffsetDateTime.parse(x).toInstant().toEpochMilli() }.getOrNull()
    }

    private fun Element.text(tag: String): String =
        getElementsByTagName(tag).let { if (it.length > 0) it.item(0).textContent ?: "" else "" }

    fun read(source: String, url: String): List<NewsItem> {
        val (code, body) = Yahoo.get(url)
        if (code != 200) return emptyList()
        val f = DocumentBuilderFactory.newInstance()
        runCatching { f.setFeature("http://apache.org/xml/features/disallow-doctype-decl", true) }
        val doc = f.newDocumentBuilder().parse(ByteArrayInputStream(body.toByteArray()))
        val nodes = doc.getElementsByTagName("item").let { if (it.length > 0) it else doc.getElementsByTagName("entry") }
        val out = mutableListOf<NewsItem>()
        for (i in 0 until minOf(nodes.length, 60)) {
            val e = nodes.item(i) as? Element ?: continue
            val title = e.text("title").replace(Regex("\\s+"), " ").trim()
            if (title.isEmpty()) continue
            var link = e.text("link").trim()
            if (link.isEmpty()) link = (e.getElementsByTagName("link").item(0) as? Element)?.getAttribute("href") ?: ""
            val time = parseTime(e.text("pubDate")) ?: parseTime(e.text("published")) ?: parseTime(e.text("updated"))
                ?: System.currentTimeMillis()
            out += NewsItem(time, source, title, link.ifEmpty { title }, 0, emptyList())
        }
        return out
    }

    /** New headlines (not seen before, under 18 hours old), rated, highest impact first. */
    fun fetchNew(seen: MutableMap<String, Long>, watch: Set<String>): List<NewsItem> {
        val feeds = LinkedHashMap(FEEDS)
        if (watch.isNotEmpty())
            feeds["Yahoo: your stocks"] = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=${watch.sorted().take(40).joinToString(",")}&region=US&lang=en-US"
        val cutoff = System.currentTimeMillis() - 18 * 3600_000L
        val fresh = mutableListOf<NewsItem>()
        for ((src, url) in feeds) {
            val items = runCatching { read(src, url) }.getOrDefault(emptyList())
            for (it in items) {
                if (seen.containsKey(it.link)) continue
                seen[it.link] = it.time
                if (it.time < cutoff) continue
                fresh += it
            }
        }
        val old = System.currentTimeMillis() - 3 * 86400_000L
        seen.entries.removeIf { it.value < old }
        return fresh.distinctBy { it.title.lowercase().replace(Regex("\\W+"), "").take(80) }
            .map { val (imp, tk) = score(it.title, watch); it.copy(impact = imp, tickers = tk) }
            .sortedWith(compareByDescending<NewsItem> { it.impact }.thenByDescending { it.time })
    }
}
