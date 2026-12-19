package com.stockmonitor.app

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

private val UP_C = Color(0xFF2E7D32)
private val DOWN_C = Color(0xFFC62828)

/** 13F / OpenFIGI style (BRK/B, BF.B) to Yahoo style (BRK-B). */
fun yahooSymbol(t: String): String = t.trim().uppercase().let { if (it.endsWith(".L")) it else it.replace('/', '-').replace('.', '-') }

fun bigMoney(v: Double): String = if (v >= 1e9) "$" + String.format("%,.1f", v / 1e9) + "bn" else "$" + String.format("%,.0f", v / 1e6) + "m"

@Composable
fun FundsTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val status by Repo.fundsStatus.collectAsState()
    LaunchedEffect(Unit) { withContext(Dispatchers.IO) { Repo.loadFunds() } }
    var view by rememberSaveable { mutableStateOf("bought") }
    var fund by rememberSaveable { mutableStateOf<String?>(null) }
    var pick by remember { mutableStateOf<Pair<String, String>?>(null) }   // (ticker, company)
    val tickers = Repo.cusipTickers
    fun tk(cusip: String) = tickers[cusip] ?: ""

    Column(Modifier.fillMaxSize()) {
        Row(Modifier.horizontalScroll(rememberScrollState()).padding(horizontal = 8.dp)) {
            listOf("bought" to "Most bought", "sold" to "Most sold", "ark" to "ARK daily trades", "port" to "Fund portfolios").forEach { (k, l) ->
                FilterChip(selected = view == k, onClick = { view = k; fund = null }, label = { Text(l) }, modifier = Modifier.padding(end = 6.dp))
            }
        }
        Row(Modifier.padding(horizontal = 12.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(status.ifEmpty { if (Repo.funds.isEmpty()) "Fund data downloads once a day." else "" },
                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.weight(1f))
            TextButton(onClick = { MonitorService.start(ctx, fundsNow = true); Repo.fundsStatus.value = "Update starts within a minute..." }) { Text("Update now") }
        }
        if (!Repo.settings.fundsOn) { Empty("Hedge funds are switched off in Settings."); return@Column }
        val funds = Repo.funds
        LazyColumn(Modifier.fillMaxSize()) {
            when (view) {
                "bought", "sold" -> {
                    val rows = if (view == "bought") Funds.consensus(funds, tickers) else Funds.consensusSells(funds, tickers)
                    item {
                        Text(if (view == "bought") "Stocks the most tracked funds opened or added to in their latest quarterly 13F filing."
                            else "Stocks the most tracked funds sold out of or cut back in their latest 13F. Value sold is estimated from the change in shares.",
                            fontSize = 13.sp, modifier = Modifier.padding(12.dp))
                    }
                    if (rows.isEmpty()) item { Empty(if (funds.isEmpty()) "No fund data yet. It downloads in the background (Wi-Fi only unless you change it in Settings)." else "Nothing to show.") }
                    items(rows, key = { it.cusip }) { c ->
                        Column(Modifier.fillMaxWidth().clickable { pick = c.ticker to c.name }.padding(horizontal = 16.dp, vertical = 8.dp)) {
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                Text(c.ticker.ifEmpty { "?" }, fontWeight = FontWeight.Bold, modifier = Modifier.width(72.dp))
                                Text(c.name, modifier = Modifier.weight(1f), maxLines = 1, fontSize = 14.sp)
                                Text("${c.who.size} funds", color = if (view == "bought") UP_C else DOWN_C, fontWeight = FontWeight.Bold, fontSize = 14.sp)
                            }
                            Text((if (view == "bought") "Value " else "Value sold ~") + bigMoney(c.value) +
                                (if (c.soldOut > 0) " · ${c.soldOut} sold out" else "") + " · " + c.who.joinToString(", "),
                                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        }
                        HorizontalDivider()
                    }
                }
                "ark" -> {
                    val ark = Repo.ark
                    item {
                        Text("ARK publishes its ETF holdings every trading day; these are the changes from one day to the next.",
                            fontSize = 13.sp, modifier = Modifier.padding(12.dp))
                    }
                    if (ark.isEmpty()) item { Empty(if (Repo.settings.arkOn) "No ARK data yet." else "ARK daily trades are switched off in Settings.") }
                    ark.values.forEach { r ->
                        item(key = "h" + r.etf) {
                            Text("${r.etf}: " + if (r.prevDate != null) "${r.prevDate} → ${r.date}, ${r.trades.size} changes" else "trades appear after two days of holdings are collected",
                                fontWeight = FontWeight.Bold, modifier = Modifier.padding(start = 16.dp, top = 12.dp, bottom = 4.dp))
                        }
                        items(r.trades, key = { r.etf + it.ticker + it.name }) { t ->
                            Row(Modifier.fillMaxWidth().clickable { pick = t.ticker to t.name }.padding(horizontal = 16.dp, vertical = 6.dp),
                                verticalAlignment = Alignment.CenterVertically) {
                                Text(t.ticker, fontWeight = FontWeight.Bold, modifier = Modifier.width(72.dp))
                                Column(Modifier.weight(1f)) {
                                    Text(t.name, fontSize = 14.sp, maxLines = 1)
                                    Text(String.format("%+,.0f shares", t.sharesChange) + (t.changePct?.let { " (" + it.pct() + ")" } ?: "") +
                                        " · weight now " + t.weight.f2() + "%", fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                                }
                                Text(t.action, color = if ("BUY" in t.action) UP_C else DOWN_C, fontWeight = FontWeight.Bold, fontSize = 13.sp)
                            }
                        }
                    }
                }
                else -> {
                    val f = funds.firstOrNull { it.name == fund }
                    if (f == null) {
                        item {
                            Text("How big each fund is and how its money is split between companies, from its latest quarterly 13F (US-listed shares only). Tap a fund.",
                                fontSize = 13.sp, modifier = Modifier.padding(12.dp))
                        }
                        if (funds.isEmpty()) item { Empty("No fund data yet.") }
                        items(funds.sortedByDescending { it.totalValue }, key = { it.name }) { x ->
                            val top10 = x.holdings.take(10).sumOf { it.weight }
                            val big = x.holdings.firstOrNull()
                            Column(Modifier.fillMaxWidth().clickable { fund = x.name }.padding(horizontal = 16.dp, vertical = 8.dp)) {
                                Row {
                                    Text(x.name, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                                    Text(bigMoney(x.totalValue), fontWeight = FontWeight.Bold)
                                }
                                Text("${x.positions} stocks · top 10 = ${top10.f0()}% · biggest ${big?.let { tk(it.cusip).ifEmpty { it.name } } ?: "-"} · ${x.quarter}",
                                    fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                            HorizontalDivider()
                        }
                    } else {
                        item { FundDetailHeader(f, onBack = { fund = null }) }
                        item {
                            Row(Modifier.padding(horizontal = 8.dp)) {
                                listOf("All", "New & added", "Reduced & sold").forEach { k ->
                                    FilterChip(selected = filter.value == k, onClick = { filter.value = k }, label = { Text(k) }, modifier = Modifier.padding(end = 6.dp))
                                }
                            }
                        }
                        val rows = when (filter.value) {
                            "New & added" -> f.holdings.filter { it.action == "NEW" || it.action == "ADDED" }.sortedByDescending { it.value }
                            "Reduced & sold" -> f.holdings.filter { it.action == "REDUCED" }.sortedByDescending { it.value } +
                                f.sold.sortedByDescending { it.prevValue }
                            else -> f.holdings
                        }.take(300)
                        val biggest = (f.holdings.maxOfOrNull { it.weight } ?: 1.0).coerceAtLeast(0.01)
                        items(rows, key = { it.cusip + it.action }) { h -> HoldingRow(h, tk(h.cusip), biggest) { pick = tk(h.cusip) to h.name } }
                        if (filter.value == "All" && f.holdings.size > 300) item {
                            Text("${f.holdings.size - 300} smaller holdings, ${f.holdings.drop(300).sumOf { it.weight }.f2()}% of the fund",
                                fontSize = 12.sp, modifier = Modifier.padding(16.dp))
                        }
                    }
                }
            }
            item {
                Text("13F filings show US-listed long positions only and are filed up to 45 days after each quarter ends, so they show what funds held, not what they're doing today. Not financial advice.",
                    fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.padding(12.dp))
            }
        }
    }
    pick?.let { (t, name) -> StockMenu(t, name) { pick = null } }
}

private val filter = mutableStateOf("All")

@Composable
fun FundDetailHeader(f: FundReport, onBack: () -> Unit) {
    val top10 = f.holdings.take(10).sumOf { it.weight }
    Column(Modifier.padding(12.dp)) {
        TextButton(onClick = onBack) { Text("‹ All funds") }
        Text(f.name, fontWeight = FontWeight.Bold, fontSize = 18.sp)
        Text("${bigMoney(f.totalValue)} in ${f.positions} US stocks (${f.quarter}, filed ${f.filed}). Its 10 biggest holdings make up ${top10.f0()}% of the money. Compared with the previous quarter's filing.",
            fontSize = 13.sp)
    }
}

@Composable
fun HoldingRow(h: Holding, ticker: String, biggest: Double, onClick: () -> Unit) {
    val change = when (h.action) {
        "NEW" -> "New this quarter"
        "ADDED", "REDUCED" -> h.changePct?.let { (if (h.action == "ADDED") "Added " else "Cut ") + Math.abs(it).f0() + "% of shares" } ?: h.action
        "SOLD OUT" -> "Sold out (was ${bigMoney(h.prevValue)})"
        else -> "No change"
    }
    val col = when (h.action) { "NEW", "ADDED" -> UP_C; "REDUCED", "SOLD OUT" -> DOWN_C; else -> MaterialTheme.colorScheme.onSurfaceVariant }
    Column(Modifier.fillMaxWidth().clickable(onClick = onClick).padding(horizontal = 16.dp, vertical = 6.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(ticker.ifEmpty { "?" }, fontWeight = FontWeight.Bold, modifier = Modifier.width(72.dp))
            Text(h.name, fontSize = 14.sp, maxLines = 1, modifier = Modifier.weight(1f))
            if (h.action != "SOLD OUT") Text(h.weight.f2() + "%", fontSize = 14.sp, fontWeight = FontWeight.SemiBold)
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            if (h.action != "SOLD OUT") {
                Box(Modifier.width((90 * (h.weight / biggest)).coerceIn(2.0, 90.0).dp).height(6.dp).background(MaterialTheme.colorScheme.primary))
                Spacer(Modifier.width(8.dp))
                Text(bigMoney(h.value) + " · ", fontSize = 12.sp)
            }
            Text(change, fontSize = 12.sp, color = col)
        }
    }
}

/** Tap on a fund row: open the chart or add the stock to favourites. */
@Composable
fun StockMenu(ticker: String, name: String, onDone: () -> Unit) {
    val ctx = LocalContext.current
    val sym = yahooSymbol(ticker)
    AlertDialog(
        onDismissRequest = onDone,
        title = { Text(if (ticker.isEmpty()) name else "$sym · $name") },
        text = { if (ticker.isEmpty()) Text("The ticker for this company hasn't been looked up yet. It usually appears after the next update.") },
        confirmButton = {
            if (ticker.isNotEmpty()) TextButton(onClick = {
                if (Repo.favourites().none { it.ticker == sym }) Repo.saveFavourite(Favourite(sym, notes = name))
                onDone()
            }) { Text("Add to favourites") }
        },
        dismissButton = {
            Row {
                if (ticker.isNotEmpty()) TextButton(onClick = { openQuote(ctx, sym); onDone() }) { Text("Open chart") }
                TextButton(onClick = onDone) { Text("Close") }
            }
        },
    )
}
