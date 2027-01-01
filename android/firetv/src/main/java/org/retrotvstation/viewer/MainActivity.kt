package org.retrotvstation.viewer

import android.app.Activity
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.InsetDrawable
import android.graphics.drawable.StateListDrawable
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputFilter
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.SurfaceView
import android.view.View
import android.view.ViewGroup
import android.view.WindowManager
import android.view.inputmethod.EditorInfo
import android.view.inputmethod.InputMethodManager
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.GridLayout
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.common.VideoSize
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.datasource.HttpDataSource
import androidx.media3.exoplayer.DefaultLoadControl
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.ProgressiveMediaSource
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger
import org.retrotvstation.remote.Station
import org.retrotvstation.remote.StationFinder

/**
 * The Slingbox, full screen on a Fire Stick.
 *
 * Opens straight to the picture. The station is found by itself, and the only
 * thing ever typed is a six-digit pairing code, once. The picture is the
 * station's Remote viewer feed (/api/viewer/live.mp4) and not the Slingbox
 * bridge itself: the bridge garbles the picture when two people watch, and its
 * video carries no timestamps. The station puts both right.
 *
 * While watching, the Fire remote works the TV box, whose picture it is. ☰
 * opens the station's own controls, as on the phone remote; the rest of the TV
 * box's buttons are a second panel inside that one, named by the station, so a
 * changed remote shows up here without a new app.
 */
class MainActivity : Activity() {

    private lateinit var root: FrameLayout
    private lateinit var surface: SurfaceView
    private lateinit var message: TextView

    private enum class Over { NOTHING, STATION, BOX, FORM }

    /** Whatever is over the picture: a panel of buttons, or a form to fill in. */
    private var overlay: View? = null
    private var over = Over.NOTHING

    private var player: ExoPlayer? = null
    private var shape = 4f / 3f
    private var started = false
    private var boxPaused = false
    private var stationPaused = false
    private var backHeld = false
    private var hinted = false
    private var unanswered = 0

    private val ui = Handler(Looper.getMainLooper())
    private val io = Executors.newCachedThreadPool()
    /** One at a time and in order, or "101" can arrive as "110". */
    private val keys = Executors.newSingleThreadExecutor()
    private val keysWaiting = AtomicInteger()

    private val retry = Runnable { if (started) play() }
    private val hideMessage = Runnable { message.visibility = View.GONE }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)

        root = FrameLayout(this).apply {
            setBackgroundColor(Color.BLACK)
            isFocusable = true
            isFocusableInTouchMode = true
        }
        surface = SurfaceView(this)
        root.addView(surface, FrameLayout.LayoutParams(MATCH, MATCH, Gravity.CENTER))
        message = label("", 18f).apply {
            setBackgroundColor(PANEL)
            setPadding(dp(20), dp(10), dp(20), dp(10))
            visibility = View.GONE
        }
        root.addView(message, FrameLayout.LayoutParams(WRAP, WRAP, Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL)
            .apply { bottomMargin = dp(40) })
        root.addOnLayoutChangeListener { _, l, t, r, b, ol, ot, or, ob ->
            if (r - l != or - ol || b - t != ob - ot) ui.post { fitPicture() }
        }
        setContentView(root)
        root.requestFocus()
    }

    override fun onStart() {
        super.onStart()
        started = true
        hinted = false
        if (Station.host(this) == null) find() else play()
    }

    /** Leaving the app gives the Slingbox back: the station closes the feed a
     *  few seconds after its last viewer goes. */
    override fun onStop() {
        started = false
        ui.removeCallbacksAndMessages(null)
        player?.release()
        player = null
        closeOverlay()
        super.onStop()
    }

    override fun onDestroy() {
        io.shutdownNow()
        keys.shutdownNow()
        super.onDestroy()
    }

    // ---- the picture ------------------------------------------------------

    private fun play() {
        val host = Station.host(this) ?: return find()
        ui.removeCallbacks(retry)
        if (message.visibility != View.VISIBLE) say(getString(R.string.connecting))
        val http = DefaultHttpDataSource.Factory()
            .setConnectTimeoutMs(8000)
            // The first bytes wait for the Slingbox itself to start sending.
            .setReadTimeoutMs(20000)
            .setDefaultRequestProperties(Api.cookieHeader(this))
        val source = ProgressiveMediaSource.Factory(http)
            .createMediaSource(MediaItem.fromUri(Api.liveUrl(host)))
        (player ?: newPlayer().also { player = it }).apply {
            setMediaSource(source)
            prepare()
            playWhenReady = true
        }
    }

    private fun newPlayer(): ExoPlayer {
        // Little is held back, so a button press shows soon after it is made.
        val load = DefaultLoadControl.Builder()
            .setBufferDurationsMs(5000, 15000, 1000, 2000)
            .build()
        return ExoPlayer.Builder(this).setLoadControl(load).build().apply {
            setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(C.USAGE_MEDIA)
                    .setContentType(C.AUDIO_CONTENT_TYPE_MOVIE)
                    .build(),
                true)
            setVideoSurfaceView(surface)
            addListener(object : Player.Listener {
                override fun onPlaybackStateChanged(playbackState: Int) {
                    when (playbackState) {
                        Player.STATE_READY -> {
                            unanswered = 0
                            if (hinted) hideMessage.run() else say(getString(R.string.hint), 6000)
                            hinted = true
                        }
                        Player.STATE_ENDED -> again(getString(R.string.retrying))
                        else -> Unit
                    }
                }

                override fun onPlayerError(error: PlaybackException) = failed(error)

                override fun onVideoSizeChanged(videoSize: VideoSize) {
                    if (videoSize.width == 0 || videoSize.height == 0) return
                    // The Slingbox sends half the lines, so its pixels are not square.
                    shape = videoSize.width * videoSize.pixelWidthHeightRatio / videoSize.height
                    fitPicture()
                }
            })
        }
    }

    private fun failed(error: Throwable) {
        val code = generateSequence(error) { it.cause }
            .filterIsInstance<HttpDataSource.InvalidResponseCodeException>()
            .firstOrNull()?.responseCode
        val offline = generateSequence(error) { it.cause }
            .any { it is java.net.ConnectException || it is java.net.NoRouteToHostException ||
                it is java.net.SocketTimeoutException || it is java.net.UnknownHostException }
        when {
            code == 401 -> askForCode()
            code == 404 -> again(getString(R.string.no_feed), 15000)
            code == 503 -> again(getString(R.string.busy), 10000)
            // The router may have given the station a new address.
            offline && ++unanswered % 4 == 0 -> findAgain()
            offline -> again(getString(R.string.no_answer, Station.host(this) ?: "?"), 5000)
            else -> again(getString(R.string.retrying))
        }
    }

    private fun again(why: String, afterMs: Long = 2000) {
        say(why)
        ui.removeCallbacks(retry)
        ui.postDelayed(retry, afterMs)
    }

    /** The largest picture of the right shape that fits the screen. */
    private fun fitPicture() {
        val w = root.width
        val h = root.height
        if (w == 0 || h == 0) return
        val wide = minOf(w, (h * shape).toInt())
        surface.layoutParams = FrameLayout.LayoutParams(wide, minOf(h, (wide / shape).toInt()), Gravity.CENTER)
    }

    private fun say(text: String, forMs: Long = 0) {
        ui.removeCallbacks(hideMessage)
        message.text = text
        message.visibility = View.VISIBLE
        if (forMs > 0) ui.postDelayed(hideMessage, forMs)
    }

    // ---- the remote -------------------------------------------------------

    override fun onKeyDown(keyCode: Int, event: KeyEvent): Boolean {
        if (keyCode == KeyEvent.KEYCODE_BACK) {
            // Told apart on release: a press goes to the TV box, holding leaves.
            if (event.repeatCount == 0) {
                backHeld = false
                event.startTracking()
            }
            return true
        }
        if (over == Over.FORM) return super.onKeyDown(keyCode, event)
        if (keyCode == KeyEvent.KEYCODE_MENU) {
            if (event.repeatCount == 0) if (overlay == null) openStation() else closeOverlay()
            return true
        }
        if (keyCode == KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE && event.repeatCount > 0) return true
        if (over == Over.STATION) {
            val action = STATION_KEYS[keyCode] ?: stationPlayPause(keyCode)
                ?: return super.onKeyDown(keyCode, event)
            if (event.repeatCount == 0 || keysWaiting.get() == 0) pressStation(action)
            return true
        }
        // With a panel open the arrows move around it.
        val name = (if (overlay == null) BOX_KEYS[keyCode] else null)
            ?: TRANSPORT_KEYS[keyCode]
            ?: playPause(keyCode)
            ?: return super.onKeyDown(keyCode, event)
        // Held down, a key repeats no faster than the box takes the presses.
        if (event.repeatCount == 0 || keysWaiting.get() == 0) pressBox(name)
        return true
    }

    override fun onKeyLongPress(keyCode: Int, event: KeyEvent): Boolean {
        if (keyCode != KeyEvent.KEYCODE_BACK) return super.onKeyLongPress(keyCode, event)
        backHeld = true
        finish()
        return true
    }

    override fun onKeyUp(keyCode: Int, event: KeyEvent): Boolean {
        if (keyCode != KeyEvent.KEYCODE_BACK) return super.onKeyUp(keyCode, event)
        if (backHeld || !event.isTracking || event.isCanceled) return true
        when {
            // Out of a form there is nothing to go back to but the picture,
            // and without an address or a pairing there is no picture.
            over == Over.FORM -> if (player?.isPlaying == true) closeOverlay() else finish()
            over == Over.BOX -> openStation()
            over == Over.STATION -> closeOverlay()
            player?.isPlaying == true -> pressBox("Exit")
            else -> finish()
        }
        return true
    }

    /** The Fire remote has one key for both; the TV box has two. */
    private fun playPause(keyCode: Int): String? {
        if (keyCode != KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE) return null
        boxPaused = !boxPaused
        return if (boxPaused) "Pause" else "Play"
    }

    private fun stationPlayPause(keyCode: Int): String? {
        if (keyCode != KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE) return null
        stationPaused = !stationPaused
        return if (stationPaused) "pause" else "play"
    }

    private fun pressBox(name: String) =
        press(R.string.key_failed) { host -> Api.pressBox(this, host, name) }

    private fun pressStation(action: String) =
        press(R.string.station_key_failed) { host -> Api.pressStation(this, host, action) }

    private fun press(failed: Int, send: (String) -> Int) {
        val host = Station.host(this) ?: return
        keysWaiting.incrementAndGet()
        keys.execute {
            val code = send(host)
            keysWaiting.decrementAndGet()
            if (code != 200) ui.post {
                if (!started) return@post
                if (code == 401) askForCode()
                else Toast.makeText(this, failed, Toast.LENGTH_SHORT).show()
            }
        }
    }

    // ---- over the picture -------------------------------------------------

    /** The station's own controls: what ☰ opens. */
    private fun openStation() {
        val grid = grid()
        for ((action, name) in STATION_PANEL) grid.add(name) { pressStation(action) }
        grid.add(getString(R.string.box_buttons), 3) { showBox() }
        for ((action, colour) in FASTEXT) grid.add("") { pressStation(action) }.apply {
            background = look(colour)
            contentDescription = action
        }
        grid.add(getString(R.string.settings), 3) { askForAddress(null) }
        openPanel(R.string.station_title, grid, Over.STATION)
    }

    /** The TV box's buttons, one level in from the station's. */
    private fun showBox() {
        val host = Station.host(this) ?: return
        io.execute {
            val names = Api.buttons(this, host)
            ui.post { if (started && over == Over.STATION) openBox(names) }
        }
    }

    private fun openBox(names: List<String>) {
        if (names.isEmpty()) {
            Toast.makeText(this, R.string.no_buttons, Toast.LENGTH_SHORT).show()
            return
        }
        val grid = grid()
        val shown = PANEL_ORDER.filter { it in names } +
            names.filter { it !in PANEL_ORDER && it !in ON_THE_REMOTE }
        for (name in shown) grid.add(name) { pressBox(name) }
        openPanel(R.string.box_title, grid, Over.BOX)
    }

    private fun grid() = GridLayout(this).apply { columnCount = 10 }

    private fun GridLayout.add(name: String, across: Int = 1, pressed: () -> Unit): Button =
        button(name, 14f, pressed).also {
            addView(it, GridLayout.LayoutParams(
                GridLayout.spec(GridLayout.UNDEFINED), GridLayout.spec(GridLayout.UNDEFINED, across))
                .apply { width = dp(84 * across); height = dp(44) })
        }

    private fun openPanel(title: Int, grid: GridLayout, kind: Over) {
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(PANEL)
            setPadding(dp(16), dp(8), dp(16), dp(12))
            addView(label(getString(title), 16f).apply { setPadding(dp(6), 0, 0, dp(4)) })
            addView(grid)
        }
        hideMessage.run()
        open(box, kind, FrameLayout.LayoutParams(WRAP, WRAP, Gravity.BOTTOM or Gravity.CENTER_HORIZONTAL)
            .apply { bottomMargin = dp(28) })
        grid.getChildAt(0)?.requestFocus()
    }

    private fun find() {
        say(getString(R.string.searching))
        io.execute {
            val found = StationFinder.find(this, Station.host(this))
            ui.post {
                if (!started) return@post
                if (found is StationFinder.Result.Found) {
                    Station.setHost(this, found.host)
                    closeOverlay()
                    play()
                } else {
                    askForAddress(null)
                }
            }
        }
    }

    /** As [find], but with the old address kept if nothing turns up: a station
     *  that is only restarting comes back by itself. */
    private fun findAgain() {
        say(getString(R.string.searching))
        io.execute {
            val found = StationFinder.find(this, Station.host(this))
            ui.post {
                if (!started) return@post
                if (found is StationFinder.Result.Found) Station.setHost(this, found.host)
                play()
            }
        }
    }

    private fun askForAddress(problem: String?) {
        val field = EditText(this).apply {
            setText(Station.host(this@MainActivity) ?: "")
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
        form(R.string.setup_title, problem ?: getString(R.string.setup_blurb), field, R.string.setup_save,
            button(getString(R.string.setup_find), 16f) { closeOverlay(); find() }) { typed ->
            val host = Station.normalise(typed)
            if (host.isNotEmpty()) io.execute {
                val ok = StationFinder.isStation(host, 4000, 4000)
                ui.post {
                    if (!started) return@post
                    if (ok) {
                        Station.setHost(this, host)
                        closeOverlay()
                        play()
                    } else {
                        askForAddress(getString(R.string.setup_bad, host))
                    }
                }
            }
        }
    }

    private fun askForCode(problem: Int = R.string.pair_blurb) {
        val host = Station.host(this) ?: return find()
        ui.removeCallbacks(retry)
        player?.stop()
        val field = EditText(this).apply {
            inputType = InputType.TYPE_CLASS_NUMBER
            filters = arrayOf(InputFilter.LengthFilter(6))
        }
        form(R.string.pair_title, getString(problem), field, R.string.pair_go,
            button(getString(R.string.settings), 16f) { askForAddress(null) }) { code ->
            if (code.length != 6) askForCode(R.string.pair_failed) else io.execute {
                val paired = Api.pair(this, host, code, "Fire TV " + Build.MODEL)
                ui.post {
                    if (!started) return@post
                    if (paired) {
                        closeOverlay()
                        play()
                    } else {
                        askForCode(R.string.pair_failed)
                    }
                }
            }
        }
    }

    private fun form(title: Int, blurb: String, field: EditText, go: Int, second: Button, done: (String) -> Unit) {
        field.apply {
            setSingleLine()
            imeOptions = EditorInfo.IME_ACTION_GO
            setTextColor(TEXT)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 26f)
        }
        // Enter reports itself on the way down and again on the way up, and the
        // station takes a pairing code only once.
        var sent = false
        val submit = {
            val typed = field.text.toString().trim()
            if (!sent && typed.isNotEmpty()) {
                sent = true
                // Fire OS's keyboard covers the whole form, and with it any answer.
                (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager)
                    .hideSoftInputFromWindow(field.windowToken, 0)
                done(typed)
            }
        }
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(PANEL)
            setPadding(dp(32), dp(24), dp(32), dp(24))
            addView(label(getString(title), 24f))
            addView(label(blurb, 16f).apply { setPadding(0, dp(8), 0, dp(12)) })
            addView(field, LinearLayout.LayoutParams(MATCH, WRAP))
            addView(button(getString(go), 16f) { submit() }, LinearLayout.LayoutParams(MATCH, WRAP))
            addView(second, LinearLayout.LayoutParams(MATCH, WRAP))
        }
        field.setOnEditorActionListener { _, _, _ -> submit(); true }
        hideMessage.run()
        // At the top: the on-screen keyboard takes the lower half.
        open(box, Over.FORM, FrameLayout.LayoutParams(dp(520), WRAP, Gravity.TOP or Gravity.CENTER_HORIZONTAL)
            .apply { topMargin = dp(28) })
        field.requestFocus()
    }

    private fun open(view: View, kind: Over, where: FrameLayout.LayoutParams) {
        closeOverlay()
        overlay = view
        over = kind
        root.addView(view, where)
    }

    private fun closeOverlay() {
        overlay?.let { root.removeView(it) }
        overlay = null
        over = Over.NOTHING
        root.requestFocus()
    }

    private fun label(words: String, size: Float) = TextView(this).apply {
        text = words
        setTextColor(TEXT)
        setTextSize(TypedValue.COMPLEX_UNIT_SP, size)
    }

    private fun button(words: String, size: Float, pressed: () -> Unit) = Button(this).apply {
        text = words
        isAllCaps = false
        isFocusable = true
        setSingleLine()
        setTextSize(TypedValue.COMPLEX_UNIT_SP, size)
        background = look(BUTTON)
        stateListAnimator = null
        setTextColor(ColorStateList(
            arrayOf(intArrayOf(android.R.attr.state_focused), intArrayOf()), intArrayOf(Color.BLACK, TEXT)))
        setPadding(dp(4), 0, dp(4), 0)
        setOnClickListener { pressed() }
    }

    /** The system's own buttons barely change when selected, which cannot be
     *  seen from a sofa: selected is white, and pressed is blue. */
    private fun look(base: Int): Drawable {
        fun shape(fill: Int, edge: Int) = InsetDrawable(GradientDrawable().apply {
            cornerRadius = dp(4).toFloat()
            setColor(fill)
            setStroke(dp(3), edge)
        }, dp(3))
        return StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_pressed), shape(ACCENT, Color.WHITE))
            addState(intArrayOf(android.R.attr.state_focused),
                shape(if (base == BUTTON) Color.WHITE else base, Color.WHITE))
            addState(intArrayOf(), shape(base, base))
        }
    }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    private companion object {
        val MATCH = ViewGroup.LayoutParams.MATCH_PARENT
        val WRAP = ViewGroup.LayoutParams.WRAP_CONTENT
        val TEXT = Color.rgb(0xE9, 0xE9, 0xF0)
        val BUTTON = Color.rgb(0x3A, 0x3A, 0x44)
        val ACCENT = Color.rgb(0x4E, 0xA1, 0xFF)
        val PANEL = Color.argb(0xE0, 0x10, 0x10, 0x14)

        /** Fire remote key to the TV box's button, by the station's name for it. */
        val BOX_KEYS = mapOf(
            KeyEvent.KEYCODE_DPAD_UP to "Up",
            KeyEvent.KEYCODE_DPAD_DOWN to "Down",
            KeyEvent.KEYCODE_DPAD_LEFT to "Left",
            KeyEvent.KEYCODE_DPAD_RIGHT to "Right",
            KeyEvent.KEYCODE_DPAD_CENTER to "OK",
            KeyEvent.KEYCODE_ENTER to "OK",
        )
        val TRANSPORT_KEYS = mapOf(
            KeyEvent.KEYCODE_MEDIA_PLAY to "Play",
            KeyEvent.KEYCODE_MEDIA_PAUSE to "Pause",
            KeyEvent.KEYCODE_MEDIA_REWIND to "Rew",
            KeyEvent.KEYCODE_MEDIA_FAST_FORWARD to "FF",
            KeyEvent.KEYCODE_CHANNEL_UP to "Ch+",
            KeyEvent.KEYCODE_CHANNEL_DOWN to "Ch-",
            KeyEvent.KEYCODE_GUIDE to "Guide",
        ) + (0..9).associate { KeyEvent.KEYCODE_0 + it to it.toString() }

        /** The station's controls by their names in remote_actions.py, laid out
         *  as on its phone remote (templates/remote.html). */
        val STATION_PANEL = listOf(
            "show_epg" to "Guide", "info" to "Info", "now_next" to "Now/Next",
            "show_teletext" to "Text", "toggle_subtitles" to "Subs", "return_to_schedule" to "Live TV",
            "channel_up" to "Ch +", "channel_down" to "Ch −", "volume_up" to "Vol +", "volume_down" to "Vol −",
        ) + (1..10).map { "digit_${it % 10}" to "${it % 10}" } + listOf(
            "epg_up" to "▲", "epg_down" to "▼", "epg_left" to "◀", "epg_right" to "▶", "select" to "OK",
            "play" to "Play", "pause" to "Pause", "stop" to "Stop",
            "mute_toggle" to "Mute", "standby_toggle" to "Standby")
        val FASTEXT = listOf(
            "fastext_red" to Color.rgb(0xC6, 0x28, 0x28), "fastext_green" to Color.rgb(0x2E, 0x7D, 0x32),
            "fastext_yellow" to Color.rgb(0xF9, 0xC8, 0x0E), "fastext_blue" to Color.rgb(0x15, 0x65, 0xC0))
        val STATION_KEYS = mapOf(
            KeyEvent.KEYCODE_MEDIA_PLAY to "play",
            KeyEvent.KEYCODE_MEDIA_PAUSE to "pause",
            KeyEvent.KEYCODE_MEDIA_REWIND to "seek_back",
            KeyEvent.KEYCODE_MEDIA_FAST_FORWARD to "seek_forward",
            KeyEvent.KEYCODE_CHANNEL_UP to "channel_up",
            KeyEvent.KEYCODE_CHANNEL_DOWN to "channel_down",
            KeyEvent.KEYCODE_GUIDE to "show_epg")

        val ON_THE_REMOTE = setOf("Up", "Down", "Left", "Right", "OK", "Channel")
        val PANEL_ORDER = listOf(
            "Guide", "Menu", "Exit", "Last", "Ch+", "Ch-", "Pg+", "Pg-", "Day-", "Day+",
            "1", "2", "3", "4", "5", "6", "7", "8", "9", "0",
            "DVR", "OnDemand", "Rec", "Restart", "Rew", "Play", "Pause", "FF", "Power")
    }
}
