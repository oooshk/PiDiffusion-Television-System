package org.retrotvstation.remote

import android.content.Context
import android.content.SharedPreferences

/**
 * Where the station is, and how to talk to it.
 *
 * Kept as a bare host[:port] rather than a full URL because that is what the
 * operator actually knows ("the Pi is on .112") — the scheme and the paths are
 * this app's business, not something to make somebody type.
 */
object Station {

    private const val PREFS = "station"
    private const val KEY_HOST = "host"

    /** The station's HTTP port. `app.py` binds 80 and nothing configures it. */
    const val DEFAULT_PORT = 80

    private fun prefs(ctx: Context): SharedPreferences =
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    /** host[:port], or null on a fresh install (which sends you to setup). */
    fun host(ctx: Context): String? =
        prefs(ctx).getString(KEY_HOST, null)?.takeIf { it.isNotBlank() }

    fun setHost(ctx: Context, host: String) {
        prefs(ctx).edit().putString(KEY_HOST, normalise(host)).apply()
    }

    /**
     * Tidy up whatever got typed. People paste `http://192.168.1.10/remote`
     * out of a browser as readily as they type `192.168.1.10`, and both
     * should work rather than producing `http://http://…/remote/remote`.
     */
    fun normalise(raw: String): String = raw.trim()
        .removePrefix("https://")
        .removePrefix("http://")
        .substringBefore('/')
        .trim('.', ' ')

    fun baseUrl(host: String): String = "http://$host"

    /** The handset page itself — the only thing the WebView ever loads. */
    fun remoteUrl(host: String): String = baseUrl(host) + "/remote"

    /**
     * Probed to decide "is this a station?" — it is a cheap read that only
     * this application serves, so a positive answer cannot be some other web
     * server on the network. See app.py's api_control_mode.
     */
    fun probeUrl(host: String): String = baseUrl(host) + "/api/control/mode"
}
