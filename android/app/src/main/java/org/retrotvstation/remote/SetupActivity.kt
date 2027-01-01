package org.retrotvstation.remote

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.util.TypedValue
import android.view.Gravity
import android.view.ViewGroup
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import java.util.concurrent.Executors

/**
 * Where the station lives. Shown once on a fresh install, and reachable
 * afterwards by long-pressing the launcher icon or from the error screen.
 *
 * "Find station" exists because the Pi takes its address from DHCP: the
 * operator should not have to know the number, and should not be stranded when
 * the router hands out a different one after a power cut.
 */
class SetupActivity : Activity() {

    private lateinit var addressField: EditText
    private lateinit var status: TextView
    private lateinit var findButton: Button

    private val io = Executors.newSingleThreadExecutor()
    private val ui = Handler(Looper.getMainLooper())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        val pad = dp(24)
        val content = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad, pad, pad)
            setBackgroundColor(getColor(R.color.bg))

            addView(TextView(this@SetupActivity).apply {
                text = getString(R.string.setup_title)
                setTextColor(getColor(R.color.text))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 22f)
            })
            addView(TextView(this@SetupActivity).apply {
                text = getString(R.string.setup_blurb)
                setTextColor(getColor(R.color.muted))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                setPadding(0, dp(8), 0, dp(20))
            })

            addressField = EditText(this@SetupActivity).apply {
                hint = getString(R.string.setup_hint)
                setText(Station.host(this@SetupActivity) ?: "")
                setTextColor(getColor(R.color.text))
                setHintTextColor(getColor(R.color.muted))
                // A URI keyboard: digits, dots and colons to hand, and no
                // autocorrect trying to make words out of an IP address.
                inputType = InputType.TYPE_TEXT_VARIATION_URI
                setSingleLine()
            }
            addView(addressField, wide())

            findButton = Button(this@SetupActivity).apply {
                text = getString(R.string.setup_find)
                setOnClickListener { search() }
            }
            addView(findButton, wide(dp(16)))

            addView(Button(this@SetupActivity).apply {
                text = getString(R.string.setup_save)
                setOnClickListener { save() }
            }, wide(dp(8)))

            status = TextView(this@SetupActivity).apply {
                setTextColor(getColor(R.color.accent))
                setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
                gravity = Gravity.START
                setPadding(0, dp(18), 0, 0)
            }
            addView(status, wide())
        }

        setContentView(ScrollView(this).apply {
            setBackgroundColor(getColor(R.color.bg))
            addView(content)
        })
    }

    private fun search() {
        findButton.isEnabled = false
        status.setTextColor(getColor(R.color.muted))
        status.text = getString(R.string.setup_searching)
        // Whatever is in the box goes with it: a typed address is tried first
        // and on its own patient timeout. Sweeping past a correct answer and
        // then reporting "not found" is the worst thing this screen can do.
        val typed = addressField.text.toString()
        io.execute {
            val result = StationFinder.find(this, typed)
            ui.post {
                findButton.isEnabled = true
                when (result) {
                    is StationFinder.Result.Found -> {
                        addressField.setText(result.host)
                        status.setTextColor(getColor(R.color.accent))
                        status.text = getString(R.string.setup_found, result.host)
                    }
                    is StationFinder.Result.NotFound -> {
                        status.setTextColor(getColor(R.color.muted))
                        // Name the network actually searched. A phone on a
                        // guest SSID and a station that is switched off look
                        // exactly the same from here, and the operator is the
                        // only one who can tell them apart.
                        status.text = getString(
                            R.string.setup_not_found, result.localIp ?: "?")
                    }
                    is StationFinder.Result.NotOnLan -> {
                        status.setTextColor(getColor(R.color.muted))
                        status.text = getString(R.string.setup_mobile_data)
                    }
                    StationFinder.Result.NoNetwork -> {
                        status.setTextColor(getColor(R.color.muted))
                        status.text = getString(R.string.setup_no_wifi)
                    }
                }
            }
        }
    }

    private fun save() {
        val host = Station.normalise(addressField.text.toString())
        if (host.isEmpty()) {
            status.setTextColor(getColor(R.color.muted))
            status.text = getString(R.string.setup_empty)
            return
        }
        Station.setHost(this, host)
        // CLEAR_TOP rather than a plain start: coming back from the launcher
        // shortcut there is already a MainActivity behind this one, and two
        // stacked copies of the handset is a way to confuse yourself.
        startActivity(Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
        })
        finish()
    }

    private fun wide(topMargin: Int = 0) =
        LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT
        ).apply { setMargins(0, topMargin, 0, 0) }

    private fun dp(v: Int): Int = (v * resources.displayMetrics.density).toInt()

    override fun onDestroy() {
        io.shutdownNow()
        super.onDestroy()
    }
}
