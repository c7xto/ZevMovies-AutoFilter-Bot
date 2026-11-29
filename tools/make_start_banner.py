"""Generate the animated /start banner for Movie Hub as hand-drawn-style pixel art.

Scene: a little drive-in cinema at night beside a koi pond. Dithered night sky with
twinkling stars and a moon, a projector beam with drifting dust from the ticket booth,
a bulb-lit screen showing the MOVIE HUB wordmark, parked cars, paper lanterns, a stone
lantern, lily pads, two koi swimming laps, ripples, swaying reeds and fireflies.

Everything is drawn at 320x160 and upscaled x4 (nearest) so pixels stay crisp.
Every motion is periodic over the loop, so the video loops seamlessly.

Outputs (into assets/):
  movie_hub_start.mp4          1280x640 H.264 yuv420p, 12 fps, 8 s loop, no audio
  movie_hub_start_preview.gif  640x320 preview, loops
  movie_hub_start_poster.jpg   1280x640 still

Usage:  python tools/make_start_banner.py [--frames DIR] [--keep]
Needs Pillow, numpy and ffmpeg on PATH.
"""
import argparse
import math
import shutil
import subprocess
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets"
W, H, S = 320, 160, 4          # native size, upscale factor
FPS, N = 12, 96                # 8 s loop
TAU = 2 * math.pi
KEY = (255, 0, 255)            # transparent key for static layers

_B4 = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]])
YY, XX = np.mgrid[0:H, 0:W]
BT = (_B4[YY % 4, XX % 4] + 0.5) / 16.0          # ordered-dither threshold map

# screen geometry (outer frame, inner picture)
SX0, SY0, SX1, SY1 = 78, 11, 250, 77
IX0, IY0, IX1, IY1 = 82, 15, 246, 73
LENS = (48.0, 85.5)                               # projector port on the booth
FLICK = {13, 14, 41, 70, 71, 88}                  # projector flicker frames

# --------------------------------------------------------------------------- font
FONT = {
    "A": ".###.|#...#|#...#|#####|#...#|#...#|#...#", "B": "####.|#...#|#...#|####.|#...#|#...#|####.",
    "C": ".###.|#...#|#....|#....|#....|#...#|.###.", "D": "####.|#...#|#...#|#...#|#...#|#...#|####.",
    "E": "#####|#....|#....|####.|#....|#....|#####", "F": "#####|#....|#....|####.|#....|#....|#....",
    "G": ".###.|#...#|#....|#.###|#...#|#...#|.####", "H": "#...#|#...#|#...#|#####|#...#|#...#|#...#",
    "I": ".###.|..#..|..#..|..#..|..#..|..#..|.###.", "J": "..###|...#.|...#.|...#.|#..#.|#..#.|.##..",
    "K": "#...#|#..#.|#.#..|##...|#.#..|#..#.|#...#", "L": "#....|#....|#....|#....|#....|#....|#####",
    "M": "#...#|##.##|#.#.#|#.#.#|#...#|#...#|#...#", "N": "#...#|#...#|##..#|#.#.#|#..##|#...#|#...#",
    "O": ".###.|#...#|#...#|#...#|#...#|#...#|.###.", "P": "####.|#...#|#...#|####.|#....|#....|#....",
    "Q": ".###.|#...#|#...#|#...#|#.#.#|#..#.|.##.#", "R": "####.|#...#|#...#|####.|#.#..|#..#.|#...#",
    "S": ".####|#....|#....|.###.|....#|....#|####.", "T": "#####|..#..|..#..|..#..|..#..|..#..|..#..",
    "U": "#...#|#...#|#...#|#...#|#...#|#...#|.###.", "V": "#...#|#...#|#...#|#...#|#...#|.#.#.|..#..",
    "W": "#...#|#...#|#...#|#.#.#|#.#.#|#.#.#|.#.#.", "X": "#...#|#...#|.#.#.|..#..|.#.#.|#...#|#...#",
    "Y": "#...#|#...#|.#.#.|..#..|..#..|..#..|..#..", "Z": "#####|....#|...#.|..#..|.#...|#....|#####",
    ",": ".....|.....|.....|.....|.....|..#..|.#...", ".": ".....|.....|.....|.....|.....|.....|..#..",
    "-": ".....|.....|.....|.###.|.....|.....|.....",
}
TINY = {"O": "###|#.#|#.#|#.#|###", "P": "###|#.#|###|#..|#..",
        "E": "###|#..|##.|#..|###", "N": "##.|#.#|#.#|#.#|#.#"}


def glyph(ch, table=FONT):
    return np.array([[c == "#" for c in row] for row in table[ch].split("|")], bool)


def text_bitmap(s, scale=1, gap=1, space=3, table=FONT):
    h = len(table[next(c for c in s if c != " ")].split("|"))
    parts = []
    for ch in s:
        parts.append(np.zeros((h, space), bool) if ch == " " else glyph(ch, table))
        parts.append(np.zeros((h, gap), bool))
    m = np.hstack(parts[:-1])
    return np.kron(m, np.ones((scale, scale), bool)).astype(bool)


def place(bmp, x, y):
    m = np.zeros((H, W), bool)
    m[y:y + bmp.shape[0], x:x + bmp.shape[1]] = bmp
    return m


# ---------------------------------------------------------------------- primitives
def px(img, x, y, c):
    x, y = int(math.floor(x)), int(math.floor(y))
    if 0 <= x < W and 0 <= y < H:
        img[y, x] = c


def rect(img, x0, y0, x1, y1, c):            # inclusive
    img[max(y0, 0):min(y1 + 1, H), max(x0, 0):min(x1 + 1, W)] = c


def rmask(x0, y0, x1, y1):
    return (XX >= x0) & (XX <= x1) & (YY >= y0) & (YY <= y1)


def line(img, x0, y0, x1, y1, c):
    x0, y0, x1, y1 = (int(round(v)) for v in (x0, y0, x1, y1))
    dx, dy = abs(x1 - x0), -abs(y1 - y0)
    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
    err = dx + dy
    while True:
        px(img, x0, y0, c)
        if x0 == x1 and y0 == y1:
            return
        e2 = 2 * err
        if e2 >= dy:
            err += dy
            x0 += sx
        if e2 <= dx:
            err += dx
            y0 += sy


def ell(cx, cy, rx, ry):
    return ((XX + 0.5 - cx) / rx) ** 2 + ((YY + 0.5 - cy) / ry) ** 2 <= 1.0


def dil(m, diag=False):
    d = m.copy()
    d[1:] |= m[:-1]; d[:-1] |= m[1:]; d[:, 1:] |= m[:, :-1]; d[:, :-1] |= m[:, 1:]
    if diag:
        d[1:, 1:] |= m[:-1, :-1]; d[1:, :-1] |= m[:-1, 1:]
        d[:-1, 1:] |= m[1:, :-1]; d[:-1, :-1] |= m[1:, 1:]
    return d


def sh(m, dx, dy):
    """Shift a mask by (dx, dy) without wrap."""
    o = np.zeros_like(m)
    hh, ww = m.shape
    o[max(dy, 0):hh + min(dy, 0), max(dx, 0):ww + min(dx, 0)] = \
        m[max(-dy, 0):hh + min(-dy, 0), max(-dx, 0):ww + min(-dx, 0)]
    return o


def mix(img, m, c, k):
    img[m] = (img[m] * (1 - k) + np.asarray(c, float) * k).astype(np.uint8)


def glow(img, cx, cy, r, c, a, k):
    """Dithered soft light around (cx, cy), computed in a local window."""
    x0, x1 = max(int(cx - r), 0), min(int(cx + r) + 1, W)
    y0, y1 = max(int(cy - r), 0), min(int(cy + r) + 1, H)
    if x0 >= x1 or y0 >= y1:
        return
    yy, xx = np.mgrid[y0:y1, x0:x1]
    alpha = a * np.clip(1 - np.hypot(xx + 0.5 - cx, yy + 0.5 - cy) / r, 0, 1)
    sub = img[y0:y1, x0:x1]
    mix(sub, BT[y0:y1, x0:x1] < alpha, c, k)


def shaded_ell(img, cx, cy, rx, ry, base, light, dark, outline=None, hi=None):
    m = ell(cx, cy, rx, ry)
    if outline is not None:
        img[dil(m) & ~m] = outline
    nx, ny = (XX + 0.5 - cx) / rx, (YY + 0.5 - cy) / ry
    dot = -(nx * 0.6 + ny * 0.8)                     # moonlight from upper left
    img[m] = base
    img[m & ((dot > 0.45) | ((dot > 0.2) & (BT < 0.5)))] = light
    img[m & ((dot < -0.5) | ((dot < -0.25) & (BT < 0.5)))] = dark
    if hi is not None:
        img[m & (dot > 0.78)] = hi
    return m


def vgrad(mask, pal, y0, y1, img):
    pal = np.array(pal, np.uint8)
    v = np.clip((YY - y0) / max(y1 - y0, 1), 0, 1) * (len(pal) - 1)
    i = np.floor(v).astype(int)
    i2 = np.minimum(i + 1, len(pal) - 1)
    col = np.where((BT < v - i)[..., None], pal[i2], pal[i])
    img[mask] = col[mask]


def keyed():
    img = np.zeros((H, W, 3), np.uint8)
    img[:] = KEY
    return img


def paste(img, layer):
    m = np.any(layer != np.array(KEY, np.uint8), axis=-1)
    img[m] = layer[m]


def shore_y():
    x = np.arange(W)
    return (127 + np.round(1.5 * np.sin(x * 0.045 + 0.5) + 1.2 * np.sin(x * 0.12 + 2))).astype(int)


YS = shore_y()
POND = YY > YS[XX]


# ------------------------------------------------------------------ static: back
SKY = [(9, 10, 28), (13, 16, 40), (19, 23, 56), (27, 31, 74), (38, 40, 92), (52, 50, 108),
       (70, 60, 120), (92, 70, 126)]


def build_back():
    img = np.zeros((H, W, 3), np.uint8)
    vgrad(np.ones((H, W), bool), SKY, 0, 100, img)
    # moon with dithered halo and craters
    mx, my, mr = 36, 25, 9.5
    glow(img, mx, my, 32, (140, 140, 196), 0.6, 0.3)
    glow(img, mx, my, 18, (190, 188, 224), 0.75, 0.3)
    m = ell(mx, my, mr, mr)
    img[m] = (246, 238, 204)
    img[m & ~ell(mx - 2.5, my - 2.5, mr, mr)] = (212, 202, 166)
    for cx, cy, r in [(33, 22, 2.3), (39.5, 29, 1.7), (40.5, 20.5, 1.2), (31, 29, 1.1)]:
        c = ell(cx, cy, r, r) & m
        img[c] = (224, 214, 178)
        img[c & ~sh(c, 0, 1)] = (204, 194, 160)        # top inner shadow
    # thin cloud wisps
    for cx, cy, rx in [(70, 34, 22), (218, 6, 26), (300, 18, 18), (150, 4, 14)]:
        w = ell(cx, cy, rx, 1.6) | ell(cx + rx * 0.4, cy - 1.5, rx * 0.5, 1.4)
        mix(img, w & (BT < 0.55), (90, 86, 140), 0.45)
    sky = np.ones((H, W), bool)
    x = np.arange(W)
    hf = 86 + 4 * np.sin(x * 0.023 + 0.8) + 3 * np.sin(x * 0.061 + 2.1) + 1.5 * np.sin(x * 0.17)
    far = YY >= hf[XX]
    img[far] = (30, 30, 68)
    img[far & ~sh(far, 0, 1)] = (50, 46, 92)
    sky &= ~far
    hn = 94 + 3 * np.sin(x * 0.04 + 3) + 2 * np.sin(x * 0.11)
    near = YY >= hn[XX]
    img[near] = (21, 23, 52)
    img[near & ~sh(near, 0, 1)] = (34, 34, 72)
    sky &= ~near
    rng = np.random.default_rng(4)
    xs = 0
    while xs < W:
        h = int(rng.integers(6, 14))
        yb = int(hn[min(xs, W - 1)]) + 2
        for r in range(h):
            hw = int(round(0.32 * r + (r % 3) * 0.45))
            y = yb - h + r
            rect(img, xs - hw, y, xs + hw, y, (14, 16, 38))
            sky[y, max(xs - hw, 0):min(xs + hw + 1, W)] = False
        xs += int(rng.integers(5, 10))
    # glow of the lit screen on the sky
    dx = np.maximum(np.maximum(SX0 - XX, XX - SX1), 0)
    dy = np.maximum(np.maximum(SY0 - YY, YY - SY1), 0)
    d = np.hypot(dx, dy)
    mix(img, (d > 0) & ((1 - BT) < 0.5 * np.clip(1 - d / 18, 0, 1)), (150, 120, 160), 0.3)
    return img, sky


# ------------------------------------------------------------------- static: mid
def thick_mask(pts, r0, r1):
    m = np.zeros((H, W), bool)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        n = int(max(abs(x1 - x0), abs(y1 - y0)) * 2) + 2
        for t in np.linspace(0, 1, n):
            r = r0 + (r1 - r0) * t
            m |= ell(x0 + (x1 - x0) * t, y0 + (y1 - y0) * t, r, r)
    return m


def edged(img, m, base, light, dark, outline):
    img[dil(m, True) & ~m] = outline
    img[m] = base
    img[m & ~sh(m, 1, 0)] = light
    img[m & ~sh(m, -1, 0)] = dark


def car(img, cx, by, body, shade, light, glows):
    m = np.zeros((H, W), bool)
    for y in range(by - 9, by - 1):
        inset = 1 if y in (by - 9, by - 2) else 0
        m[y, cx - 14 + inset:cx + 14 - inset] = True
    for j, y in enumerate(range(by - 15, by - 9)):
        hw = 8 + j * 0.6
        m[y, int(cx - hw):int(cx + hw)] = True
    img[dil(m, True) & ~m] = (12, 10, 18)
    img[m] = body
    img[m & ~sh(m, 0, 1)] = light                                   # rim light from screen
    img[m & (YY == by - 9)] = shade
    img[m & (YY >= by - 4)] = shade
    win = m & (YY >= by - 14) & (YY <= by - 11) & (np.abs(XX + 0.5 - cx) <= 6 + (YY - by + 14) * 0.6)
    img[win] = (34, 38, 66)
    for hx in (cx - 4, cx + 3):
        img[win & ell(hx, by - 11.5, 1.8, 2.0)] = (14, 12, 22)        # heads of the audience
    img[win & (XX - cx == by - YY - 8)] = (88, 88, 128)              # glass streak
    rect(img, cx - 14, by - 3, cx + 13, by - 3, (150, 154, 170))        # bumper
    rect(img, cx - 2, by - 6, cx + 1, by - 5, (220, 210, 150))           # plate
    for tx in (cx - 13, cx + 10):
        rect(img, tx, by - 7, tx + 2, by - 6, (236, 62, 54))
        px(img, tx + 1, by - 7, (255, 170, 150))
        glows.append((tx + 1.5, by - 6.5, 4.5, (255, 60, 50), 0.7, 0.4))
    for wx in (cx - 12, cx + 8):
        rect(img, wx, by - 1, wx + 3, by, (14, 12, 18))


def build_mid():
    img, glows = keyed(), []
    # ground: field lit softly by the screen
    g = YY >= 100
    vgrad(g, [(28, 54, 44), (22, 44, 37), (17, 34, 30), (14, 28, 26)], 100, 128, img)
    pool = (((XX - 165) / 95.0) ** 2 + ((YY - 101) / 9.0) ** 2)
    mix(img, g & (BT < 0.55 * np.clip(1 - pool, 0, 1)), (90, 96, 100), 0.35)
    rng = np.random.default_rng(9)
    for _ in range(170):
        x, y = int(rng.integers(0, W)), int(rng.integers(101, 127))
        c = (36, 66, 50) if rng.random() < 0.5 else (12, 26, 24)
        px(img, x, y, c)
        px(img, x, y - 1, c)
    # hedge along the back of the field
    for x in range(0, W, 5):
        r = 2.2 + (x * 7 % 5) * 0.25
        m = ell(x, 100, r + 1, r)
        img[m] = (18, 34, 34)
        img[m & ~sh(m, 0, 1)] = (30, 52, 46)
    # screen legs (scaffold towers) and frame
    for lx in (92, 229):
        for x in (lx, lx + 7):
            rect(img, x, SY1, x + 1, 104, (44, 36, 52))
            rect(img, x, SY1, x, 104, (68, 58, 76))
        for k, y in enumerate(range(SY1 + 1, 104, 6)):
            a, b = (lx + 1, lx + 7) if k % 2 == 0 else (lx + 7, lx + 1)
            line(img, a, y, b, min(y + 6, 104), (40, 32, 48))
    fr = rmask(SX0, SY0, SX1, SY1)
    img[dil(fr, True) & ~fr] = (12, 9, 18)
    img[fr] = (48, 40, 60)
    img[fr & (YY == SY0)] = (88, 76, 100)
    img[fr & ((YY == SY1) | (XX == SX1))] = (30, 24, 38)
    img[rmask(IX0 - 1, IY0 - 1, IX1 + 1, IY1 + 1)] = (16, 12, 22)
    # tree on the right
    trunk = thick_mask([(292, 127), (289, 98), (281, 74)], 3.2, 1.6) | thick_mask([(289, 98), (302, 70)], 2.0, 1.2) \
        | thick_mask([(285, 84), (270, 70)], 1.4, 0.9)
    edged(img, trunk, (48, 33, 33), (74, 52, 46), (30, 20, 24), (10, 8, 14))
    for x, y in [(290, 112), (291, 104), (288, 118), (292, 120)]:
        px(img, x, y, (30, 20, 24))
    for cx, cy, rx, ry in [(316, 26, 11, 9), (288, 34, 11, 8), (304, 40, 14, 10), (276, 48, 11, 8),
                           (314, 54, 11, 9), (294, 57, 13, 8), (268, 63, 9, 7), (306, 68, 9, 6),
                           (281, 68, 8, 5), (262, 74, 6, 5)]:
        shaded_ell(img, cx, cy, rx, ry, (24, 46, 52), (40, 76, 74), (15, 29, 37), (8, 14, 22), (64, 108, 94))
    # booth: roof, projection room, striped awning, ticket window
    roof = np.zeros((H, W), bool)
    for j, y in enumerate(range(72, 80)):
        roof[y, 10 - j:49 + j] = True
    img[dil(roof, True) & ~roof] = (16, 9, 15)
    img[roof] = (124, 42, 46)
    img[roof & (YY <= 73)] = (166, 68, 62)
    img[roof & (YY == 79)] = (82, 26, 34)
    wall = rmask(8, 80, 50, 117)
    img[dil(wall, True) & ~wall & (YY > 79)] = (14, 9, 14)
    img[wall] = (98, 66, 54)
    img[wall & (YY % 3 == 2)] = (76, 50, 43)
    img[wall & (XX == 8)] = (122, 86, 66)
    img[wall & (XX == 50)] = (64, 42, 38)
    rect(img, 41, 81, 49, 89, (14, 9, 14))
    rect(img, 42, 82, 48, 88, (24, 18, 28))
    rect(img, 44, 83, 48, 87, (60, 56, 66))
    for k, x in enumerate(range(4, 55, 4)):
        c, cs = ((200, 60, 56), (150, 40, 42)) if k % 2 == 0 else ((238, 228, 210), (186, 172, 160))
        rect(img, x, 90, x + 3, 95, c)
        rect(img, x, 90, x + 3, 90, cs)
        rect(img, x + 1, 96, x + 2, 96, c)
    rect(img, 13, 98, 34, 110, (58, 38, 34))
    winm = rmask(14, 99, 33, 109)
    vgrad(winm, [(255, 220, 140), (250, 190, 104), (232, 156, 82)], 99, 109, img)
    att = winm & (ell(23.5, 104.5, 3.0, 3.2) | ell(23.5, 111, 6, 3.5))
    img[att] = (110, 62, 46)
    img[att & ell(23.5, 103.2, 3.0, 2.0)] = (62, 34, 30)              # attendant's hair
    rect(img, 12, 110, 35, 111, (146, 104, 72))
    rect(img, 12, 110, 35, 110, (186, 140, 96))
    rect(img, 35, 98, 51, 106, (14, 9, 14))
    rect(img, 36, 99, 50, 105, (26, 16, 28))
    rect(img, 7, 117, 51, 118, (40, 26, 28))
    rect(img, 28, 70, 29, 71, (64, 60, 70))                              # reel mount
    glows.append((24, 119, 16, (255, 190, 110), 0.6, 0.25))
    glows.append((23.5, 104, 13, (255, 200, 120), 0.45, 0.25))
    # cars facing the screen and speaker posts
    for x in (146, 189):
        rect(img, x, 106, x, 119, (52, 48, 60))
        rect(img, x - 1, 105, x + 1, 107, (70, 66, 80))
    car(img, 124, 120, (44, 112, 116), (30, 78, 84), (86, 164, 160), glows)
    car(img, 168, 122, (140, 44, 56), (96, 28, 40), (190, 84, 90), glows)
    car(img, 211, 120, (206, 184, 140), (160, 138, 100), (240, 224, 186), glows)
    # pond water
    vgrad(POND, [(36, 60, 96), (26, 47, 80), (19, 37, 65), (14, 29, 53), (10, 21, 42)], 126, 160, img)
    img[POND & ~sh(POND, 0, 1)] = (10, 18, 28)                          # dark bank line
    for _ in range(34):                                                 # faint water sheen lines
        x, y = int(rng.integers(0, W)), int(rng.integers(131, 159))
        rect(img, x, y, x + int(rng.integers(3, 9)), y, (30, 52, 86) if y < 145 else (20, 38, 64))
    return img, glows


# ----------------------------------------------------------------- static: front
LOTUS = ["..a.a..", ".abacb.", "abbybba", ".cbbbc.", "..ccc.."]
BUD = [".a.", "aba", "cbc", ".c."]
LCOL = {"a": (255, 196, 214), "b": (238, 120, 160), "c": (178, 66, 108), "y": (255, 214, 90)}


def sprite(img, rows, x, y, cols):
    for j, row in enumerate(rows):
        for i, ch in enumerate(row):
            if ch in cols:
                px(img, x + i, y + j, cols[ch])


def build_front():
    img = keyed()
    # lily pads
    pads = [(36, 143, 9, 3.4, 0.6, "lotus"), (132, 150, 7, 2.8, 2.4, None), (142, 136, 5.5, 2.2, 4.0, "bud"),
            (234, 153, 9, 3.4, 3.6, "lotus"), (262, 140, 6.5, 2.6, 5.2, "lotus"), (178, 157, 6, 2.3, 1.2, None),
            (64, 157, 5, 2.0, 2.0, None)]
    for cx, cy, rx, ry, na, fl in pads:
        m = ell(cx, cy, rx, ry)
        ang = np.arctan2((YY + 0.5 - cy) / ry, (XX + 0.5 - cx) / rx)
        notch = (np.abs(np.angle(np.exp(1j * (ang - na)))) < 0.32)
        m &= ~notch
        img[dil(m) & ~m & POND] = (10, 30, 30)
        nx, ny = (XX + 0.5 - cx) / rx, (YY + 0.5 - cy) / ry
        dot = -(nx * 0.6 + ny * 0.8)
        img[m] = (46, 112, 66)
        img[m & ((dot > 0.4) | ((dot > 0.15) & (BT < 0.5)))] = (82, 152, 82)
        img[m & (dot < -0.45)] = (28, 76, 50)
        img[m & (dot > 0.8)] = (130, 190, 110)
        if fl == "lotus":
            sprite(img, LOTUS, int(cx) - 3, int(cy) - 4, LCOL)
        elif fl == "bud":
            sprite(img, BUD, int(cx) - 1, int(cy) - 3, LCOL)
    # shore pebbles, leaving gaps where the grass meets the water
    rng = np.random.default_rng(21)
    x = -3
    while x < W + 4:
        rx, ry = rng.uniform(3, 6), rng.uniform(1.8, 2.8)
        warm = rng.random() < 0.35
        base = (104, 96, 96) if warm else (88, 92, 108)
        light = (140, 132, 128) if warm else (126, 130, 146)
        y = YS[min(max(int(x), 0), W - 1)] + 0.5
        shaded_ell(img, x, y, rx, ry, base, light, (56, 56, 72), (16, 16, 26))
        x += rx * 2 + (rng.uniform(4, 14) if rng.random() < 0.35 else rng.uniform(-1, 2))
    shaded_ell(img, 16, 129, 11, 4.5, (84, 88, 104), (124, 128, 144), (52, 54, 70), (16, 16, 26), (160, 162, 176))
    shaded_ell(img, 298, 130, 15, 5, (84, 88, 104), (124, 128, 144), (52, 54, 70), (16, 16, 26), (160, 162, 176))
    # stone lantern (toro), a nod to the aquarium
    parts = [(291, 123, 304, 126), (295, 113, 300, 122), (292, 111, 303, 112), (293, 104, 302, 110)]
    roofw = [(99, 6), (100, 10), (101, 14), (102, 18), (103, 18)]
    m = np.zeros((H, W), bool)
    for x0, y0, x1, y1 in parts:
        m |= rmask(x0, y0, x1, y1)
    for y, w in roofw:
        m |= rmask(298 - w // 2, y, 297 + w // 2, y)
    m |= rmask(297, 96, 298, 98) | rmask(296, 97, 299, 97)
    m |= rmask(288, 101, 288, 101) | rmask(307, 101, 307, 101)          # upturned roof tips
    img[dil(m, True) & ~m] = (20, 20, 30)
    img[m] = (118, 120, 132)
    img[m & ~sh(m, 1, 0)] = (156, 158, 170)
    img[m & ~sh(m, -1, 0)] = (78, 80, 94)
    img[m & ~sh(m, 0, -1)] = (78, 80, 94)
    img[m & ~sh(m, 0, 1)] = (156, 158, 170)
    rect(img, 296, 105, 299, 109, (40, 30, 30))                          # window (lit per frame)
    # grass tufts along the bank
    for _ in range(46):
        x = int(rng.integers(0, W))
        y = YS[x] - 1
        for b in range(int(rng.integers(2, 4))):
            h = int(rng.integers(2, 5))
            lean = int(rng.integers(-1, 2))
            for j in range(h):
                px(img, x + b + (lean if j >= h - 1 else 0), y - j, (36, 80, 54) if j < h - 1 else (64, 120, 72))
    return img


# ------------------------------------------------------------------- the title card
def build_title():
    img = keyed()
    cx = (IX0 + IX1 + 1) // 2
    mv, hb = text_bitmap("MOVIE", 3, 1), text_bitmap("HUB", 3, 1)
    total = mv.shape[1] + 12 + hb.shape[1]
    x0, y0 = cx - total // 2, 31
    white, gold = place(mv, x0, y0), place(hb, x0 + mv.shape[1] + 12, y0)
    allm = white | gold
    big = dil(allm, True)
    img[sh(big, 1, 1) & ~big] = (8, 5, 14)
    img[big & ~allm] = (24, 14, 32)
    r = YY - y0
    band = np.where(r < 7, 0, np.where(r < 14, 1, 2))
    band = np.where(((r == 6) | (r == 13)) & (BT < 0.5), band + 1, band)
    wc = np.array([(255, 255, 255), (232, 232, 244), (196, 200, 224), (196, 200, 224)], np.uint8)
    gc = np.array([(255, 234, 156), (245, 197, 66), (210, 144, 36), (210, 144, 36)], np.uint8)
    img[white] = wc[band][white]
    img[gold] = gc[band][gold]
    top = allm & ~sh(allm, 0, 1)
    img[top & gold] = (255, 248, 214)
    # NOW SHOWING with little stars, gold rule, tagline
    ns = text_bitmap("NOW SHOWING")
    nx = cx - ns.shape[1] // 2
    img[place(ns, nx, 20)] = (196, 150, 74)
    for sx in (nx - 7, nx + ns.shape[1] + 5):
        for dx, dy in [(0, 0), (-1, 0), (1, 0), (0, -1), (0, 1)]:
            px(img, sx + dx, 23 + dy, (196, 150, 74))
        px(img, sx, 23, (255, 230, 150))
    for x in range(cx - 46, cx + 46):
        if abs(x - cx) > 5:
            px(img, x, 56, (150, 110, 46) if (x // 2) % 2 else (196, 146, 60))
    for dx, dy in [(0, -2), (-1, -1), (0, -1), (1, -1), (-2, 0), (-1, 0), (0, 0), (1, 0), (2, 0),
                   (-1, 1), (0, 1), (1, 1), (0, 2)]:
        px(img, cx + dx - 0.5, 56 + dy, (245, 197, 66) if abs(dx) + abs(dy) < 2 else (210, 144, 36))
    tg = text_bitmap("SEND A TITLE, GET THE FILE")
    tx = cx - tg.shape[1] // 2
    t = place(tg, tx, 61)
    img[sh(t, 0, 1) & ~t] = (12, 8, 18)
    img[t] = (224, 218, 238)
    return img, (x0, y0, total)


# --------------------------------------------------------------------------- koi
K = 0.66  # vertical foreshortening of the pond plane


def stadium(cx, cy_screen, ls, r, n=3000):
    """Racetrack path in pond-plane coordinates, resampled by arc length."""
    cy = cy_screen / K
    per = 2 * ls + TAU * r / 2 * 2
    a = np.linspace(0, per, n, endpoint=False)
    u, v = np.zeros(n), np.zeros(n)
    s1, s2, s3 = ls, ls + math.pi * r, 2 * ls + math.pi * r
    m = a < s1
    u[m], v[m] = cx - ls / 2 + a[m], cy + r
    m = (a >= s1) & (a < s2)
    th = (a[m] - s1) / r
    u[m], v[m] = cx + ls / 2 + r * np.sin(th), cy + r * np.cos(th)
    m = (a >= s2) & (a < s3)
    u[m], v[m] = cx + ls / 2 - (a[m] - s2), cy - r
    m = a >= s3
    th = (a[m] - s3) / r
    u[m], v[m] = cx - ls / 2 - r * np.sin(th), cy - r * np.cos(th)
    return u, v, a, per


def path_at(path, a):
    u, v, s, per = path
    a = np.mod(a, per)
    ss = np.r_[s, per]
    return np.interp(a, ss, np.r_[u, u[0]]), np.interp(a, ss, np.r_[v, v[0]])


KOI_R = 1.3 * np.array([1.9, 2.7, 3.3, 3.7, 3.9, 3.9, 3.8, 3.6, 3.4, 3.1, 2.9, 2.6, 2.3, 2.0, 1.8, 1.6,
                        1.4, 1.25, 1.1, 1.0, 0.95, 0.9])
KOI_STEP = 1.3


def kohaku(i, side):
    red = ((i >= 2) & (i <= 6)) | ((i >= 9) & (i <= 13) & (side > 0)) | ((i >= 15) & (i <= 16) & (side < 0))
    return red


KOIS = [
    dict(path=stadium(192, 144, 52, 12), laps=-1, off=0.0, ph=0.0, dph=0.3,
         base=(244, 240, 232), shade=(196, 194, 200), spot=(222, 66, 48), spot_shade=(166, 40, 36), pat=kohaku),
    dict(path=stadium(82, 144, 40, 12), laps=1, off=0.35, ph=1.7, dph=2.4,
         base=(248, 178, 58), shade=(198, 118, 30), spot=(238, 108, 40), spot_shade=(180, 70, 30),
         pat=lambda i, side: i <= 3),
]


def draw_koi(img, f, k):
    L = len(KOI_R)
    ah = (f / N * k["laps"] + k["off"]) * k["path"][3]
    sgn = 1 if k["laps"] > 0 else -1
    a = ah - sgn * np.arange(L) * KOI_STEP
    pu, pv = path_at(k["path"], a)
    fu, fv = path_at(k["path"], a + sgn * 0.7)
    bu, bv = path_at(k["path"], a - sgn * 0.7)
    tu, tv = fu - bu, fv - bv
    tl = np.hypot(tu, tv) + 1e-9
    tu, tv = tu / tl, tv / tl
    nu, nv = -tv, tu
    i = np.arange(L)
    wag = 2.0 * (i / L) ** 1.6 * np.sin(TAU * i / 10.0 - TAU * 16 * f / N + k["ph"])
    pu, pv = pu + nu * wag, pv + nv * wag
    # local window
    x0, x1 = int(pu.min()) - 8, int(pu.max()) + 9
    y0, y1 = int(pv.min() * K) - 6, int(pv.max() * K) + 7
    x0, y0, x1, y1 = max(x0, 0), max(y0, 0), min(x1, W), min(y1, H)
    yy, xx = np.mgrid[y0:y1, x0:x1]
    qu, qv = xx + 0.5, (yy + 0.5) / K
    D = np.hypot(qu[..., None] - pu, qv[..., None] - pv) - KOI_R
    idx = D.argmin(-1)
    body = D.min(-1) < 0
    side = tu[idx] * (qv - pv[idx]) - tv[idx] * (qu - pu[idx])
    # fins (translucent): pectorals at i=5, forked tail at the end
    fins = np.zeros_like(body)
    flap = 0.35 * math.sin(TAU * 8 * f / N + k["ph"])
    for s in (-1, 1):
        bx, by = pu[5] + s * nu[5] * 4.0, pv[5] + s * nv[5] * 4.0
        du = -tu[5] * 0.75 + s * nu[5] * (0.65 + flap)
        dv = -tv[5] * 0.75 + s * nv[5] * (0.65 + flap)
        dl = math.hypot(du, dv)
        du, dv = du / dl, dv / dl
        rel_u, rel_v = qu - bx, qv - by
        al = np.clip(rel_u * du + rel_v * dv, 0, 5.0)
        fins |= np.hypot(rel_u - al * du, rel_v - al * dv) < 1.6
    du, dv = pu[-1] - pu[-4], pv[-1] - pv[-4]
    dl = math.hypot(du, dv) + 1e-9
    du, dv = du / dl, dv / dl
    rel_u, rel_v = qu - pu[-1], qv - pv[-1]
    al = rel_u * du + rel_v * dv
    pr = np.abs(-rel_u * dv + rel_v * du)
    fins |= (al >= -0.5) & (al <= 8.0) & (pr <= 1.0 + al * 0.85) & ~((al > 5.0) & (pr < (al - 5.0) * 1.2))
    fins &= ~body
    water = POND[y0:y1, x0:x1]
    sub = img[y0:y1, x0:x1]
    depth = 0.12 + 0.12 * math.sin(TAU * f / N + k["dph"])
    wcol = np.array((20, 38, 64), float)

    def dim(c):
        return tuple(int(v) for v in np.asarray(c, float) * (1 - depth) + wcol * depth)

    outline = dil(body) & ~body & ~fins & water
    sub[outline] = (9, 18, 32)
    fm = fins & water
    sub[fm] = (sub[fm] * 0.4 + np.array(dim((236, 238, 246)), float) * 0.6).astype(np.uint8)
    sub[fm & (BT[y0:y1, x0:x1] < 0.3)] = dim((250, 250, 255))
    spot = k["pat"](idx, side)
    bm = body & water
    top = body & ~sh(body, 0, 1)
    bot = body & ~sh(body, 0, -1)
    sub[bm & ~spot] = dim(k["base"])
    sub[bm & spot] = dim(k["spot"])
    sub[bm & bot & ~spot] = dim(k["shade"])
    sub[bm & bot & spot] = dim(k["spot_shade"])
    sub[bm & top & ~spot] = dim((255, 255, 250))
    sub[bm & top & spot] = dim(tuple(min(255, c + 40) for c in k["spot"]))
    for s in (-1, 1):                                                       # eyes
        ex, ey = pu[1] + s * nu[1] * 2.5, (pv[1] + s * nv[1] * 2.5) * K
        px(img, ex, ey, (24, 16, 22))


# ------------------------------------------------------------------ animated bits
def setup_stars(sky):
    rng = np.random.default_rng(11)
    stars = []
    while len(stars) < 78:
        x, y = int(rng.integers(0, W)), int(rng.integers(0, 92))
        if not sky[y, x] or (SX0 - 3 <= x <= SX1 + 3 and SY0 - 3 <= y <= SY1 + 3) or math.hypot(x - 36, y - 25) < 19:
            continue
        r = rng.random()
        kind = 0 if r < 0.68 else (1 if r < 0.9 else 2)
        stars.append((x, y, kind, int(rng.integers(1, 5)), rng.uniform(0, TAU)))
    return stars


STAR_LV = [(58, 64, 110), (120, 128, 182), (192, 198, 238), (255, 252, 240)]


def draw_stars(img, f, stars, sky):
    for x, y, kind, k, ph in stars:
        b = 0.5 + 0.5 * math.sin(TAU * k * f / N + ph)
        if kind == 0:
            lv = int(b * 2.99)
        elif kind == 1:
            lv = 1 + int(b * 2.99)
        else:
            lv = 3
            arm = 1 + (b > 0.55) + (b > 0.85)
            for d in range(1, arm + 1):
                c = STAR_LV[max(2 - d, 0) if b > 0.55 else 0]
                for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d)):
                    if 0 <= y + dy < H and 0 <= x + dx < W and sky[y + dy, x + dx]:
                        img[y + dy, x + dx] = c
        if sky[y, x]:
            img[y, x] = STAR_LV[lv]
    if 56 <= f < 64:                                                        # one shooting star per loop
        t = (f - 56) / 7
        hx, hy = 318 - 48 * t, 4 + 18 * t
        trail = [(255, 255, 250), (220, 222, 255), (170, 172, 226), (130, 132, 196), (96, 98, 160), (70, 72, 130)]
        fade = 1 if f < 62 else 2
        for j, c in enumerate(trail[: len(trail) - (fade - 1) * 3]):
            x, y = int(hx + j * 2.0), int(hy - j * 0.75)
            if 0 <= x < W and 0 <= y < H and sky[y, x]:
                img[y, x] = c


def setup_beam():
    t1, t2 = (79.0, 13.0), (79.0, 76.0)
    u = (XX + 0.5 - LENS[0]) / (t1[0] - LENS[0])
    top = LENS[1] + u * (t1[1] - LENS[1])
    bot = LENS[1] + u * (t2[1] - LENS[1])
    v = (YY + 0.5 - top) / np.maximum(bot - top, 1e-6)
    inside = (u > 0) & (u <= 1) & (v >= 0) & (v <= 1)
    a1 = (0.85 - 0.3 * u) * (0.78 + 0.22 * np.cos(TAU * v * 2.0))
    a2 = np.where((np.abs(v - 0.5) < 0.2) & (u < 0.7), 0.6 * (1 - u / 0.7), 0)
    rays = np.zeros_like(u, bool)
    for vr in (0.12, 0.38, 0.66, 0.9):
        rays |= np.abs(v - vr) < 0.045
    a2 = np.maximum(a2, np.where(rays, 0.75 - 0.35 * u, 0))
    masks = {}
    for fl in (1.0, 0.82):
        masks[fl] = (inside & (BT < a1 * fl), inside & (BT < a2 * fl))
    rng = np.random.default_rng(5)
    motes = [(rng.random(), rng.uniform(0.08, 0.92), rng.uniform(0, TAU), int(rng.integers(1, 3)),
              rng.uniform(0, TAU), int(rng.integers(2, 6))) for _ in range(20)]
    return masks, motes, (t1, t2)


def draw_beam(img, f, beam):
    masks, motes, (t1, t2) = beam
    fl = 0.82 if f in FLICK else 1.0
    m1, m2 = masks[fl]
    mix(img, m1, (255, 232, 190), 0.45)
    mix(img, m2, (255, 240, 210), 0.32)
    for u0, v0, ph, k, ph2, kb in motes:
        u = (u0 + f / N) % 1.0
        v = v0 + 0.05 * math.sin(TAU * k * f / N + ph)
        b = (0.5 + 0.5 * math.sin(TAU * kb * f / N + ph2)) * math.sin(math.pi * u)
        if b < 0.25:
            continue
        x = LENS[0] + u * (t1[0] - LENS[0])
        y = LENS[1] + u * ((t1[1] + v * (t2[1] - t1[1])) - LENS[1])
        px(img, x, y, (255, 248, 222) if b > 0.6 else (200, 184, 160))


SCR = [(50, 40, 68), (42, 34, 58), (34, 27, 48), (27, 21, 39), (21, 16, 31)]


def draw_screen(img, f, title, scr_v):
    v = scr_v + (0.6 if f in FLICK else 0.0)
    pal = np.array(SCR, np.uint8)
    v = np.clip(v, 0, len(SCR) - 1)
    i = np.floor(v).astype(int)
    i2 = np.minimum(i + 1, len(SCR) - 1)
    sl = (slice(IY0, IY1 + 1), slice(IX0, IX1 + 1))
    img[sl] = np.where((BT[sl] < (v - i))[..., None], pal[i2], pal[i])
    rng = np.random.default_rng(1000 + f)                                   # film grain
    for _ in range(6):
        x, y = int(rng.integers(IX0, IX1 + 1)), int(rng.integers(IY0, IY1 + 1))
        img[y, x] = (70, 60, 88) if rng.random() < 0.6 else (14, 10, 22)
    if f % 16 in (5, 6):
        x = int(np.random.default_rng(f // 16).integers(IX0 + 6, IX1 - 6))
        for y in range(IY0, IY1 + 1):
            if (y + f) % 3:
                img[y, x] = (62, 52, 78)
    paste(img, title[0])
    x0, y0, total = title[1]
    for sx, sy, ph in ((x0 + total + 1, y0 - 2, 0), (x0 - 2, y0 + 19, 28), (x0 + 63, y0 - 3, 60)):
        a = (f - ph) % 48
        if a < 6:
            size = (0, 1, 2, 2, 1, 0)[a]
            for d in range(1, size + 1):
                for dx, dy in ((d, 0), (-d, 0), (0, d), (0, -d)):
                    px(img, sx + dx, sy + dy, (255, 226, 140) if d == size else (255, 246, 200))
            px(img, sx, sy, (255, 255, 240))


def bulb_positions():
    pts = []
    for x in range(80, 248, 6):
        pts.append((x, SY0 + 1))
    for y in range(SY0 + 7, SY1 - 2, 6):
        pts.append((SX1 - 2, y))
    for x in range(246, 79, -6):
        pts.append((x, SY1 - 2))
    for y in range(SY1 - 8, SY0 + 2, -6):
        pts.append((SX0 + 1, y))
    return pts


BULBS = bulb_positions()


def draw_bulbs(img, f):
    for j, (x, y) in enumerate(BULBS):
        if (j + f // 2) % 3 == 0:
            rect(img, x - 1, y - 1, x + 2, y + 2, (104, 76, 64))
            rect(img, x, y, x + 1, y + 1, (255, 228, 140))
            px(img, x, y, (255, 252, 226))
        else:
            rect(img, x, y, x + 1, y + 1, (112, 80, 52))


def draw_reel(img, f):
    cx, cy, r = 28.5, 61.0, 8.6
    m = shaded_ell(img, cx, cy, r, r, (172, 174, 190), (214, 216, 228), (112, 112, 130), (14, 12, 22))
    img[m & ~ell(cx, cy, r - 1.2, r - 1.2)] = (128, 128, 146)
    th = TAU * f / N
    for j in range(5):
        a = th + TAU * j / 5
        hx, hy = cx + 4.4 * math.cos(a), cy + 4.4 * math.sin(a)
        img[ell(hx, hy, 1.9, 1.9) & m] = (26, 22, 40)
    img[ell(cx, cy, 1.6, 1.6)] = (96, 96, 112)
    px(img, cx, cy, (20, 16, 28))


def draw_neon(img, f):
    on = (f % 48) not in (20, 22, 23)
    c = (255, 104, 176) if on else (96, 44, 74)
    x = 36
    for ch in "OPEN":
        g = glyph(ch, TINY)
        for j, i in zip(*np.nonzero(g)):
            img[100 + j, x + i] = c
        x += 4
    if on:
        glow(img, 43.5, 102.5, 10, (255, 90, 170), 0.5, 0.3)
    glow(img, LENS[0] - 1, LENS[1], 5, (255, 240, 200), 0.95 if f not in FLICK else 0.6, 0.55)
    px(img, 46, 85, (255, 250, 230))


LANT_A, LANT_B, LANT_SAG = (288.0, 72.0), (251.0, 66.0), 7.0
LANT = [(0.16, (214, 62, 52), (255, 142, 92), (150, 36, 40), 0.0), (0.40, (238, 136, 52), (255, 200, 112), (176, 86, 30), 1.9),
        (0.64, (214, 62, 52), (255, 142, 92), (150, 36, 40), 3.1), (0.86, (238, 136, 52), (255, 200, 112), (176, 86, 30), 4.4)]


def string_pt(t):
    return (LANT_A[0] + (LANT_B[0] - LANT_A[0]) * t,
            LANT_A[1] + (LANT_B[1] - LANT_A[1]) * t + LANT_SAG * 4 * t * (1 - t))


def draw_lanterns(img, f):
    prev = string_pt(0)
    for j in range(1, 41):
        p = string_pt(j / 40)
        line(img, prev[0], prev[1], p[0], p[1], (34, 26, 32))
        prev = p
    for t, c, lc, dc, ph in LANT:
        sx, sy = string_pt(t)
        sx, sy = int(round(sx)), int(round(sy))
        sw = int(round(1.0 * math.sin(TAU * 2 * f / N + ph)))
        top = sy + 3
        line(img, sx, sy, sx + sw, top - 1, (40, 30, 34))
        cx = sx + sw
        glow(img, cx + 0.5, top + 3.5, 8, (255, 160, 90), 0.55, 0.3)
        rect(img, cx - 1, top, cx + 1, top, (60, 30, 32))
        for k, w in enumerate((5, 5, 5, 5)):
            y = top + 1 + k
            rect(img, cx - 2, y, cx + 2, y, c)
            px(img, cx - 2, y, dc)
            px(img, cx + 2, y, dc)
            px(img, cx, y, lc)
        px(img, cx - 1, top + 2, lc)
        rect(img, cx - 1, top + 5, cx + 1, top + 5, (60, 30, 32))
        px(img, cx, top + 6, c)


def draw_reflections(img, f):
    d = np.clip((YY - 128) / 32.0, 0, 1)
    wob = 2.5 * np.sin(TAU * (YY * 0.11 + 2 * f / N))
    val = np.sin((XX + wob) * 0.55 + ROWPH[YY])
    dash = POND & (YY > YS[XX] + 1) & (YY % 2 == 0) & (val > 0.8 + 0.17 * d)
    near = d < 0.45
    for x0, x1, cn, cf in [(92, 236, (122, 104, 100), (64, 62, 90)), (29, 44, (176, 176, 160), (96, 100, 122)),
                           (14, 33, (176, 134, 84), (100, 84, 74)), (256, 284, (176, 96, 62), (104, 66, 60)),
                           (294, 302, (210, 156, 88), (124, 92, 66))]:
        m = dash & (XX >= x0) & (XX <= x1)
        img[m & near] = cn
        img[m & ~near] = cf
    sp = POND & (XX >= 96) & (XX <= 232) & (val > 0.995) & (d < 0.3)
    img[sp] = (255, 220, 150)


ROWPH = np.random.default_rng(77).uniform(0, TAU, H)
RIPPLES = [(60, 154, 0), (118, 141, 12), (252, 148, 24), (206, 135, 36), (160, 156, 6)]


def draw_ripples(img, f):
    for cx, cy, ph in RIPPLES:
        a = ((f - ph) % 48) / 48
        rx = 1.5 + 9 * a
        for j in range(48):
            th = TAU * j / 48
            x, y = int(cx + rx * math.cos(th)), int(cy + rx * 0.42 * math.sin(th))
            if 0 <= x < W and 0 <= y < H and POND[y, x] and y > YS[x] + 1 and BT[y, x] < 1 - a:
                img[y, x] = (img[y, x] * 0.45 + np.array((84, 116, 156)) * 0.55).astype(np.uint8)


def setup_reeds():
    rng = np.random.default_rng(31)
    reeds = []
    for x in list(range(0, 30, 2)) + list(range(306, 320, 2)) + [276, 279, 282]:
        bx = x + int(rng.integers(0, 2))
        by = YS[min(bx, W - 1)] + 1
        h = int(rng.integers(12, 27))
        reeds.append((bx, by, h, rng.uniform(-3, 3), rng.uniform(1.0, 2.6), int(rng.integers(1, 3)),
                      rng.uniform(0, TAU), rng.random() < 0.22))
    return reeds


def draw_reeds(img, f, reeds):
    for bx, by, h, lean, amp, k, ph, cat in reeds:
        sway = amp * math.sin(TAU * k * f / N + ph)
        for j in range(h + 1):
            fr = j / h
            x = bx + lean * fr + sway * fr * fr
            c = (28, 70, 48) if fr < 0.4 else ((58, 122, 72) if fr < 0.85 else (104, 164, 92))
            px(img, x, by - j, c)
            if fr < 0.3:
                px(img, x + 1, by - j, (22, 56, 40))
        if cat:
            x = bx + lean + sway
            for j in range(4):
                px(img, x, by - h + 1 + j, (112, 70, 42))
                px(img, x + 1, by - h + 1 + j, (84, 50, 32) if j else (150, 100, 60))
            px(img, x, by - h - 1, (58, 122, 72))


def setup_flies():
    rng = np.random.default_rng(41)
    zones = [(20, 112, 18, 8), (60, 104, 14, 6), (266, 92, 16, 10), (300, 112, 12, 8), (150, 128, 40, 4),
             (240, 120, 16, 6), (100, 102, 14, 5), (310, 80, 8, 10), (14, 86, 10, 8), (200, 130, 26, 3),
             (40, 124, 12, 3), (276, 116, 8, 5)]
    return [(cx, cy, ax, ay, int(rng.integers(1, 3)), int(rng.integers(1, 3)), rng.uniform(0, TAU),
             rng.uniform(0, TAU), int(rng.integers(2, 5)), rng.uniform(0, TAU)) for cx, cy, ax, ay in zones]


def draw_flies(img, f, flies):
    for cx, cy, ax, ay, k1, k2, p1, p2, kb, pb in flies:
        x = cx + ax * math.sin(TAU * k1 * f / N + p1)
        y = cy + ay * math.sin(TAU * k2 * f / N + p2)
        b = math.sin(TAU * kb * f / N + pb)
        if b < 0.1:
            continue
        if b > 0.6:
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                xi, yi = int(x) + dx, int(y) + dy
                if 0 <= xi < W and 0 <= yi < H:
                    img[yi, xi] = (img[yi, xi] * 0.5 + np.array((170, 214, 90)) * 0.5).astype(np.uint8)
        px(img, x, y, (238, 255, 156) if b > 0.5 else (150, 180, 80))


def draw_toro(img, f):
    b = 0.5 + 0.5 * math.sin(TAU * 3 * f / N) * math.sin(TAU * 5 * f / N + 1)
    glow(img, 297.5, 107, 13, (255, 190, 100), 0.45 + 0.1 * b, 0.3)
    rect(img, 296, 105, 299, 109, (255, 214, 120) if b > 0.35 else (250, 192, 98))
    rect(img, 296, 105, 299, 105, (255, 240, 180))
    rect(img, 297, 105, 298, 109, (255, 236, 160) if b > 0.35 else (255, 214, 120))


# --------------------------------------------------------------------------- main
def setup():
    back, sky = build_back()
    mid, glows = build_mid()
    front = build_front()
    title = build_title()
    cx, cy = (IX0 + IX1) / 2, (IY0 + IY1) / 2
    yy, xx = np.mgrid[IY0:IY1 + 1, IX0:IX1 + 1]
    dd = np.hypot((xx + 0.5 - cx) / ((IX1 - IX0) / 2), (yy + 0.5 - cy) / ((IY1 - IY0) / 2))
    scr_v = np.clip((dd - 0.15) / 1.05, 0, 1) * (len(SCR) - 1.4)
    return dict(back=back, sky=sky, mid=mid, glows=glows, front=front, title=title, scr_v=scr_v,
                stars=setup_stars(sky), beam=setup_beam(), reeds=setup_reeds(), flies=setup_flies())


def render(f, st):
    img = st["back"].copy()
    draw_stars(img, f, st["stars"], st["sky"])
    draw_beam(img, f, st["beam"])
    paste(img, st["mid"])
    for g in st["glows"]:
        glow(img, *g)
    draw_screen(img, f, st["title"], st["scr_v"])
    draw_bulbs(img, f)
    draw_reel(img, f)
    draw_neon(img, f)
    draw_lanterns(img, f)
    draw_reflections(img, f)
    draw_ripples(img, f)
    for k in KOIS:
        draw_koi(img, f, k)
    paste(img, st["front"])
    draw_toro(img, f)
    draw_reeds(img, f, st["reeds"])
    draw_flies(img, f, st["flies"])
    return img


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--frames", help="directory for frame PNGs (default: temp dir)")
    ap.add_argument("--keep", action="store_true", help="keep frames")
    ap.add_argument("--poster-frame", type=int, default=20)
    args = ap.parse_args()
    fdir = Path(args.frames) if args.frames else Path(tempfile.mkdtemp(prefix="banner_"))
    fdir.mkdir(parents=True, exist_ok=True)
    OUT.mkdir(exist_ok=True)
    st = setup()
    for f in range(N):
        im = Image.fromarray(render(f, st))
        im.save(fdir / f"n{f:03d}.png")
        big = im.resize((W * S, H * S), Image.NEAREST)
        big.save(fdir / f"f{f:03d}.png")
        if f == args.poster_frame:
            big.save(OUT / "movie_hub_start_poster.jpg", quality=93, subsampling=0)
    ff = ["ffmpeg", "-y", "-loglevel", "error", "-framerate", str(FPS)]
    subprocess.run(ff + ["-i", str(fdir / "f%03d.png"), "-an", "-c:v", "libx264", "-preset", "veryslow",
                         "-tune", "animation", "-crf", "17", "-g", str(N),
                         "-vf", "scale=out_color_matrix=bt709:out_range=tv:flags=neighbor,format=yuv420p",
                         "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
                         "-movflags", "+faststart", str(OUT / "movie_hub_start.mp4")], check=True)
    subprocess.run(ff + ["-i", str(fdir / "n%03d.png"), "-vf",
                         "scale=iw*2:ih*2:flags=neighbor,split[a][b];[a]palettegen=max_colors=256:stats_mode=full[p];"
                         "[b][p]paletteuse=dither=none:diff_mode=rectangle",
                         "-loop", "0", str(OUT / "movie_hub_start_preview.gif")], check=True)
    if not args.keep:
        shutil.rmtree(fdir, ignore_errors=True)
    for name in ("movie_hub_start.mp4", "movie_hub_start_preview.gif", "movie_hub_start_poster.jpg"):
        p = OUT / name
        print(f"{name}: {p.stat().st_size / 1024:.0f} KB")


if __name__ == "__main__":
    main()
