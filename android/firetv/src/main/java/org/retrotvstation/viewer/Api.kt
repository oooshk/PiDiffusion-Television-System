package org.retrotvstation.viewer

import android.content.Context
import java.net.HttpURLConnection
import java.net.URL
import org.json.JSONObject
import org.retrotvstation.remote.Station

/**
 * What this app asks of the station: the picture, the TV box's buttons,
 * pressing one of those or one of the station's own, and swapping a pairing code for the cookie that lets
 * it do the rest (auth.py). All but [liveUrl] and [cookieHeader] block, so
 * call them off the main thread.
 */
object Api {

    private const val COOKIE = "station_device"

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("pairing", Context.MODE_PRIVATE)

    fun liveUrl(host: String): String = Station.baseUrl(host) + "/api/viewer/live.mp4"

    /** Empty until paired, which is right for a station with no password. */
    fun cookieHeader(ctx: Context): Map<String, String> =
        prefs(ctx).getString(COOKIE, null)?.let { mapOf("Cookie" to "$COOKIE=$it") } ?: emptyMap()

    fun buttons(ctx: Context, host: String): List<String> = try {
        val conn = open(ctx, host, "/api/viewer/status")
        try {
            val names = JSONObject(conn.inputStream.bufferedReader().use { it.readText() }).optJSONObject("keys")
            names?.keys()?.asSequence()?.toList() ?: emptyList()
        } finally {
            conn.disconnect()
        }
    } catch (e: Exception) {
        emptyList()
    }

    /** Presses a button on the TV box. The station's answer, or 0 for none. */
    fun pressBox(ctx: Context, host: String, name: String): Int =
        post(ctx, host, "/api/viewer/key", JSONObject().put("key", name))

    /** Presses a button of the station's own remote (remote_actions.py). */
    fun pressStation(ctx: Context, host: String, action: String): Int =
        post(ctx, host, "/api/remote/$action", JSONObject())

    private fun post(ctx: Context, host: String, path: String, body: JSONObject): Int = try {
        val conn = open(ctx, host, path, body)
        try { conn.responseCode } finally { conn.disconnect() }
    } catch (e: Exception) {
        0
    }

    fun pair(ctx: Context, host: String, code: String, name: String): Boolean = try {
        val conn = open(ctx, host, "/api/auth/pair/claim", JSONObject().put("code", code).put("name", name))
        try {
            val cookie = if (conn.responseCode != 200) null else conn.headerFields
                .filterKeys { "Set-Cookie".equals(it, ignoreCase = true) }.values.flatten()
                .firstOrNull { it.startsWith("$COOKIE=") }
                ?.substringAfter('=')?.substringBefore(';')
            if (cookie.isNullOrEmpty()) false
            else prefs(ctx).edit().putString(COOKIE, cookie).commit()
        } finally {
            conn.disconnect()
        }
    } catch (e: Exception) {
        false
    }

    private fun open(ctx: Context, host: String, path: String, body: JSONObject? = null): HttpURLConnection =
        (URL(Station.baseUrl(host) + path).openConnection() as HttpURLConnection).apply {
            connectTimeout = 4000
            readTimeout = 8000
            useCaches = false
            cookieHeader(ctx).forEach { (k, v) -> setRequestProperty(k, v) }
            if (body != null) {
                requestMethod = "POST"
                doOutput = true
                setRequestProperty("Content-Type", "application/json")
                outputStream.use { it.write(body.toString().toByteArray()) }
            }
        }
}
