package com.jcinema

import android.content.Context
import com.lagradost.cloudstream3.plugins.CloudstreamPlugin
import com.lagradost.cloudstream3.plugins.Plugin

@CloudstreamPlugin
class JCinemaPlugin : Plugin() {
    override fun load(context: Context) {
        registerMainAPI(JCinemaProvider())
    }
}
