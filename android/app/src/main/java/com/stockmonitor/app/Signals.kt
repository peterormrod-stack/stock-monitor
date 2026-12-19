package com.stockmonitor.app

import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import kotlin.math.max

/**
 * Price bars and the buy/sell rules. This is a port of the rules in the Windows
 * Stock Monitor (daytrader.py): momentum scanner, sell checks and the buy-vs-sell
 * volume estimate. Signals are rules, not financial advice.
 */
class Bars(
    val time: LongArray,        // bar start, epoch seconds
    val open: DoubleArray,
    val high: DoubleArray,
    val low: DoubleArray,
    val close: DoubleArray,
    val volume: DoubleArray,
    val zone: ZoneId,
    val prevClose: Double?,     // Yahoo's previous close, used if the bars hold only today
) {
    val size get() = close.size
    val last get() = close[size - 1]

    fun day(i: Int): LocalDate = Instant.ofEpochSecond(time[i]).atZone(zone).toLocalDate()

    fun slice(from: Int, to: Int = size) = Bars(
        time.copyOfRange(from, to), open.copyOfRange(from, to), high.copyOfRange(from, to),
        low.copyOfRange(from, to), close.copyOfRange(from, to), volume.copyOfRange(from, to), zone, prevClose,
    )

    /** Bars from the most recent trading day only. */
    fun session(): Bars {
        if (size == 0) return this
        val d = day(size - 1)
        var i = size - 1
        while (i > 0 && day(i - 1) == d) i--
        return slice(i)
    }

    /** Close of the trading day before the last one in these bars. */
    fun previousDayClose(): Double? {
        if (size == 0) return prevClose
        val d = day(size - 1)
        for (i in size - 1 downTo 0) if (day(i) != d) return close[i]
        return prevClose
    }

    /** Join 1-minute bars into 5-minute bars on 5-minute boundaries. */
    fun to5min(): Bars {
        val t = ArrayList<Long>(); val o = ArrayList<Double>(); val h = ArrayList<Double>()
        val l = ArrayList<Double>(); val c = ArrayList<Double>(); val v = ArrayList<Double>()
        for (i in 0 until size) {
            val b = time[i] / 300 * 300
            if (t.isEmpty() || t.last() != b) {
                t += b; o += open[i]; h += high[i]; l += low[i]; c += close[i]; v += volume[i]
            } else {
                val k = t.size - 1
                h[k] = max(h[k], high[i]); l[k] = minOf(l[k], low[i]); c[k] = close[i]; v[k] += volume[i]
            }
        }
        return Bars(t.toLongArray(), o.toDoubleArray(), h.toDoubleArray(), l.toDoubleArray(),
            c.toDoubleArray(), v.toDoubleArray(), zone, prevClose)
    }
}

// ---------------------------------------------------------------- indicators
/** Same as pandas ewm(span=n, adjust=False). */
fun ema(x: DoubleArray, n: Int): DoubleArray {
    val a = 2.0 / (n + 1)
    val out = DoubleArray(x.size)
    for (i in x.indices) out[i] = if (i == 0) x[0] else a * x[i] + (1 - a) * out[i - 1]
    return out
}

fun rsi(close: DoubleArray, period: Int = 14): Double {
    if (close.size < 2) return 50.0
    val a = 1.0 / period
    var up = 0.0; var dn = 0.0
    for (i in 1 until close.size) {
        val d = close[i] - close[i - 1]
        val u = max(d, 0.0); val w = max(-d, 0.0)
        if (i == 1) { up = u; dn = w } else { up = a * u + (1 - a) * up; dn = a * w + (1 - a) * dn }
    }
    return 100 - 100 / (1 + up / (if (dn == 0.0) 1e-12 else dn))
}

fun vwap(today: Bars): Double {
    var pv = 0.0; var v = 0.0
    for (i in 0 until today.size) {
        val tp = (today.high[i] + today.low[i] + today.close[i]) / 3
        pv += tp * today.volume[i]; v += today.volume[i]
    }
    return if (v > 0) pv / v else today.close.average()
}

private fun median(x: List<Double>): Double {
    if (x.isEmpty()) return 0.0
    val s = x.sorted(); val n = s.size
    return if (n % 2 == 1) s[n / 2] else (s[n / 2 - 1] + s[n / 2]) / 2
}

// ---------------------------------------------------------------- buy vs sell volume
data class Pressure(val buyPct: Double, val heavy: Double, val heavyAt: String, val text: String)

/**
 * Estimate buying vs selling volume over the last [minutes] of today. Each bar's volume is
 * split by where it closed in its high-low range. "Heavy selling" = a falling 5-minute bar
 * in the last 15 minutes with at least [heavyX] times today's normal volume.
 * Free data has no real buy/sell split, so this is an estimate.
 */
fun volumePressure(bars: Bars, minutes: Int = 30, heavyX: Double = 3.0, barMinutes: Int = 5): Pressure? {
    var today = bars.session()
    if (barMinutes < 5 && today.size > 0) today = today.to5min()
    val n = today.size
    if (n < 3) return null
    val vol = today.volume
    if (vol.sum() <= 0) return null
    val loc = DoubleArray(n)
    for (i in 0 until n) {
        val prev = if (i == 0) today.open[0] else today.close[i - 1]
        val rng = today.high[i] - today.low[i]
        loc[i] = if (rng > 0) ((today.close[i] - today.low[i]) / rng).coerceIn(0.0, 1.0)
        else if (today.close[i] > prev) 0.75 else 0.25
    }
    val k = max(1, minutes / 5)
    var total = 0.0; var buy = 0.0
    for (i in max(0, n - k) until n) { total += vol[i]; buy += vol[i] * loc[i] }
    val buyPct = if (total > 0) buy / total * 100 else 50.0

    val base = if (n > 3) vol.drop(1) else vol.toList()
    val normal = median(base).takeIf { it > 0 } ?: base.average()
    var heavy = 0.0; var heavyAt = ""
    if (normal > 0) {
        for (i in max(1, n - 3) until n) {
            val prev = today.close[i - 1]
            val falling = today.close[i] < prev && today.close[i] < today.open[i]
            val x = vol[i] / normal
            if (falling && x >= heavyX && x > heavy) {
                heavy = x
                heavyAt = Instant.ofEpochSecond(today.time[i]).atZone(today.zone).toLocalTime().toString().take(5)
            }
        }
    }
    val mood = when { buyPct >= 60 -> "Mostly buying"; buyPct <= 40 -> "Mostly selling"; else -> "Mixed" }
    var text = "$mood (${buyPct.f0()}% buy / ${(100 - buyPct).f0()}% sell)"
    if (heavy > 0) text = "⚠ BIG SELLING ${heavy.f1()}x normal volume at $heavyAt. $text"
    return Pressure(buyPct, heavy, heavyAt, text)
}

// ---------------------------------------------------------------- momentum scanner
data class Hit(
    val ticker: String, val price: Double, val dayPct: Double, val score: Int,
    val reasons: List<String>, val flow: String, val time: Long,
)

fun momentumCheck(ticker: String, bars: Bars, m: MomentumSettings): Hit? {
    if (bars.size < max(m.emaSlow, 20)) return null
    val today = bars.session()
    if (today.size < 3) return null
    val close = bars.close
    val price = bars.last
    val ref = bars.previousDayClose() ?: today.open[0]
    val dayPct = (price / ref - 1) * 100

    val reasons = mutableListOf<String>()
    if (dayPct >= m.minDayGainPct) reasons += "up ${dayPct.f1()}% today"
    val vw = vwap(today)
    if (price > vw) reasons += "above VWAP (${vw.f2()})"
    val ef = ema(close, m.emaFast); val es = ema(close, m.emaSlow)
    val n = close.size
    if (ef[n - 1] > es[n - 1]) {
        val crossed = (max(0, n - 4) until n - 1).any { ef[it] <= es[it] }
        reasons += "EMA${m.emaFast} ${if (crossed) "just crossed" else "is"} above EMA${m.emaSlow}"
    }
    val r = rsi(close)
    if (r >= m.rsiMin && r <= m.rsiMax) reasons += "RSI ${r.f0()} (strong, not overheated)"
    val tv = today.volume
    if (tv.size >= 6 && tv.average() > 0) {
        val rv = tv.takeLast(3).average() / tv.average()
        if (rv >= m.relativeVolume) reasons += "volume surging (${rv.f1()}x today's pace)"
    }
    val orBars = max(1, m.openingRangeMinutes / 5)
    if (today.size > orBars) {
        val orHigh = today.high.take(orBars).max()
        if (price > orHigh) reasons += "broke above opening-range high ${orHigh.f2()}"
    }
    if (today.size >= 7 && price > today.close[today.size - 7]) reasons += "rising over the last 30 min"

    // Must be up on the day and above VWAP to count as an upward run at all
    if (dayPct < m.minDayGainPct || price <= vw) return null
    if (reasons.size < m.minScore) return null
    val vp = volumePressure(bars, 30, m.heavySellVolumeX)
    return Hit(ticker, price, dayPct, reasons.size, reasons, vp?.text ?: "", System.currentTimeMillis())
}

// ---------------------------------------------------------------- sell rules
/** Returns (rule key, message) pairs; also updates the trade's price, peak, advice and flow. */
fun sellCheck(p: Trade, bars: Bars, s: SellSettings, m: MomentumSettings, minsToClose: Double?): List<Pair<String, String>> {
    val price = bars.last
    p.lastPrice = price
    var hi = price
    for (i in 0 until bars.size) if (bars.time[i] * 1000 >= p.boughtAt) hi = max(hi, bars.high[i])
    p.peak = maxOf(if (p.peak > 0) p.peak else p.buyPrice, hi, price)

    val gain = (price / p.buyPrice - 1) * 100
    val fromPeak = (price / p.peak - 1) * 100
    val peakGain = (p.peak / p.buyPrice - 1) * 100
    val t = p.ticker
    val out = mutableListOf<Pair<String, String>>()

    if (p.stop > 0 && price <= p.stop) out += "my_stop" to "SELL $t: your stop ${p.stop.g()} reached, now ${price.f2()} (${gain.pct()})"
    if (p.target > 0 && price >= p.target) out += "my_target" to "SELL $t: your target ${p.target.g()} reached, now ${price.f2()} (${gain.pct()})"
    if (gain >= s.takeProfitPct) out += "take_profit" to "SELL $t: profit target hit, up ${gain.f1()}% at ${price.f2()}"
    if (gain <= -s.stopLossPct) out += "stop_loss" to "SELL $t: stop loss hit, down ${(-gain).f1()}% at ${price.f2()}"
    if (peakGain >= s.trailActivatesPct && -fromPeak >= s.trailingStopPct)
        out += "trailing" to "SELL $t: fell ${(-fromPeak).f1()}% from its high of ${p.peak.f2()}, lock in ${gain.pct()}"

    val today = bars.session()
    if (s.exitBelowVwap && today.size >= 3) {
        val vw = vwap(today)
        if (price < vw && today.close[today.size - 2] >= vw)
            out += "vwap" to "Consider selling $t: dropped below VWAP ${vw.f2()}, momentum fading (${gain.pct()})"
    }
    if (s.exitOnEmaCrossDown && bars.size > m.emaSlow) {
        val ef = ema(bars.close, m.emaFast); val es = ema(bars.close, m.emaSlow); val n = bars.size
        if (ef[n - 1] < es[n - 1] && ef[n - 2] >= es[n - 2])
            out += "ema" to "Consider selling $t: short-term trend turned down (${gain.pct()})"
    }
    val vp = volumePressure(bars, 30, s.heavySellVolumeX, barMinutes = 1)
    p.flow = vp?.text ?: ""
    if (vp != null && vp.heavy > 0 && s.alertOnHeavySelling)
        out += "heavy_sell_${vp.heavyAt}" to ("Consider selling $t: heavy selling, a drop on ${vp.heavy.f1()}x normal volume " +
            "at ${vp.heavyAt} (${vp.buyPct.f0()}% of recent volume looks like buying). Now ${price.f2()} (${gain.pct()})")
    if (minsToClose != null && minsToClose > 0 && minsToClose <= s.closeBeforeEndMinutes)
        out += "close" to "Market closes in ${minsToClose.f0()} min: close your $t day trade (${gain.pct()})"

    val mine = listOfNotNull(
        if (p.stop > 0) "your stop ${p.stop.g()}" else null,
        if (p.target > 0) "your target ${p.target.g()}" else null,
    ).joinToString(" ")
    p.advice = when {
        out.isNotEmpty() -> out[0].second
        gain > 0 -> "Hold, up ${gain.f1()}%, " + mine.ifEmpty { "target ${s.takeProfitPct.g()}%" }
        else -> "Hold, " + mine.ifEmpty { "stop at -${s.stopLossPct.g()}%" }
    }
    return out
}

// ---------------------------------------------------------------- formatting
fun Double.f0() = String.format("%.0f", this)
fun Double.f1() = String.format("%.1f", this)
fun Double.f2() = String.format("%.2f", this)
fun Double.pct() = String.format("%+.1f%%", this)
fun Double.g(): String = if (this == Math.floor(this)) this.toLong().toString() else this.toString()
