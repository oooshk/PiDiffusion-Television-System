"""The picture look: safe settings, a shader only when one is needed, and the player told once."""
import re

import pytest

import direct_playout as dp
import picture_look as pl


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(pl, "_SHADER_DIR", tmp_path / "looks")


def test_nonsense_is_a_clean_picture():
    for raw in (None, [], {"look": "x", "colour": 4, "lines": [], "soft": "loud", "glow": float("nan")}):
        assert pl.tidy(raw) == pl.DEFAULTS
    assert pl.tidy({"soft": 900, "noise": -4})["soft"] == 100


def test_clean_and_black_and_white_cost_nothing():
    assert pl.shader(pl.of_look("off")) == "" == pl.shader(pl.of_look("mono"))
    assert pl.is_mono(pl.of_look("mono")) and not pl.is_mono(pl.of_look("colour_set"))


@pytest.mark.parametrize("look", [x["id"] for x in pl.LOOKS if x["id"] not in ("off", "mono")])
def test_each_look_is_whole(look):
    for s in (pl.of_look(look), pl.light(pl.of_look(look))):
        text = pl.shader(s)
        assert text.count("{") == text.count("}") and text.count("(") == text.count(")")
        assert not re.search(r"\b(None|nan|inf|True|False)\b", text)
        assert ("SMALL_tex" in text) == ("//!SAVE SMALL" in text)
    assert len(pl.shader_files(pl.of_look(look))) == 1


def test_the_american_faults_need_colour():
    us = pl.of_look("us_early")
    assert "frame" in pl.shader(us) and "fine" in pl.shader(us)
    for plain in (dict(us, colour="mono"), dict(us, lines="30"), pl.light(us)):
        assert "frame" not in pl.shader(plain) and "fine" not in pl.shader(plain)


def test_an_unreadable_setting_never_stops_the_picture(monkeypatch):
    monkeypatch.setattr(pl, "load", lambda n=None: {"lines": "?"})
    assert pl.for_player() == {"shaders": [], "saturation": 0}


def player(monkeypatch, look):
    m = object.__new__(dp.MpvIPC)
    told = []
    m.command = lambda *a, **k: told.append(a) or {"error": "success"}
    m.set = lambda *a, **k: told.append(a) or True
    monkeypatch.setattr(pl, "load", lambda n=None: pl.of_look(look))
    monkeypatch.setattr(pl, "is_fast", lambda p: bool(p) and "50" in p)
    return m, told


def test_the_player_is_told_only_of_a_change(monkeypatch):
    m, told = player(monkeypatch, "mono_405")
    m.look_apply("/a.mp4")
    first = len(told)
    m.look_apply("/b.mp4")
    assert first and len(told) == first
    m.look_apply("/50.mp4")             # a fast file has the light version
    assert len(told) > first


def test_the_tape_and_the_channel_are_both_worn(monkeypatch):
    m, told = player(monkeypatch, "mono_405")
    m.tape_shader = "/tape.glsl"
    m.look_apply("/a.mp4")
    assert "/tape.glsl" in str(told) and "look_" in str(told)
    del told[:]
    m.tape_shader = None
    m.look_apply("/a.mp4")
    assert told and "/tape.glsl" not in str(told)


def test_the_player_can_be_started(monkeypatch):
    """The whole of its command line, which nothing else here puts together."""
    m = object.__new__(dp.MpvIPC)
    m.__dict__.update(vars(dp.MpvIPC()))
    monkeypatch.setattr(pl, "load", lambda n=None: pl.of_look("mono_405"))
    args = m._mpv_args()
    assert args[0].endswith("mpv") and "--saturation=-100" in args
    assert any(a.startswith("--glsl-shaders-append=") for a in args)
    assert "--video-sync-max-audio-change=0.02" in args, "a film's music wavers at mpv's own"


def test_a_look_never_works_at_the_full_size_of_the_screen():
    """On the television that took 33 thousandths of a second of the 20 there are."""
    for x in pl.LOOKS:
        for s in (pl.of_look(x["id"]), pl.light(pl.of_look(x["id"]))):
            t = pl.shader(s)
            assert "OUTPUT" not in t
            assert t.count("//!HOOK MAIN") == t.count("//!WIDTH") == t.count("//!HEIGHT")
    for k, n in pl.LINES.items():
        if n and k != "30":
            assert pl.SIZE[k][1] % n == 0, k
    assert set(pl.SIZE) == set(pl.LINES)


def test_the_player_works_in_small_pictures():
    assert "--fbo-format=rgba8" in dp.MpvIPC()._mpv_args()


def test_a_slider_that_has_gone_is_forgotten():
    assert "mask" not in pl.tidy({"look": "colour_set", "mask": 20, "curve": 30})


def _logo(w=60, h=60):
    from PIL import Image
    im = Image.new("RGBA", (w, h))
    im.paste((130, 130, 130, 255), (10, 10, w - 10, h - 10))
    return im


def test_the_logo_is_left_alone_on_a_clean_channel():
    im = _logo()
    assert pl.on_logo(im, pl.of_look("off"), 57, 1080) is im


def test_a_black_and_white_channels_logo_is_only_made_grey():
    from PIL import Image
    red = Image.new("RGBA", (8, 8), (255, 0, 0, 120))
    assert pl.on_logo(red, pl.of_look("mono"), 0, 1080).getpixel((3, 3)) == (76, 76, 76, 120)


@pytest.mark.parametrize("top", [0, 57, 963])
def test_the_logos_lines_fall_where_the_pictures_do(top):
    import numpy as np
    s = pl.tidy({"lines": "625", "scanlines": 60})
    a = np.asarray(pl.on_logo(_logo(), s, top, 1080)).astype(float)
    rows = np.arange(15, 45)
    got = a[rows, 30, 0]
    dark = np.abs(((top + rows + 0.5) / 1080 * 288 % 1) * 2 - 1)       # as in the shader: 1 is between two lines
    assert got.max() - got.min() > 20
    assert np.corrcoef(got, dark)[0, 1] < -0.6
    assert a[0, 0, 3] == 0                                            # still see-through round it


@pytest.mark.parametrize("look", [x["id"] for x in pl.LOOKS])
def test_every_look_draws_a_logo(look):
    out = pl.on_logo(_logo(), pl.of_look(look), 57, 1080)
    assert (out.size, out.mode) == ((60, 60), "RGBA")
    r, g, b, a = out.getpixel((30, 30))
    assert a == 255 and max(r, g, b) > 40


@pytest.mark.parametrize("curve", [30, 60, 100])
@pytest.mark.parametrize("right,bottom", [(False, False), (True, True)])
def test_the_logo_bends_as_the_picture_does(curve, right, bottom):
    """Against a whole picture with the logo in it, bent by the shader's sums."""
    import numpy as np
    from PIL import Image
    px, py, pw, ph, k = 240, 0, 1440, 1080, curve / 100
    logo = _logo(60, 50)
    x, y = px + (pw - 60 - 57 if right else 57), py + (ph - 50 - 57 if bottom else 57)
    flat = Image.new("RGBA", (pw, ph))
    flat.paste(logo, (x - px, y - py))
    f = np.asarray(flat.convert("RGBa")).astype(float)[..., 3]
    dx, dy = (np.arange(pw) + .5) / pw - .5, ((np.arange(ph) + .5) / ph - .5)[:, None]
    qx, qy = dx + dx * (dy * dy * .32 * k - .018 * k), dy + dy * (dx * dx * .32 * k - .018 * k)
    bx, by = np.maximum(abs(qx) - .5 + .075 * k, 0) / (.075 * k), np.maximum(abs(qy) - .5 + .1 * k, 0) / (.1 * k)
    edge = np.clip((1 - bx * bx - by * by) * 22 * k, 0, 1)
    want = f[np.clip((qy + .5) * ph, 0, ph - 1).astype(int), np.clip((qx + .5) * pw, 0, pw - 1).astype(int)] * edge
    im, ax, ay = pl.bend(logo, pl.tidy({"curve": curve}), x, y, (px, py, pw, ph))
    got = np.zeros((ph, pw))
    got[ay - py:ay - py + im.height, ax - px:ax - px + im.width] = np.asarray(im)[..., 3]
    assert want.sum() > 0 and abs(got - want).sum() / want.sum() < 0.03
    assert pl.bend(logo, pl.of_look("off"), x, y, (px, py, pw, ph)) == (logo, x, y)
