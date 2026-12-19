package com.stockmonitor.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings as AndroidSettings
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.clickable
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Add
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private val UP = Color(0xFF2E7D32)
private val DOWN = Color(0xFFC62828)
private val TABS = listOf("My trades", "Moving up", "Favourites", "Alerts", "News", "Hedge funds", "Settings")

class MainActivity : ComponentActivity() {
    private val tab = mutableIntStateOf(0)

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Repo.init(this)
        MonitorService.channels(this)
        tab.intValue = intent?.getIntExtra("tab", 0) ?: 0
        enableEdgeToEdge()
        setContent {
            MaterialTheme(colorScheme = if (isSystemInDarkTheme()) darkColorScheme() else lightColorScheme()) {
                App(tab)
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        if (intent.hasExtra("tab")) tab.intValue = intent.getIntExtra("tab", 0)
    }
}

fun openQuote(ctx: Context, ticker: String) {
    runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse("https://finance.yahoo.com/quote/$ticker"))) }
}

fun openUrl(ctx: Context, url: String) {
    runCatching { ctx.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) }
}

private val timeFmt = DateTimeFormatter.ofPattern("EEE HH:mm")
fun Long.clock(): String = Instant.ofEpochMilli(this).atZone(ZoneId.systemDefault()).format(timeFmt)

fun money(ticker: String, v: Double) = if (unit(ticker) == "p") "${v.f2()}p" else "$${v.f2()}"

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun App(tab: MutableIntState) {
    val ctx = LocalContext.current
    val ver by Repo.version.collectAsState()
    val status by Repo.status.collectAsState()

    val askNotify = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { }
    LaunchedEffect(Unit) {
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(ctx, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED)
            askNotify.launch(Manifest.permission.POST_NOTIFICATIONS)
        if (Repo.monitorOn) MonitorService.start(ctx)
    }

    Scaffold(
        topBar = {
            Column {
                TopAppBar(
                    title = {
                        Column {
                            Text("Stock Monitor", fontWeight = FontWeight.Bold)
                            Text(if (Repo.monitorOn) status else "Monitor is off", fontSize = 12.sp,
                                color = MaterialTheme.colorScheme.onSurfaceVariant, maxLines = 2)
                        }
                    },
                    actions = {
                        IconButton(onClick = { Repo.setMonitorOn(ctx, true); MonitorService.start(ctx, checkNow = true) }) {
                            Icon(Icons.Filled.Refresh, contentDescription = "Check now")
                        }
                    },
                )
                ScrollableTabRow(selectedTabIndex = tab.intValue, edgePadding = 8.dp) {
                    TABS.forEachIndexed { i, t -> Tab(selected = tab.intValue == i, onClick = { tab.intValue = i }, text = { Text(t) }) }
                }
            }
        },
    ) { pad ->
        Box(Modifier.padding(pad).fillMaxSize()) {
            // ver changes whenever the monitor saves new prices or alerts, which redraws the tab
            when (tab.intValue) {
                0 -> TradesTab(ver)
                1 -> MoversTab(ver)
                2 -> FavouritesTab(ver)
                3 -> AlertsTab(ver)
                4 -> NewsTab(ver)
                5 -> FundsTab(ver)
                else -> SettingsTab()
            }
        }
    }
}

@Composable
fun Disclaimer() {
    Text("Alerts are rules, not financial advice. Prices from Yahoo Finance can be delayed.",
        fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.padding(12.dp))
}

@Composable
fun Empty(text: String) {
    Text(text, modifier = Modifier.padding(24.dp), color = MaterialTheme.colorScheme.onSurfaceVariant)
}

// ====================================================================== My trades
@Composable
fun TradesTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val trades = Repo.trades()
    val closed = Repo.closed().sortedByDescending { it.soldAt }
    var editing by remember { mutableStateOf<Trade?>(null) }
    var adding by remember { mutableStateOf(false) }
    var selling by remember { mutableStateOf<Trade?>(null) }

    Box(Modifier.fillMaxSize()) {
        LazyColumn(contentPadding = PaddingValues(bottom = 88.dp)) {
            if (trades.isEmpty()) item { Empty("No open trades. Tap + to add the stock you bought and your buy price, and you'll get told when to sell.") }
            items(trades, key = { it.ticker }) { t ->
                val gain = if (t.lastPrice > 0) (t.lastPrice / t.buyPrice - 1) * 100 else 0.0
                Card(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp)) {
                    Column(Modifier.padding(12.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(t.ticker, fontWeight = FontWeight.Bold, fontSize = 18.sp, modifier = Modifier.clickable { openQuote(ctx, t.ticker) })
                            Spacer(Modifier.weight(1f))
                            if (t.lastPrice > 0) Text("${money(t.ticker, t.lastPrice)}  ${gain.pct()}", color = if (gain >= 0) UP else DOWN, fontWeight = FontWeight.Bold)
                        }
                        Text("Bought at ${money(t.ticker, t.buyPrice)}" + (if (t.shares > 0) " × ${t.shares.g()}" else "") +
                            (if (t.stop > 0) " · stop ${t.stop.g()}" else "") + (if (t.target > 0) " · target ${t.target.g()}" else ""), fontSize = 13.sp)
                        Spacer(Modifier.height(4.dp))
                        Text(t.advice, fontWeight = FontWeight.SemiBold, color = if (t.advice.startsWith("SELL")) DOWN else MaterialTheme.colorScheme.onSurface)
                        if (t.flow.isNotEmpty()) Text(t.flow, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        Row {
                            TextButton(onClick = { selling = t }) { Text("I sold it") }
                            TextButton(onClick = { editing = t }) { Text("Edit") }
                            TextButton(onClick = { Repo.removeTrade(t.ticker) }) { Text("Remove") }
                        }
                    }
                }
            }
            if (closed.isNotEmpty()) {
                item {
                    val total = closed.sumOf { (it.sellPrice - it.buyPrice) * it.shares }
                    Text("Closed trades", fontWeight = FontWeight.Bold, modifier = Modifier.padding(start = 16.dp, top = 16.dp))
                    if (closed.any { it.shares > 0 })
                        Text("Total profit/loss (before fees): ${total.f2()} (pence for London)", fontSize = 12.sp, modifier = Modifier.padding(horizontal = 16.dp))
                }
                items(closed) { c ->
                    val pct = (c.sellPrice / c.buyPrice - 1) * 100
                    Row(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 4.dp)) {
                        Text("${c.ticker}  ${money(c.ticker, c.buyPrice)} → ${money(c.ticker, c.sellPrice)}", modifier = Modifier.weight(1f), fontSize = 14.sp)
                        Text(pct.pct(), color = if (pct >= 0) UP else DOWN, fontSize = 14.sp)
                        Text("  ${c.soldAt.clock()}", fontSize = 12.sp)
                    }
                }
            }
            item { Disclaimer() }
        }
        FloatingActionButton(onClick = { adding = true }, modifier = Modifier.align(Alignment.BottomEnd).padding(16.dp)) {
            Icon(Icons.Filled.Add, contentDescription = "Add trade")
        }
    }
    if (adding || editing != null) TradeDialog(editing) { adding = false; editing = null }
    selling?.let { t -> SoldDialog(t) { selling = null } }
}

@Composable
fun NumberField(label: String, value: String, onChange: (String) -> Unit, modifier: Modifier = Modifier.fillMaxWidth()) {
    OutlinedTextField(value, onChange, label = { Text(label) }, singleLine = true, modifier = modifier,
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal))
}

fun String.num(): Double = trim().replace(",", ".").toDoubleOrNull() ?: 0.0

@Composable
fun TradeDialog(old: Trade?, isNew: Boolean = old == null, onDone: () -> Unit) {
    var ticker by remember { mutableStateOf(old?.ticker ?: "") }
    var buy by remember { mutableStateOf(old?.buyPrice?.g() ?: "") }
    var shares by remember { mutableStateOf(old?.shares?.takeIf { it > 0 }?.g() ?: "") }
    var stop by remember { mutableStateOf(old?.stop?.takeIf { it > 0 }?.g() ?: "") }
    var target by remember { mutableStateOf(old?.target?.takeIf { it > 0 }?.g() ?: "") }
    val ok = ticker.isNotBlank() && buy.num() > 0
    AlertDialog(
        onDismissRequest = onDone,
        title = { Text(if (isNew || old == null) "Add a trade" else "Edit ${old.ticker}") },
        text = {
            Column(Modifier.verticalScroll(rememberScrollState())) {
                OutlinedTextField(ticker, { ticker = it.uppercase().trim() }, label = { Text("Ticker (London ends in .L)") }, singleLine = true,
                    keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters), modifier = Modifier.fillMaxWidth())
                NumberField(if (ticker.endsWith(".L")) "Buy price (pence)" else "Buy price", buy, { buy = it })
                NumberField("Shares (optional)", shares, { shares = it })
                NumberField("My stop: sell below (optional)", stop, { stop = it })
                NumberField("My target: sell above (optional)", target, { target = it })
            }
        },
        confirmButton = {
            TextButton(enabled = ok, onClick = {
                Repo.saveTrade(Trade(ticker.trim().uppercase(), buy.num(), shares.num(), stop.num(), target.num(),
                    boughtAt = old?.boughtAt ?: System.currentTimeMillis()), if (isNew) null else old?.ticker)
                onDone()
            }) { Text("Save") }
        },
        dismissButton = { TextButton(onClick = onDone) { Text("Cancel") } },
    )
}

@Composable
fun SoldDialog(t: Trade, onDone: () -> Unit) {
    var price by remember { mutableStateOf(if (t.lastPrice > 0) t.lastPrice.f2() else "") }
    AlertDialog(
        onDismissRequest = onDone,
        title = { Text("Sold ${t.ticker}") },
        text = { NumberField("Price you sold at" + if (t.ticker.endsWith(".L")) " (pence)" else "", price, { price = it }) },
        confirmButton = { TextButton(enabled = price.num() > 0, onClick = { Repo.sold(t.ticker, price.num()); onDone() }) { Text("Save") } },
        dismissButton = { TextButton(onClick = onDone) { Text("Cancel") } },
    )
}

// ====================================================================== Moving up
@Composable
fun MoversTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val hits = Repo.hits()
    var buying by remember { mutableStateOf<Hit?>(null) }
    LazyColumn {
        item {
            Text("Stocks starting an upward run, from the last scan (every few minutes while US or London is open).",
                fontSize = 13.sp, modifier = Modifier.padding(12.dp))
        }
        if (hits.isEmpty()) item { Empty(if (Repo.settings.scannerOn) "Nothing yet. The scan runs while a market is open." else "The market scan is switched off in Settings.") }
        items(hits, key = { it.ticker }) { h ->
            Card(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp).clickable { openQuote(ctx, h.ticker) }) {
                Column(Modifier.padding(12.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(h.ticker, fontWeight = FontWeight.Bold, fontSize = 18.sp)
                        Text("  score ${h.score}", fontSize = 13.sp)
                        Spacer(Modifier.weight(1f))
                        Text("${money(h.ticker, h.price)}  ${h.dayPct.pct()}", color = UP, fontWeight = FontWeight.Bold)
                    }
                    Text(h.reasons.joinToString(" · "), fontSize = 13.sp)
                    if (h.flow.isNotEmpty()) Text(h.flow, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Row {
                        Text("Seen ${h.time.clock()}", fontSize = 12.sp, modifier = Modifier.align(Alignment.CenterVertically).weight(1f))
                        TextButton(onClick = { buying = h }) { Text("I bought it") }
                    }
                }
            }
        }
        item { Disclaimer() }
    }
    buying?.let { h ->
        TradeDialog(Trade(h.ticker, h.price), isNew = true) { buying = null }
    }
}

// ====================================================================== Favourites
@Composable
fun FavouritesTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val favs = Repo.favourites()
    var editing by remember { mutableStateOf<Favourite?>(null) }
    var adding by remember { mutableStateOf(false) }
    Box(Modifier.fillMaxSize()) {
        LazyColumn(contentPadding = PaddingValues(bottom = 88.dp)) {
            if (favs.isEmpty()) item { Empty("No favourite stocks yet. Tap + to add one.") }
            items(favs, key = { it.ticker }) { f ->
                Card(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp)) {
                    Column(Modifier.padding(12.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(f.ticker, fontWeight = FontWeight.Bold, fontSize = 18.sp, modifier = Modifier.clickable { openQuote(ctx, f.ticker) })
                            Spacer(Modifier.weight(1f))
                            if (f.price > 0) Text("${money(f.ticker, f.price)}  ${f.changePct.pct()} today",
                                color = if (f.changePct >= 0) UP else DOWN, fontWeight = FontWeight.Bold)
                        }
                        if (f.purchasePrice > 0) {
                            val vs = if (f.price > 0) "  (${((f.price / f.purchasePrice - 1) * 100).pct()})" else ""
                            Text("Purchase price ${money(f.ticker, f.purchasePrice)}$vs · open trade, sell alerts on", fontSize = 13.sp)
                        }
                        if (f.notes.isNotBlank()) Text(f.notes, fontSize = 13.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        Row {
                            TextButton(onClick = { editing = f }) { Text("Edit") }
                            TextButton(onClick = { Repo.removeFavourite(f.ticker) }) { Text("Remove") }
                        }
                    }
                }
            }
            item { Disclaimer() }
        }
        FloatingActionButton(onClick = { adding = true }, modifier = Modifier.align(Alignment.BottomEnd).padding(16.dp)) {
            Icon(Icons.Filled.Add, contentDescription = "Add favourite")
        }
    }
    if (adding || editing != null) FavDialog(editing) { adding = false; editing = null }
}

@Composable
fun FavDialog(old: Favourite?, onDone: () -> Unit) {
    var ticker by remember { mutableStateOf(old?.ticker ?: "") }
    var purchase by remember { mutableStateOf(old?.purchasePrice?.takeIf { it > 0 }?.g() ?: "") }
    var notes by remember { mutableStateOf(old?.notes ?: "") }
    AlertDialog(
        onDismissRequest = onDone,
        title = { Text(if (old == null) "Add a favourite" else "Edit ${old.ticker}") },
        text = {
            Column {
                OutlinedTextField(ticker, { ticker = it.uppercase().trim() }, label = { Text("Ticker (London ends in .L)") }, singleLine = true,
                    keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters), modifier = Modifier.fillMaxWidth())
                NumberField("Purchase price (optional: makes it an open trade)", purchase, { purchase = it })
                OutlinedTextField(notes, { notes = it }, label = { Text("Notes") }, modifier = Modifier.fillMaxWidth())
            }
        },
        confirmButton = {
            TextButton(enabled = ticker.isNotBlank(), onClick = {
                val t = ticker.trim().uppercase()
                val p = purchase.num()
                Repo.saveFavourite(Favourite(t, p, notes, old?.price ?: 0.0, old?.changePct ?: 0.0, old?.updated ?: 0), old?.ticker)
                val open = Repo.trades().firstOrNull { it.ticker == (old?.ticker ?: t) }
                when {
                    p > 0 && (open == null || open.buyPrice != p || open.ticker != t) ->
                        Repo.saveTrade(open?.copy(ticker = t, buyPrice = p) ?: Trade(t, p), open?.ticker)
                    p <= 0 && open != null -> Repo.removeTrade(open.ticker)
                }
                onDone()
            }) { Text("Save") }
        },
        dismissButton = { TextButton(onClick = onDone) { Text("Cancel") } },
    )
}

// ====================================================================== Alerts
@Composable
fun AlertsTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val alerts = Repo.alerts()
    LazyColumn {
        item {
            Row(Modifier.padding(horizontal = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("Every alert, newest first", fontSize = 13.sp, modifier = Modifier.weight(1f))
                if (alerts.isNotEmpty()) TextButton(onClick = { Repo.clearAlerts() }) { Text("Clear") }
            }
        }
        if (alerts.isEmpty()) item { Empty("No alerts yet.") }
        items(alerts) { a ->
            Column(Modifier.fillMaxWidth().clickable(enabled = a.ticker.isNotEmpty()) { openQuote(ctx, a.ticker) }.padding(horizontal = 16.dp, vertical = 8.dp)) {
                Text(a.time.clock(), fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                Text(a.text, fontSize = 14.sp, color = if (a.kind == "sell" && a.text.startsWith("SELL")) DOWN else MaterialTheme.colorScheme.onSurface)
            }
            HorizontalDivider()
        }
    }
}

// ====================================================================== News
@Composable
fun NewsTab(@Suppress("UNUSED_PARAMETER") ver: Int) {
    val ctx = LocalContext.current
    val min = Repo.settings.newsMinImpact
    val news = Repo.news().filter { it.impact >= min }
    LazyColumn {
        item {
            Text("Headlines rated $min/5 or more for market impact. Read while the markets are shut, every 10 minutes.",
                fontSize = 13.sp, modifier = Modifier.padding(12.dp))
        }
        if (news.isEmpty()) item { Empty(if (Repo.settings.newsOn) "No important headlines yet." else "News is switched off in Settings.") }
        items(news) { n ->
            Column(Modifier.fillMaxWidth().clickable { openUrl(ctx, n.link) }.padding(horizontal = 16.dp, vertical = 8.dp)) {
                Text("${n.impact}/5 · ${n.source} · ${n.time.clock()}" + (if (n.tickers.isNotEmpty()) " · ${n.tickers.joinToString()}" else ""),
                    fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                Text(n.title, fontSize = 15.sp, fontWeight = if (n.impact >= 4) FontWeight.Bold else FontWeight.Normal)
            }
            HorizontalDivider()
        }
    }
}

// ====================================================================== Settings
@SuppressLint("BatteryLife")
@Composable
fun SettingsTab() {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    val s = remember { settingsFrom(Repo.settings.toJson()) }   // a copy, saved with the button
    val fields = remember { mutableStateMapOf<String, String>() }
    fun field(label: String, key: String, start: Double) {
        if (key !in fields) fields[key] = start.g()
    }
    var monitorOn by remember { mutableStateOf(Repo.monitorOn) }
    var scannerOn by remember { mutableStateOf(s.scannerOn) }
    var notifyMovers by remember { mutableStateOf(s.notifyMovers) }
    var newsOn by remember { mutableStateOf(s.newsOn) }
    var fundsOn by remember { mutableStateOf(s.fundsOn) }
    var arkOn by remember { mutableStateOf(s.arkOn) }
    var wifiOnly by remember { mutableStateOf(s.fundsWifiOnly) }
    var secEmail by remember { mutableStateOf(s.secEmail) }
    val fundOn = remember { mutableStateMapOf<String, Boolean>().apply { Funds.DEFAULT_FUNDS.keys.forEach { put(it, it !in s.fundsOff) } } }
    var showFunds by remember { mutableStateOf(false) }
    var vwapExit by remember { mutableStateOf(s.selling.exitBelowVwap) }
    var emaExit by remember { mutableStateOf(s.selling.exitOnEmaCrossDown) }
    var heavyExit by remember { mutableStateOf(s.selling.alertOnHeavySelling) }
    val marketOn = remember { mutableStateMapOf<String, Boolean>().apply { s.markets.forEach { put(it.name, it.enabled) } } }
    val lists = remember { mutableStateMapOf<String, String>().apply { s.markets.forEach { put(it.name, it.alwaysScan.joinToString(", ")) } } }
    var saved by remember { mutableStateOf("") }
    var update by remember { mutableStateOf("") }
    var updateUrl by remember { mutableStateOf<String?>(null) }

    val numbers = listOf(
        Triple("Take profit: sell when up %", "tp", s.selling.takeProfitPct),
        Triple("Stop loss: sell when down %", "sl", s.selling.stopLossPct),
        Triple("Trailing stop: sell if it drops % from its high", "trail", s.selling.trailingStopPct),
        Triple("...once it has been up at least %", "trailOn", s.selling.trailActivatesPct),
        Triple("Remind me to close day trades, minutes before the close", "close", s.selling.closeBeforeEndMinutes.toDouble()),
        Triple("Moving up: minimum score (1-7)", "score", s.momentum.minScore.toDouble()),
        Triple("Moving up: up at least % on the day", "dayGain", s.momentum.minDayGainPct),
        Triple("Scan every (minutes)", "every", s.scanEveryMinutes.toDouble()),
        Triple("Don't repeat a mover alert within (minutes)", "realert", s.realertAfterMinutes.toDouble()),
        Triple("News: show headlines rated at least (0-5)", "newsMin", s.newsMinImpact.toDouble()),
        Triple("News: notify me for headlines rated at least (0-5)", "newsAlert", s.newsAlertImpact.toDouble()),
    )
    numbers.forEach { (l, k, v) -> field(l, k, v) }

    @Composable
    fun Toggle(label: String, value: Boolean, onChange: (Boolean) -> Unit) {
        Row(Modifier.fillMaxWidth().padding(vertical = 2.dp), verticalAlignment = Alignment.CenterVertically) {
            Text(label, modifier = Modifier.weight(1f))
            Switch(value, onChange)
        }
    }

    Column(Modifier.verticalScroll(rememberScrollState()).padding(16.dp)) {
        Toggle("Monitor running in the background", monitorOn) {
            monitorOn = it
            Repo.setMonitorOn(ctx, it)
            if (it) MonitorService.start(ctx) else MonitorService.stop(ctx)
        }
        val pm = ctx.getSystemService(PowerManager::class.java)
        if (!pm.isIgnoringBatteryOptimizations(ctx.packageName)) {
            Text("Android may pause the monitor to save battery, which delays alerts. Let it run:", fontSize = 13.sp)
            OutlinedButton(onClick = {
                runCatching {
                    ctx.startActivity(Intent(AndroidSettings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:${ctx.packageName}")))
                }
            }) { Text("Allow running in the background") }
        }
        HorizontalDivider(Modifier.padding(vertical = 8.dp))

        Text("Markets", fontWeight = FontWeight.Bold)
        s.markets.forEach { mk ->
            Toggle("${mk.name} (${mk.open}-${mk.close} ${mk.timezone.substringAfter('/').replace('_', ' ')} time)", marketOn[mk.name] == true) { marketOn[mk.name] = it }
            OutlinedTextField(lists[mk.name] ?: "", { lists[mk.name] = it }, label = { Text("${mk.name}: always scan these tickers") },
                modifier = Modifier.fillMaxWidth())
        }
        Toggle("Scan the market for stocks moving up", scannerOn) { scannerOn = it }
        Toggle("Notify me about stocks moving up (off = sell alerts only)", notifyMovers) { notifyMovers = it }
        Toggle("Read the news while markets are shut", newsOn) { newsOn = it }
        HorizontalDivider(Modifier.padding(vertical = 8.dp))

        Text("Sell rules", fontWeight = FontWeight.Bold)
        Toggle("Warn when price drops below VWAP", vwapExit) { vwapExit = it }
        Toggle("Warn when the short-term trend turns down", emaExit) { emaExit = it }
        Toggle("Warn on heavy selling volume", heavyExit) { heavyExit = it }
        numbers.forEach { (label, key, _) -> NumberField(label, fields[key] ?: "", { fields[key] = it }) }
        HorizontalDivider(Modifier.padding(vertical = 8.dp))

        Text("Hedge funds", fontWeight = FontWeight.Bold)
        Toggle("Track hedge funds' quarterly 13F filings", fundsOn) { fundsOn = it }
        Toggle("Track ARK's daily trades", arkOn) { arkOn = it }
        Toggle("Download fund filings on Wi-Fi only (big funds' files are large)", wifiOnly) { wifiOnly = it }
        OutlinedTextField(secEmail, { secEmail = it.trim() }, singleLine = true, modifier = Modifier.fillMaxWidth(),
            label = { Text("SEC contact email (the SEC asks for one; add yours if downloads fail)") },
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Email))
        TextButton(onClick = { showFunds = !showFunds }) {
            Text((if (showFunds) "Hide" else "Choose") + " funds (${fundOn.count { it.value }} of ${fundOn.size} on)")
        }
        if (showFunds) Funds.DEFAULT_FUNDS.keys.forEach { n -> Toggle(n, fundOn[n] == true) { fundOn[n] = it } }

        Spacer(Modifier.height(12.dp))
        Button(onClick = {
            fun n(k: String, def: Double) = fields[k]?.trim()?.replace(",", ".")?.toDoubleOrNull() ?: def
            s.selling.takeProfitPct = n("tp", s.selling.takeProfitPct)
            s.selling.stopLossPct = n("sl", s.selling.stopLossPct)
            s.selling.trailingStopPct = n("trail", s.selling.trailingStopPct)
            s.selling.trailActivatesPct = n("trailOn", s.selling.trailActivatesPct)
            s.selling.closeBeforeEndMinutes = n("close", s.selling.closeBeforeEndMinutes.toDouble()).toInt()
            s.selling.exitBelowVwap = vwapExit; s.selling.exitOnEmaCrossDown = emaExit; s.selling.alertOnHeavySelling = heavyExit
            s.momentum.minScore = n("score", s.momentum.minScore.toDouble()).toInt().coerceIn(1, 7)
            s.momentum.minDayGainPct = n("dayGain", s.momentum.minDayGainPct)
            s.scanEveryMinutes = n("every", s.scanEveryMinutes.toDouble()).toInt().coerceAtLeast(1)
            s.realertAfterMinutes = n("realert", s.realertAfterMinutes.toDouble()).toInt().coerceAtLeast(0)
            s.newsMinImpact = n("newsMin", s.newsMinImpact.toDouble()).toInt().coerceIn(0, 5)
            s.newsAlertImpact = n("newsAlert", s.newsAlertImpact.toDouble()).toInt().coerceIn(0, 6)
            s.scannerOn = scannerOn; s.notifyMovers = notifyMovers; s.newsOn = newsOn
            s.fundsOn = fundsOn; s.arkOn = arkOn; s.fundsWifiOnly = wifiOnly; s.secEmail = secEmail
            s.fundsOff = fundOn.filter { !it.value }.keys.toMutableSet()
            s.markets.forEach { mk ->
                mk.enabled = marketOn[mk.name] == true
                mk.alwaysScan = (lists[mk.name] ?: "").split(',', ' ', '\n').map { it.trim().uppercase() }.filter { it.isNotEmpty() }
            }
            Repo.saveSettings(settingsFrom(s.toJson()))
            saved = "Saved."
        }) { Text("Save settings") }
        if (saved.isNotEmpty()) Text(saved, fontSize = 13.sp)

        HorizontalDivider(Modifier.padding(vertical = 12.dp))
        val current = remember { runCatching { ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName }.getOrNull() ?: "?" }
        Text("Version $current", fontSize = 13.sp)
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedButton(onClick = {
                update = "Checking..."
                scope.launch {
                    val info = withContext(Dispatchers.IO) { runCatching { Updates.latest() }.getOrNull() }
                    when {
                        info == null -> { update = "Couldn't find an Android release on GitHub."; updateUrl = null }
                        Updates.newer(info.version, current) -> { update = "Version ${info.version} is available."; updateUrl = info.apkUrl }
                        else -> { update = "You have the newest version."; updateUrl = null }
                    }
                }
            }) { Text("Check for updates") }
            updateUrl?.let { u -> Spacer(Modifier.width(8.dp)); Button(onClick = { openUrl(ctx, u) }) { Text("Download") } }
        }
        if (update.isNotEmpty()) Text(update, fontSize = 13.sp)
        Disclaimer()
    }
}
