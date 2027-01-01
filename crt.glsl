//!HOOK OUTPUT
//!BIND HOOKED
//!DESC retro CRT — scanlines + subtle vignette (GPU, cheap)
// A light CRT look for the direct-playback player: darkened alternate lines
// plus a gentle corner vignette. Runs on the GPU via mpv --glsl-shader, so it
// costs almost nothing and needs no re-encoding (unlike the old baked-in CRT).

vec4 hook() {
    vec4 c = HOOKED_tex(HOOKED_pos);

    // scanlines: darken every other output row
    float line = mod(floor(HOOKED_pos.y * HOOKED_size.y), 2.0);
    c.rgb *= (line < 1.0) ? 1.0 : 0.80;

    // subtle vignette toward the corners
    vec2 d = HOOKED_pos - vec2(0.5);
    c.rgb *= 1.0 - dot(d, d) * 0.30;

    return c;
}
