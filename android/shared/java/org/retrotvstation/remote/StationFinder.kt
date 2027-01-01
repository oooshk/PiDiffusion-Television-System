package org.retrotvstation.remote

import android.content.Context
import android.net.ConnectivityManager
import android.net.LinkAddress
import android.net.NetworkCapabilities
import android.os.Build
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.Inet4Address
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference

/**
 * Finds the station on the house network, so a changed DHCP lease does not
 * leave the operator reading an IP address off a Pi under the television.
 *
 * WHY a sweep rather than mDNS: the Pi does publish over avahi, but the name
 * only resolves for clients that speak mDNS, and that turned out to be exactly
 * the problem this app was written to get around — Chrome for Android will not
 * resolve `.local` at all. `NsdManager` would work, but only if the station
 * advertised an `_http._tcp` service, which it does not; adding one means root
 * on the Pi and a second thing to keep configured.
 *
 * A /24 is 254 probes, run 64 at a time against a read that only this
 * application serves, and it finishes in a couple of seconds on a home
 * network. Crude, but it needs nothing from the station and cannot be fooled
 * by some other web server: a router's admin page does not answer
 * /api/control/mode.
 */
object StationFinder {

    /** Milliseconds to wait on any single host during the sweep. Deliberately
     *  short — this is multiplied by 254 hosts — but not so short that a Pi
     *  which is merely busy gets skipped. */
    private const val SWEEP_CONNECT_MS = 1000
    private const val SWEEP_READ_MS = 1500

    /** Waiting on ONE address the operator typed is a different question: it
     *  is worth being patient, because the alternative is telling them their
     *  correct answer was wrong. */
    private const val DIRECT_CONNECT_MS = 4000
    private const val DIRECT_READ_MS = 4000

    private const val PARALLELISM = 64
    private const val SWEEP_TIMEOUT_S = 30L

    sealed class Result {
        data class Found(val host: String) : Result()
        /** Nothing answered. Carries the phone's own address so the message
         *  can show which network was actually searched — a phone on a guest
         *  SSID looks identical to a station that is switched off. */
        data class NotFound(val localIp: String?) : Result()
        /** No IPv4 on any network at all. */
        object NoNetwork : Result()
        /** On mobile data with Wi-Fi off: the station is on the house network
         *  and simply cannot be reached from here, however long we look. */
        data class NotOnLan(val localIp: String?) : Result()
    }

    /**
     * Blocking; call from a background thread.
     *
     * [preferred] is whatever is in the address box. It is tried FIRST and on
     * its own generous timeout — somebody who has typed the right answer
     * should not have it thrown away in favour of a sweep, which was the
     * original behaviour and was simply wrong.
     */
    fun find(ctx: Context, preferred: String? = null): Result {
        val candidate = preferred?.let(Station::normalise)?.takeIf { it.isNotEmpty() }
        if (candidate != null && isStation(candidate, DIRECT_CONNECT_MS, DIRECT_READ_MS)) {
            return Result.Found(candidate)
        }

        val net = netInfo(ctx)
        val local = net.ipv4 ?: return Result.NoNetwork
        // A cellular connection cannot see the house network. Sweeping the
        // carrier's subnet would take half a minute to prove nothing.
        if (!net.isLan) return Result.NotOnLan(local)

        val prefix = local.substringBeforeLast('.')
        val hit = AtomicReference<String?>(null)
        val pool = Executors.newFixedThreadPool(PARALLELISM)
        try {
            for (i in 1..254) {
                val host = "$prefix.$i"
                pool.execute {
                    // Once somebody has answered, the rest of the sweep is
                    // just heat — every outstanding task bails immediately.
                    if (hit.get() != null) return@execute
                    if (isStation(host, SWEEP_CONNECT_MS, SWEEP_READ_MS)) {
                        hit.compareAndSet(null, host)
                    }
                }
            }
            pool.shutdown()
            pool.awaitTermination(SWEEP_TIMEOUT_S, TimeUnit.SECONDS)
        } catch (e: InterruptedException) {
            Thread.currentThread().interrupt()
        } finally {
            pool.shutdownNow()
        }

        return hit.get()?.let { Result.Found(it) } ?: Result.NotFound(local)
    }

    /**
     * True if something at this address answers /api/control/mode with the
     * shape the station returns. The body check matters: a 200 alone would
     * match any web server that redirects unknown paths to its own index.
     */
    fun isStation(host: String, connectMs: Int, readMs: Int): Boolean {
        var conn: HttpURLConnection? = null
        return try {
            conn = (URL(Station.probeUrl(host)).openConnection() as HttpURLConnection).apply {
                connectTimeout = connectMs
                readTimeout = readMs
                requestMethod = "GET"
                useCaches = false
            }
            if (conn.responseCode != 200) return false
            // The payload is small; a few hundred characters is plenty to
            // recognise it and avoids reading a large page from a wrong host.
            val buf = CharArray(512)
            val n = InputStreamReader(conn.inputStream).use { it.read(buf) }
            val body = if (n > 0) String(buf, 0, n) else ""
            "teletext" in body && "offair" in body
        } catch (e: Exception) {
            // Unreachable, refused, timed out, not HTTP — all just "not the
            // station", and on a sweep of 254 hosts most of them will be.
            false
        } finally {
            conn?.disconnect()
        }
    }

    /** The phone's own address, and whether it is on a network that could
     *  reach a box in the house at all. */
    data class NetInfo(val ipv4: String?, val isLan: Boolean)

    fun netInfo(ctx: Context): NetInfo {
        val cm = ctx.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            ?: return NetInfo(null, false)
        // activeNetwork came with Android 6; the oldest Fire Sticks are on 5.1.
        val net = (if (Build.VERSION.SDK_INT >= 23) cm.activeNetwork
                   else cm.allNetworks.firstOrNull { n ->
                       cm.getLinkProperties(n)?.linkAddresses?.any { it.isUsableIpv4() } == true
                   }) ?: return NetInfo(null, false)
        val ip = cm.getLinkProperties(net)?.linkAddresses
            ?.firstOrNull { it.isUsableIpv4() }
            ?.address?.hostAddress
        val caps = cm.getNetworkCapabilities(net)
        val lan = caps != null && (
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET))
        return NetInfo(ip, lan)
    }

    private fun LinkAddress.isUsableIpv4(): Boolean =
        address is Inet4Address && !address.isLoopbackAddress
}
