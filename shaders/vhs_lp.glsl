//!HOOK MAIN
//!BIND HOOKED
//!DESC VHS tape (LP) — tracking wobble, head-switch band, chroma bleed, fuzz

// A worn domestic tape, as a GPU shader. No re-encoding — a "recording" on this
// station is a reference to the source file plus a quality level, never a
// second copy.
//
// Hooks MAIN, not OUTPUT. "Cheap" was asserted rather than measured and it was
// wrong: at OUTPUT this runs over the whole 1920x1080 panel at the 50Hz display
// rate — 104 Mpx/s — on top of software H.264 decode (hwdec is off by
// configuration on this box), and it dropped 43% of frames. Measured on air
// 2026-08-12: 137 frames lost in 10.5s with it, 0 without.
//
// MAIN is the video plane at its own size and its own frame rate — 1280x720 at
// 29.97, 3.75x less work — which is also the more honest place for it: tape
// artefacts belong to the tape, and the television scales them up along with
// the picture, exactly as one did.
//
// GEN stands in for the recording speed: SP is a clean first generation, LP
// softer and noisier, EP a fourth-generation dub. One look with a dial on it,
// rather than three unrelated effects.
//
// Everything is measured in PIXELS via HOOKED_pt, not in fractions of the
// frame. The first version used fractions and a "few thousandths" of a 1920
// wide screen turned out to be forty pixels of chroma smear, which read as
// glitch art rather than as tape.
#define GEN 2.0

// NB the obvious fract(p * vec2(233.34, 851.73)) hash ALIASES on integer
// inputs: fed a scan-line number it repeats every fifty rows, so "random"
// dropouts landed on a regular grid and drew faint stripes every hundred lines
// — measured at exactly 100px apart before this was changed.
float h21(vec2 p) {
    return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453);
}

vec4 hook() {
    vec2 uv = HOOKED_pos;
    vec2 px = HOOKED_pt;            // one texel
    float t = float(frame);
    float g = GEN;

    // ---- TRACKING. The picture never sits quite still: a slow horizontal
    // breathe of a pixel or two, with a faint per-line jitter over it, worse
    // toward the bottom where a misaligned tape shows it first.
    // A slow whole-frame breathe, plus a SMOOTH wave down the picture. The
    // per-line random is deliberately sub-pixel: adjacent scan lines on a real
    // tape are very nearly aligned, and shifting them independently by a few
    // pixels combs every vertical edge into magenta and green stripes — which
    // is what the first calibration did and why EP looked like glitch art
    // rather than a fourth-generation dub.
    float breathe = sin(t * 0.031) * 1.2 * g * px.x;
    float wave = sin(uv.y * 38.0 + t * 0.21) * 0.7 * g * px.x;
    float jitter = (h21(vec2(floor(uv.y / px.y), floor(t))) - 0.5) * 0.5 * g * px.x;
    uv.x += breathe + wave + jitter * (0.35 + uv.y);

    // ---- HEAD-SWITCHING. The torn band across the last few lines where the
    // heads change over. The most recognisable thing about a VHS frame, and
    // what stops this reading as film grain.
    float band = smoothstep(0.985, 1.0, uv.y);
    uv.x += (h21(vec2(floor(uv.y / px.y), t)) - 0.5) * 40.0 * px.x * band;

    // ---- LUMA BANDWIDTH. VHS resolves ~240 lines across, so detail smears
    // sideways while staying sharp vertically. A couple of pixels at SP.
    float s = (1.0 + 1.6 * (g - 1.0)) * px.x;
    vec4 c = HOOKED_tex(uv) * 0.5
           + HOOKED_tex(uv + vec2(s, 0.0)) * 0.25
           + HOOKED_tex(uv - vec2(s, 0.0)) * 0.25;

    // ---- CHROMA BLEED. Colour carries far less bandwidth than luma, so it
    // lags right and runs past edges. Three pixels at SP, ten by EP — enough
    // to see on a red jumper, not enough to fringe every edge in magenta.
    float cb = (2.5 + 1.4 * (g - 1.0)) * px.x;
    vec4 l = HOOKED_tex(uv - vec2(cb, 0.0));
    c.r = mix(c.r, l.r, 0.22);
    c.b = mix(c.b, l.b, 0.15);

    // ---- FUZZ. Analogue noise, heavier in the shadows where the signal is
    // weakest.
    float lum = dot(c.rgb, vec3(0.299, 0.587, 0.114));
    c.rgb += (h21(uv / px + t) - 0.5) * 0.035 * g * (1.25 - lum);

    // ---- DROPOUTS: short bright DASHES from worn oxide, not the full-width
    // rows the first version drew — those read as scanlines and were the most
    // obviously wrong thing on screen.
    float row = floor(uv.y / px.y);
    if (h21(vec2(row, floor(t * 0.7))) > 0.9975) {
        float x0 = h21(vec2(row, 7.0));
        float w  = 0.02 + 0.05 * h21(vec2(row, 13.0));
        if (uv.x > x0 && uv.x < x0 + w) c.rgb += 0.22;
    }
    c.rgb += band * 0.06 * (h21(uv * 91.0 + t) - 0.5) * 4.0;

    // ---- Tape never gave you true black, and colour faded with each dub.
    c.rgb = mix(c.rgb, vec3(lum), 0.05 * (g - 1.0));
    c.rgb = c.rgb * (1.0 - 0.02 * g) + 0.012 * g;
    return c;
}
