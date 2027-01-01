//!HOOK MAIN
//!BIND HOOKED
//!DESC VHS shuttle — rolling head-switch noise bands, for fast forward/rewind

// What a tape looked like while it was WINDING with the picture up: not the
// steady wobble of vhs_sp/lp/ep, but several thick bands of torn, desaturated
// noise rolling steadily up the frame, because the heads are crossing tracks
// they were never meant to read at that speed.
//
// Applied only while the shuttle keys are held (DirectPlayout.tape_shuttle),
// replacing the speed's own shader and going back to it on play. That swap is
// free — glsl-shaders is a settable list at runtime, which is the whole reason
// tape mode costs nothing.
//
// The calibration lessons from the speed shaders all apply here and are
// documented in vhs_sp.glsl; the two that bite hardest are: work in PIXELS via
// HOOKED_pt, and use this hash rather than the obvious fract-multiply one,
// which aliases on integer inputs and drew stripes every hundred rows.
//
// NB mpv CACHES COMPILED SHADERS BY PATH. Editing this file and re-setting the
// same path silently keeps the old one — iterate under a new filename.

// How many noise bands are crossing the picture at once, and how fast they
// travel. Slow enough to read as mechanical rather than as a strobe.
#define BANDS 3.0
#define ROLL  0.35

float h21(vec2 p) {
    return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453);
}

vec4 hook() {
    vec2 uv = HOOKED_pos;
    vec2 px = HOOKED_pt;
    float t = float(frame);

    // ---- THE ROLLING BANDS. A repeating ramp down the frame, moving with
    // time: each band is a head-switch tear rather than a darkening, so it is
    // the DISPLACEMENT that carries the effect and the noise only decorates it.
    float phase = fract(uv.y * BANDS - t * ROLL * 0.02);
    float band = smoothstep(0.86, 1.0, phase);

    // Big sideways displacement inside a band — this is the one place a large
    // per-line shift belongs. Outside the bands the picture is only slightly
    // unsteady, which is what keeps it legible enough to find your place.
    float row = floor(uv.y / px.y);
    uv.x += (h21(vec2(row, floor(t))) - 0.5) * 90.0 * px.x * band;
    uv.x += sin(uv.y * 24.0 + t * 0.4) * 1.6 * px.x;

    // ---- Smear sideways harder than any play speed: a shuttled picture never
    // resolved detail.
    float s = 2.6 * px.x;
    vec4 c = HOOKED_tex(uv) * 0.44
           + HOOKED_tex(uv + vec2(s, 0.0)) * 0.28
           + HOOKED_tex(uv - vec2(s, 0.0)) * 0.28;

    // ---- Colour barely survives the wind, and goes altogether in the bands.
    float lum = dot(c.rgb, vec3(0.299, 0.587, 0.114));
    c.rgb = mix(c.rgb, vec3(lum), 0.35 + 0.5 * band);

    // ---- Noise: heavy inside the bands, present everywhere.
    c.rgb += (h21(uv / px + t) - 0.5) * (0.05 + 0.30 * band);

    // ---- Bright dashes tear along the band edges, as the heads cross.
    if (band > 0.35 && h21(vec2(row, floor(t * 1.7))) > 0.985) {
        float x0 = h21(vec2(row, 7.0));
        float w  = 0.05 + 0.12 * h21(vec2(row, 13.0));
        if (uv.x > x0 && uv.x < x0 + w) c.rgb += 0.35;
    }

    // Lifted blacks, as everywhere else on tape.
    c.rgb = c.rgb * 0.96 + 0.02;
    return c;
}
