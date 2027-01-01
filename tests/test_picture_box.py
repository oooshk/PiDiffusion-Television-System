"""The box finder: a frame that is always there is zoomed to, a panel that comes and goes is not."""
import numpy as np
import pytest

import picture_box as pb

W, H, X, Y, BW, BH = 640, 360, 110, 30, 420, 300


def scenes(n=24, w=W, h=H, seed=1, contrast=1.0):
    """Smooth made-up pictures, each unlike the last."""
    rng = np.random.default_rng(seed)
    y, x = np.mgrid[:h, :w]
    out = []
    for _ in range(n):
        f = np.zeros((h, w))
        for _ in range(8):
            a, b, c = rng.uniform(-.03, .03, 2).tolist() + [rng.uniform(0, 6.3)]
            f += contrast * rng.uniform(10, 30) * np.sin(a * x + b * y + c)
        out.append(np.clip(f + contrast * rng.uniform(-55, 55) + 125, 0, 255).astype(np.uint8))
    return out


def boxed(surround):
    out = []
    for k, f in enumerate(scenes(w=BW, h=BH)):
        g = surround(k).astype(np.uint8).copy()
        g[Y:Y + BH, X:X + BW] = f
        out.append(g)
    return out


YY, XX = np.mgrid[:H, :W]


@pytest.mark.parametrize("surround", [
    lambda k: np.zeros((H, W)), lambda k: 90 + 40 * np.sin(XX / 25) * np.cos(YY / 30),
    lambda k: 120 + 60 * np.sin(XX / 40 + k * 1.7) + 30 * np.cos(YY / 30 + k)], ids=["black", "still", "animated"])
def test_a_boxed_picture_is_found(surround):
    crop, info = pb.find_box(boxed(surround), W, H)
    assert crop, info
    size, x, y = crop.split("+")
    w, h = map(int, size.split("x"))
    assert X <= int(x) <= X + 20 and Y <= int(y) <= Y + 20
    assert BW - 40 <= w <= BW and BH - 40 <= h <= BH


def with_panel(shots):
    """A question panel in the corner of some shots, as on Strike It Lucky."""
    fr = scenes(seed=3, contrast=0.4)
    for i, k in enumerate(np.random.default_rng(2).choice(len(fr), shots, False)):
        fr[k][32:188, 54:330] = 250 if i % 2 else 5
    return fr


def test_a_panel_in_some_shots_is_not_a_box(monkeypatch):
    fr = with_panel(11)
    assert pb.find_box(fr, W, H) == (None, {"why": "only in some shots"})
    monkeypatch.setattr(pb, "_holds", lambda *a: True)
    assert pb.find_box(fr, W, H)[0]                 # what it is that stops it


def test_an_ordinary_picture():
    assert pb.find_box(scenes(), W, H)[0] is None


def test_only_the_zoomed_ones_are_looked_at_again(tmp_path, monkeypatch):
    f = tmp_path / "a.mp4"
    f.write_bytes(b"0")
    old = "1:" + pb._stamp(str(f)).split(":", 1)[1]
    monkeypatch.setattr(pb, "_config", dict)
    for entry, known, crop in (({"stamp": old, "crop": None}, False, None), ({"stamp": old, "crop": None, "bars": None}, False, None),
                               ({"stamp": old, "crop": None, "bars": None, "rule": pb.BAR_RULE}, True, None),
                               ({"stamp": old, "crop": None, "bars": "6x6+1+0"}, True, "6x6+1+0"), ({"stamp": old, "crop": "8x8+0+0"}, False, None),
                               ({"stamp": pb._stamp(str(f)), "crop": "8x8+0+0"}, True, "8x8+0+0"),
                               ({"stamp": "1:5:5", "crop": None}, False, None)):
        monkeypatch.setattr(pb, "_cache", {str(f): entry})
        assert (pb.known(str(f)), pb.crop_for(str(f))) == (known, crop), entry


def barred(left=88, right=92, level=16, **k):
    out = []
    for f in scenes(n=pb.BAR_FRAMES, w=W - left - right, h=H, **k):
        g = np.random.default_rng(1).integers(0, level, (H, W)).astype(np.uint8)
        g[:, left:W - right] = f
        out.append(g)
    return out


def test_black_side_bars_are_taken_off():
    """No. 73 on ETV, 31 December 2026: a 4:3 picture in a 640x360 file."""
    size, x, y = pb.side_bars(barred(), W, H).split("+")
    w, h = map(int, size.split("x"))
    assert (h, int(y)) == (H, 0) and 88 <= int(x) <= 94 and 452 <= w <= 460
    assert int(x) + w <= W - 92
    # The same in a sharper file, and one with pixels that are not square.
    assert pb.side_bars(barred(), 1920, 1080).split("x")[1].startswith("1080+")
    assert pb.side_bars(barred(), 720, 576, 64 / 45)


def test_a_picture_a_little_wider_than_four_by_three():
    """Tiswas on ETV, 31 December 2026: 14:9 or so, and its logo hung off the side."""
    size, x, y = pb.side_bars(barred(left=39, right=41), W, H).split("+")
    assert 39 <= int(x) <= 44 and 552 <= int(size.split("x")[0]) <= 560


def test_a_badge_in_the_bar_does_not_hide_it():
    """Blockbusters: the uploader's mark is in the corner, over the black."""
    frames = barred()
    for f in frames:
        f[16:60, 580:620] = 200
    assert pb.side_bars(frames, W, H) == pb.side_bars(barred(), W, H)
    for f in frames:
        f[16:160, 580:620] = 200                    # as much as this is no badge
    assert pb.side_bars(frames, W, H) is None


def test_what_are_not_side_bars():
    bars = barred()
    one_wide_shot = bars[:-1] + scenes(n=1, seed=9)
    grey = [np.where((np.arange(W) < 88) | (np.arange(W) >= W - 92), 60, f).astype(np.uint8) for f in bars]
    black = [np.zeros((H, W), np.uint8)] * 12
    dim = [np.minimum(f, 30) for f in bars]
    for name, frames in (("full", scenes(n=12)), ("a wide shot", one_wide_shot), ("grey sides", grey), ("black", black),
                         ("too dark to say", dim), ("one side", barred(left=0, right=92)), ("uneven", barred(left=60, right=110)),
                         ("thin", barred(left=20, right=20))):
        assert pb.side_bars(frames, W, H) is None, name


def test_older_answers_are_kept_and_only_wide_files_are_opened(tmp_path, monkeypatch):
    f = tmp_path / "a.mp4"
    f.write_bytes(b"0")
    path, old = str(f), "1:" + pb._stamp(str(f)).split(":", 1)[1]
    monkeypatch.setattr(pb, "_CACHE_PATH", tmp_path / "c.json")
    monkeypatch.setattr(pb, "_config", dict)
    monkeypatch.setattr(pb, "detect", lambda *a: pytest.fail("looked for a box again"))
    shots = iter(barred())
    monkeypatch.setattr(pb, "_frame", lambda *a: next(shots))
    for shape, want in (((640, 480, 1.0, 1800.0), None), ((640, 360, 1.0, 1800.0), "+0")):
        monkeypatch.setattr(pb, "_cache", {path: {"stamp": old, "crop": None, "why": "no box"}})
        monkeypatch.setattr(pb, "_probe", lambda p, shape=shape: shape)
        got = pb.check(path)
        assert (got is None) if want is None else got.endswith(want)
        assert pb.known(path) and pb.crop_for(path) == got and pb._cache[path]["why"] == "no box"
    monkeypatch.setattr(pb, "_probe", lambda p: 1 / 0)           # cannot be read just now
    monkeypatch.setattr(pb, "_cache", {path: {"stamp": old, "crop": None, "why": "no box"}})
    assert pb.check(path) is None and pb.known(path) and pb._cache[path]["why"] == "no box"
