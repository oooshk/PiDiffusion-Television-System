//!HOOK MAIN
//!BIND HOOKED
//!WIDTH 960
//!HEIGHT 576
//!DESC scrambled channel: lines cut and slid sideways, and the colour gone wrong

// What a satellite channel looked like without its card: every line is cut somewhere
// along it and the two halves changed over. Now and then the lines nearly come right, so
// that something can be made out. Used by scrambler.py, and by the page's preview.
// One read of the picture for each point: it has to keep up with a film on a Pi 4.
float s21(vec2 p) {
    return fract(sin(dot(p, vec2(12.9898, 78.233))) * 43758.5453);
}

vec4 hook() {
    vec2 p = HOOKED_pos;
    float t = floor(mod(float(frame), 6000.0) * 0.5);       // it changes with every other picture
    float line = floor(p.y * 288.0);                        // as many lines as a field has
    float r = s21(vec2(line, mod(t, 89.0)));
    float band = s21(vec2(floor(p.y * 7.0 + t * 0.11), 3.0));    // bands of it drift down, some worse than others

    // How far out it is: a few lines stay put, most slide, and the bad bands are all over the place.
    float wild = step(0.42, band) * step(0.16, r);
    float slide = mix((r - 0.5) * 0.07, r, wild);
    float lean = 0.03 * sin(p.y * 9.0 + t * 0.23);
    float x = fract(p.x + slide + lean);
    vec3 c = HOOKED_tex(vec2(x, p.y)).rgb;

    // The colour needs the lines in their places. Mostly it is lost, and what is left is wrong.
    float y = dot(c, vec3(0.299, 0.587, 0.114));
    float turn = mod(line, 2.0) * 2.0 - 1.0;
    vec3 wrong = vec3(y) + (c.brg - vec3(y)) * 0.55 + vec3(0.07, -0.05, 0.08) * turn;
    c = mix(mix(c, vec3(y), 0.6), wrong, wild);

    // The join, and the dark line in between.
    c *= 1.0 - 0.75 * wild * step(x, 0.012);
    c *= 0.88 + 0.16 * step(0.5, fract(p.y * 288.0));
    return vec4(c, 1.0);
}
