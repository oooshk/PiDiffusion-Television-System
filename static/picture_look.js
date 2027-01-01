// Draws a still through the SAME shader the player uses (picture_look.shader),
// so the preview on the page is the filter itself and not a likeness of it.
(function () {
    const VERTEX = 'attribute vec2 a; varying vec2 v; uniform float flip; void main(){ v = a * 0.5 + 0.5; if (flip > 0.5) v.y = 1.0 - v.y; gl_Position = vec4(a, 0.0, 1.0); }';
    const PLAIN = 'vec4 hook() { return HOOKED_tex(HOOKED_pos); }';
    // The steps of a player shader: [{code, small, w, h}]
    function steps(text) {
        return (text || PLAIN).split(/^\/\/!HOOK MAIN$/m).filter(x => x.includes('hook()')).map(code => ({
            code, small: /^\/\/!SAVE SMALL$/m.test(code),
            w: +(/^\/\/!WIDTH (\d+)/m.exec(code) || [])[1], h: +(/^\/\/!HEIGHT (\d+)/m.exec(code) || [])[1] }));
    }
    const wrap = (code, mono) => `precision highp float; varying vec2 v; uniform sampler2D t; uniform sampler2D u; uniform vec2 target_size; uniform float random; uniform int frame;
#define HOOKED_pos v
#define SMALL_tex(p) texture2D(u, p)
vec4 HOOKED_tex(vec2 p) {
    vec4 c = texture2D(t, p);
    ${mono ? 'c.rgb = vec3(dot(c.rgb, vec3(0.299, 0.587, 0.114)));' : ''}
    return c;
}
${code}
void main() { gl_FragColor = hook(); }`;
    function program(gl, code) {
        const prog = gl.createProgram();
        for (const [kind, src] of [[gl.VERTEX_SHADER, VERTEX], [gl.FRAGMENT_SHADER, code]]) {
            const s = gl.createShader(kind);
            gl.shaderSource(s, src); gl.compileShader(s);
            if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
            gl.attachShader(prog, s); gl.deleteShader(s);
        }
        gl.bindAttribLocation(prog, 0, 'a'); gl.linkProgram(prog);
        return prog;
    }
    function texture(gl, unit, w, h, image) {
        const t = gl.createTexture();
        gl.activeTexture(gl.TEXTURE0 + unit); gl.bindTexture(gl.TEXTURE_2D, t);
        if (image) gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, image);
        else gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        for (const [k, x] of [[gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE], [gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE],
                              [gl.TEXTURE_MIN_FILTER, gl.LINEAR], [gl.TEXTURE_MAG_FILTER, gl.LINEAR]]) gl.texParameteri(gl.TEXTURE_2D, k, x);
        return t;
    }
    // Returns '' or what went wrong, in words.
    window.drawPictureLook = function (canvas, image, text, mono) {
        const gl = canvas._gl || (canvas._gl = canvas.getContext('webgl', { preserveDrawingBuffer: true }));
        if (!gl) return 'This browser cannot show the preview.';
        const made = [];
        try {
            gl.bindBuffer(gl.ARRAY_BUFFER, canvas._buf || (canvas._buf = gl.createBuffer()));
            gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
            gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
            made.push(['Texture', texture(gl, 0, 0, 0, image)]);
            // The look is drawn at its own size first and stretched after, as mpv does it.
            const all = steps(text), last = all[all.length - 1];
            if (last.w) all.push({ code: PLAIN, done: true });
            for (const st of all) {
                const prog = program(gl, wrap(st.code, mono && !st.done));
                made.push(['Program', prog]);
                gl.useProgram(prog);
                const at = k => gl.getUniformLocation(prog, k);
                gl.uniform1i(at('t'), 0); gl.uniform1i(at('u'), 1); gl.uniform1f(at('random'), 0.37); gl.uniform1i(at('frame'), 530);
                gl.uniform2f(at('target_size'), canvas.width, canvas.height);
                // The canvas is drawn bottom row first; the copies are not.
                gl.uniform1f(at('flip'), st.w ? 0 : 1);
                if (st.w) {
                    // Made on a spare unit: the picture and the small copy are still being read.
                    const unit = st.small ? 1 : 0, t = texture(gl, 2, st.w, st.h), fb = gl.createFramebuffer();
                    made.push(['Texture', t], ['Framebuffer', fb]);
                    gl.bindTexture(gl.TEXTURE_2D, null);
                    gl.bindFramebuffer(gl.FRAMEBUFFER, fb);
                    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, t, 0);
                    gl.viewport(0, 0, st.w, st.h); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
                    gl.bindFramebuffer(gl.FRAMEBUFFER, null); gl.activeTexture(gl.TEXTURE0 + unit); gl.bindTexture(gl.TEXTURE_2D, t);
                } else {
                    gl.viewport(0, 0, canvas.width, canvas.height); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
                }
            }
            return '';
        } catch (e) { return 'The preview could not be drawn: ' + e.message; } finally {
            for (const [k, x] of made) gl['delete' + k](x);
        }
    };
})();
