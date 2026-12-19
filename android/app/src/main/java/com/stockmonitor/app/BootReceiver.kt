package com.stockmonitor.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Starts the monitor again after the phone restarts or the app is updated. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        Repo.init(context)
        if (Repo.monitorOn) runCatching { MonitorService.start(context) }
    }
}
