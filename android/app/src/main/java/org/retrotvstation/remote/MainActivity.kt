package org.retrotvstation.remote

import android.app.Activity
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * The app: the station's own /remote page, full screen, with no browser
 * around it.
 *
 * Deliberately a WebView rather than a native reimplementation of the handset.
 * The page at templates/remote.html already knows which keys the station has —
 * it hides the tape keys when there is no deck, relabels the digits when
 * teletext is up, lights Pause when a tape is frozen — and all of that comes
 * from /api/control/mode. A native copy would be a second thing to update
 * every time a button changes, and it would be wrong the first time somebody
 * forgot. This way a new button on the page is a new button in the app with no
 * rebuild at all.
 */
class MainActivity : Activity() {

    private lateinit var root: FrameLayout
    private lateinit var web: WebView
    private var errorView: View? = null

    /** The host the WebView currently has loaded, so onResume can tell a
     *  return-from-settings (reload) from a return-from-lock-screen (don't). */
    private var loadedHost: String? = null

    private val net = Executors.newSingleThreadExecutor()

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        root = FrameLayout(this).apply {
            setBackgroundColor(getColor(R.color.bg))
            layoutParams = ViewGroup.LayoutParams(MATCH, MATCH)
        }
        web = buildWebView()
        root.addView(web, FrameLayout.LayoutParams(MATCH, MATCH))
        setContentView(root)

        val host = Station.host(this)
        if (host == null) {
            // Fresh install: there is nothing to show until we know where the
            // station is. finish() so Back from setup leaves the app rather
            // than landing on a blank WebView.
            startActivity(Intent(this, SetupActivity::class.java))
            finish()
            return
        }
        load(host)
    }

    override fun onResume() {
        super.onResume()
        val host = Station.host(this) ?: return
        // Only when it actually changed — reloading on every resume would
        // throw away the page's state every time the phone is unlocked, and
        // the page already refreshes itself on visibilitychange.
        if (host != loadedHost) load(host)
    }

    private fun load(host: String) {
        loadedHost = host
        clearError()
        web.loadUrl(Station.remoteUrl(host))
    }

    private fun buildWebView(): WebView = WebView(this).apply {
        setBackgroundColor(getColor(R.color.bg))
        // The page is a fixed 380px column with its own viewport meta and its
        // own scroll behaviour; the browser's bounce glow at the edges only
        // makes it feel like a web page.
        overScrollMode = View.OVER_SCROLL_NEVER
        isVerticalScrollBarEnabled = false

        settings.apply {
            javaScriptEnabled = true
            // The handset keeps nothing across launches today, but a WebView
            // with storage off fails in surprising ways if it ever does.
            domStorageEnabled = true
            // The page's own <meta viewport> is authoritative — let it be.
            useWideViewPort = true
            loadWithOverviewMode = false
            builtInZoomControls = false
            displayZoomControls = false
            setSupportZoom(false)
            // Always ask: this is a control surface on the LAN, and a cached
            // handset that disagrees with the station is worse than a slow
            // one. The station is a few milliseconds away.
            cacheMode = WebSettings.LOAD_DEFAULT
        }

        // The station's login cookie is what proves this handset is paired.
        // Android writes WebView cookies to disk lazily, so a crash or a
        // reboot soon after pairing could lose it and force a re-pair.
        CookieManager.getInstance().setAcceptCookie(true)

        webViewClient = object : WebViewClient() {
            override fun onPageFinished(view: WebView, url: String) {
                saveCookies()
            }

            // Pairing happens in a fetch() with no page load; the page then
            // calls history.replaceState, which lands here, so the new cookie
            // is written to disk straight away rather than at some later point.
            override fun doUpdateVisitedHistory(view: WebView, url: String, isReload: Boolean) {
                saveCookies()
            }

            override fun onReceivedError(
                view: WebView, request: WebResourceRequest, error: WebResourceError
            ) {
                // Only the page itself. A failed poll to /api/control/mode is
                // the station being restarted mid-programme — the page copes
                // with that on its own, and throwing up a full-screen error
                // over a working handset would be a fault of our own making.
                if (request.isForMainFrame) showError()
            }
        }
    }

    /**
     * The phone's own volume rocker, driving the station's volume rather than
     * the handset's — which plays no audio, so the stock behaviour would move
     * a slider that controls nothing. Same actions the on-screen keys and the
     * physical remotes use (see remote_actions.py).
     */
    override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean {
        val action = when (keyCode) {
            KeyEvent.KEYCODE_VOLUME_UP -> "volume_up"
            KeyEvent.KEYCODE_VOLUME_DOWN -> "volume_down"
            else -> return super.onKeyDown(keyCode, event)
        }
        fire(action)
        return true
    }

    /** Swallow the matching key-up too, or the system reasserts its own
     *  volume UI on release. */
    override fun onKeyUp(keyCode: Int, event: KeyEvent): Boolean =
        when (keyCode) {
            KeyEvent.KEYCODE_VOLUME_UP, KeyEvent.KEYCODE_VOLUME_DOWN -> true
            else -> super.onKeyUp(keyCode, event)
        }

    private fun fire(action: String) {
        val host = loadedHost ?: return
        net.execute {
            var conn: HttpURLConnection? = null
            try {
                conn = (URL("${Station.baseUrl(host)}/api/remote/$action")
                    .openConnection() as HttpURLConnection).apply {
                    requestMethod = "POST"
                    connectTimeout = 2000
                    readTimeout = 2000
                    setFixedLengthStreamingMode(0)
                    doOutput = true
                }
                conn.responseCode
            } catch (e: Exception) {
                // A missed volume press is not worth interrupting the operator
                // for; the next one will land, and the page's own readout
                // shows where the level actually got to.
            } finally {
                conn?.disconnect()
            }
        }
    }

    @Suppress("DEPRECATION")  // onBackPressed: the AndroidX replacement would
    // mean taking the whole activity library on for one override.
    override fun onBackPressed() {
        if (errorView != null) {
            // Back out of the error screen by retrying, not by leaving.
            loadedHost?.let { load(it) } ?: super.onBackPressed()
            return
        }
        // The handset is one page and never navigates, but teletext fastext
        // or a stray link could still push history.
        if (web.canGoBack()) web.goBack() else super.onBackPressed()
    }

    // ---- the "can't reach it" screen -------------------------------------

    private fun showError() {
        if (errorView != null) return
        // A blank WebView behind the message would show through as a white
        // flash on some builds; hide it while the error is up.
        web.visibility = View.GONE

        val pad = dp(24)
        val view = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setPadding(pad, pad, pad, pad)
            setBackgroundColor(getColor(R.color.bg))

            addView(TextView(this@MainActivity).apply {
                text = getString(R.string.error_title)
                setTextColor(getColor(R.color.text))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 20f)
                gravity = Gravity.CENTER
            })
            addView(TextView(this@MainActivity).apply {
                text = getString(R.string.error_body, loadedHost ?: "—")
                setTextColor(getColor(R.color.muted))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                gravity = Gravity.CENTER
                setPadding(0, dp(12), 0, dp(24))
            })
            addView(Button(this@MainActivity).apply {
                text = getString(R.string.error_retry)
                setOnClickListener { loadedHost?.let { h -> load(h) } }
            })
            addView(Button(this@MainActivity).apply {
                text = getString(R.string.error_settings)
                setOnClickListener {
                    startActivity(Intent(this@MainActivity, SetupActivity::class.java))
                }
            })
        }
        errorView = view
        root.addView(view, FrameLayout.LayoutParams(MATCH, MATCH))
    }

    private fun clearError() {
        errorView?.let { root.removeView(it) }
        errorView = null
        web.visibility = View.VISIBLE
    }

    private fun dp(v: Int): Int =
        (v * resources.displayMetrics.density).toInt()

    /** Write the WebView's cookies (the station's pairing cookie) to disk now. */
    private fun saveCookies() {
        CookieManager.getInstance().flush()
    }

    override fun onPause() {
        saveCookies()
        super.onPause()
    }

    override fun onDestroy() {
        saveCookies()
        net.shutdownNow()
        super.onDestroy()
    }

    private companion object {
        // Plain `val`, not `const val`: a const initialiser has to be a
        // compile-time constant, and whether a Java static final read out of
        // the android.jar stubs counts as one is not worth betting a build on.
        val MATCH = ViewGroup.LayoutParams.MATCH_PARENT
    }
}
