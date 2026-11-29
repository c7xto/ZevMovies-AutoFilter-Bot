"""ZevMovies profile picture (option G2): gold-rim cinema badge with clapperboard and ZM.

Outputs (in assets/):
  movie_hub_avatar.png           2048x2048 still (rendered at 4096, box-downsampled)
  movie_hub_avatar.mp4           800x800 H.264 yuv420p, 30 fps, 4 s seamless loop, no audio
                                 (frame 0 == the still: Telegram uses it as the static fallback)
  movie_hub_avatar_preview.gif   320x320 preview of the loop

Shapes are signed-distance fields in a 640-unit design space with analytic anti-aliasing.
Needs numpy and ffmpeg on PATH (no Pillow). Run:  python tools/make_avatar.py
"""
import math
import struct
import subprocess
import zlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets"
C = 320.0                       # design-space centre (canvas is 640 units)
FPS, SECONDS = 30, 4
NF = FPS * SECONDS
GOLD = (245, 197, 66)
WHITE = (246, 244, 252)
SLATE = (28, 24, 36)


# ------------------------------------------------------------------ SDF primitives
def circ(px, py, cx, cy, r):
    return np.hypot(px - cx, py - cy) - r


def rrect(px, py, cx, cy, hw, hh, r):
    qx, qy = np.abs(px - cx) - hw + r, np.abs(py - cy) - hh + r
    return np.hypot(np.maximum(qx, 0), np.maximum(qy, 0)) + np.minimum(np.maximum(qx, qy), 0) - r


def seg(px, py, ax, ay, bx, by, r):
    ex, ey = bx - ax, by - ay
    t = np.clip(((px - ax) * ex + (py - ay) * ey) / (ex * ex + ey * ey), 0, 1)
    return np.hypot(px - ax - t * ex, py - ay - t * ey) - r


def rot(px, py, cx, cy, deg):
    a = math.radians(deg)
    dx, dy = px - cx, py - cy
    return math.cos(a) * dx + math.sin(a) * dy, -math.sin(a) * dx + math.cos(a) * dy


def ellipse(px, py, cx, cy, rx, ry):
    k0 = np.hypot((px - cx) / rx, (py - cy) / ry)
    k1 = np.hypot((px - cx) / rx ** 2, (py - cy) / ry ** 2)
    return k0 * (k0 - 1) / np.maximum(k1, 1e-6)


def poly(px, py, pts):
    d = np.full(px.shape, np.inf, np.float32)
    s = np.ones(px.shape, np.float32)
    for i in range(len(pts)):
        (ax, ay), (bx, by) = pts[i], pts[i - 1]
        ex, ey, wx, wy = bx - ax, by - ay, px - ax, py - ay
        t = np.clip((wx * ex + wy * ey) / (ex * ex + ey * ey), 0, 1)
        d = np.minimum(d, (wx - t * ex) ** 2 + (wy - t * ey) ** 2)
        c1, c2, c3 = py >= ay, py < by, ex * wy > ey * wx
        s = np.where((c1 & c2 & c3) | (~c1 & ~c2 & ~c3), -s, s)
    return s * np.sqrt(d)


def star4(px, py, cx, cy, s):
    """Four-point sparkle (astroid), approximate distance."""
    f = (np.abs(px - cx) / s) ** (2 / 3) + (np.abs(py - cy) / s) ** (2 / 3)
    return (f - 1) * s * 0.45


def union(*ds):
    return np.minimum.reduce(ds)


def grad(t, stops):
    t = np.clip(t, 0, 1)
    out = np.empty(t.shape + (3,), np.float32)
    for ch in range(3):
        out[..., ch] = np.interp(t, [p for p, _ in stops], [c[ch] for _, c in stops])
    return out


def stripes(q, period, aa):
    """Soft mask (1 on even stripes) for stripes alternating along coordinate q."""
    ph = q / period
    k = np.floor(ph)
    de = np.minimum(ph - k, k + 1 - ph) * period / math.sqrt(2)     # distance to edge (45-deg stripes)
    even = (k % 2) == 0
    return np.clip(np.where(even, 0.5 + de / aa, 0.5 - de / aa), 0, 1)


class Canvas:
    def __init__(self, shape, bg, aa):
        self.img = np.empty(shape + (3,), np.float32)
        self.img[:] = bg
        self.aa = aa                                   # design units per output pixel

    def cov(self, d, aa=None):
        return np.clip(0.5 - d / (aa or self.aa), 0, 1)

    def blend(self, a, col):
        a = np.asarray(a, np.float32)[..., None]
        self.img *= 1 - a
        self.img += np.asarray(col, np.float32) * a

    def fill(self, d, col, alpha=1.0, aa=None):
        self.blend(self.cov(d, aa) * alpha, col)

    def soft(self, d, col, alpha, blur):
        self.blend(alpha * np.clip(0.5 - d / blur, 0, 1), col)


# ------------------------------------------------------------------ animation curves
def ease_in(s):
    return s * s


def smooth(s):
    return s * s * (3 - 2 * s)


def clapper_angle(t):
    """Open at -14 deg; snaps shut once (0.25-0.31), small bounce, reopens by 0.62."""
    a0 = -14.0
    if t < 0.25:
        return a0
    if t < 0.31:
        return a0 * (1 - ease_in((t - 0.25) / 0.06))
    if t < 0.37:
        return -2.2 * math.sin(math.pi * (t - 0.31) / 0.06)          # bounce
    if t < 0.45:
        return 0.0
    if t < 0.62:
        return a0 * smooth((t - 0.45) / 0.17)
    return a0


def glint_pos(t):
    """Diagonal position of the rim glint, or None when off."""
    if not 0.62 <= t <= 0.92:
        return None
    return -60 + (t - 0.62) / 0.30 * 1020


# ------------------------------------------------------------------ drawing
def zm(cv, X, Y, cx, cy, u, w, keyline=None):
    """White Z + gold M; optional keyline (gap colour) so lines behind stay clear."""
    P = lambda x, y: (cx + x * u, cy + y * u)  # noqa: E731
    r = w / 2
    z = [(P(-3.1, -2), P(-1.0, -2)), (P(-1.0, -2), P(-3.1, 2)), (P(-3.1, 2), P(-1.0, 2))]
    m = [(P(0.5, 2), P(0.5, -2)), (P(0.5, -2), P(1.8, 0.4)), (P(1.8, 0.4), P(3.1, -2)), (P(3.1, -2), P(3.1, 2))]
    dz = union(*[seg(X, Y, *a, *b, r) for a, b in z])
    dm = union(*[seg(X, Y, *a, *b, r) for a, b in m])
    if keyline is not None:
        cv.fill(np.minimum(dz, dm) - 10, keyline)
    cv.fill(dz, WHITE)
    cv.fill(dm, GOLD)


def gold_at(Yv):
    return grad(Yv / 640, [(0.1, (255, 236, 160)), (0.5, (236, 176, 52)), (0.9, (176, 112, 26))])


# ------------------------------------------------------------------ icons (one per channel)
def icon_main(cv, X, Y, t, aa):
    """Clapperboard; the stick snaps shut once per loop."""
    bx, by, hw, hh = C, C + 46, 172, 110
    top = by - hh
    cv.soft(rrect(X, Y, bx + 10, by + 16, hw, hh, 22), (30, 0, 10), 0.45, 30)
    body = rrect(X, Y, bx, by, hw, hh, 22)
    cv.fill(body, SLATE)
    band = np.maximum(top - Y, Y - (top + 40))
    cv.blend(cv.cov(body) * cv.cov(band) * stripes(X + (Y - top), 64, aa), (244, 244, 248))
    hx, hy = bx - hw + 4, top - 6
    ang = clapper_angle(t)
    su, sv = rot(X, Y, hx + 6, hy + 10, ang)
    cv.soft(rrect(su, sv, hw, -22, hw, 22, 10), (30, 0, 10), 0.4, 24)
    u, v = rot(X, Y, hx, hy, ang)
    arm = rrect(u, v, hw, -22, hw, 22, 10)
    cv.fill(arm, SLATE)
    aband = np.maximum(-40 - v, v + 4)
    cv.blend(cv.cov(arm) * cv.cov(aband) * stripes(u + 20 - v, 64, aa), (244, 244, 248))
    zm(cv, X, Y, bx, by + 20, 32, 38)


def pulse(t, t0, w=0.045):
    return math.exp(-((t - t0) / w) ** 2)


def icon_database(cv, X, Y, t, aa):
    """Stacked database cylinder; a data pulse runs down the glowing rings and LEDs."""
    cx, rx, ry, yt, yb = C, 150, 38, C - 112, C + 104

    def shape(px, py):
        side = np.maximum(np.abs(px - cx) - rx, np.maximum(yt - py, py - yb))
        return union(side, ellipse(px, py, cx, yb, rx, ry), ellipse(px, py, cx, yt, rx, ry))

    cv.soft(shape(X - 10, Y - 16), (0, 14, 18), 0.45, 30)
    cv.fill(shape(X, Y), SLATE)
    cv.fill(ellipse(X, Y, cx, yt, rx, ry), (50, 46, 64))
    dim, hot = np.array((44, 128, 124), np.float32), np.array((150, 255, 238), np.float32)
    for k in range(3):
        ys = yt + 72 * k
        e = np.abs(ellipse(X, Y, cx, ys, rx, ry)) - 3.5
        ring = e if k == 0 else np.maximum(e, ys - Y)
        g = pulse(t, 0.14 + 0.1 * k)
        cv.fill(ring, dim + (hot - dim) * g)
        cv.fill(circ(X, Y, cx + 118, yt + 59 + 72 * k, 7), (40, 96, 64) + (np.array((140, 255, 170)) - (40, 96, 64)) * max(g, 0.25))
    zm(cv, X, Y, cx, C + 16, 26, 36, keyline=SLATE)


def icon_archive(cv, X, Y, t, aa):
    """Film reel turning slowly (60 deg per loop) around a fixed ZM label."""
    cx, cy, r0 = C, C + 12, 172
    turn = t * math.pi / 3
    holes = union(*[circ(X, Y, cx + 146 * math.cos(turn + k * math.pi / 3 - math.pi / 2),
                         cy + 146 * math.sin(turn + k * math.pi / 3 - math.pi / 2), 21) for k in range(6)])
    cv.soft(circ(X, Y, cx + 10, cy + 16, r0), (14, 0, 30), 0.45, 30)
    cv.fill(np.maximum(circ(X, Y, cx, cy, r0), -holes), SLATE)
    cv.fill(np.maximum(np.abs(circ(X, Y, cx, cy, r0 - 4)) - 2.5, -holes), (176, 150, 230), 0.8)
    cv.fill(circ(X, Y, cx, cy, 116), (44, 38, 60))
    cv.fill(np.abs(circ(X, Y, cx, cy, 116)) - 2, (128, 100, 182))
    zm(cv, X, Y, cx, cy, 24, 34)


def icon_logs(cv, X, Y, t, aa):
    """Terminal window: blinking cursor and a highlight running along a heartbeat line."""
    wx, wy, hw, hh = C, C + 18, 176, 124
    cv.soft(rrect(X, Y, wx + 10, wy + 16, hw, hh, 20), (0, 12, 6), 0.45, 30)
    win = rrect(X, Y, wx, wy, hw, hh, 20)
    cv.fill(win, SLATE)
    bar_b = wy - hh + 40
    cv.blend(cv.cov(win) * cv.cov(Y - bar_b), (48, 44, 60))
    for i, col in enumerate(((255, 96, 86), (255, 190, 60), (60, 200, 90))):
        cv.fill(circ(X, Y, wx - hw + 28 + 24 * i, wy - hh + 20, 7), col)
    zm(cv, X, Y, wx - 14, wy - 4, 24, 34)
    if (t * SECONDS) % 1 < 0.5:                                        # 1 s blink, on at frame 0
        cv.fill(rrect(X, Y, wx + 108, wy + 56, 12, 6, 2), GOLD)
    y0 = wy + 98
    pts = [(wx - 150, y0), (wx - 32, y0), (wx - 20, y0 - 22), (wx - 6, y0 + 14), (wx + 8, y0 - 10),
           (wx + 18, y0), (wx + 150, y0)]
    line = union(*[seg(X, Y, *pts[i], *pts[i + 1], 4.5) for i in range(len(pts) - 1)])
    cv.fill(line, (54, 176, 96))
    if 0.15 <= t <= 0.75:
        xh = wx - 200 + (t - 0.15) / 0.6 * 400
        cv.blend(cv.cov(line - 1.5) * np.exp(-((X - xh) / 34) ** 2), (170, 255, 190))


def bell_angle(t):
    if not 0.08 <= t < 0.48:
        return 0.0
    s = (t - 0.08) / 0.4
    return 9 * math.sin(2 * math.pi * 2 * s) * (1 - s)


def icon_updates(cv, X, Y, t, aa):
    """Bell that rings (swings) once per loop, with twinkling sparkles."""
    px, py = C, C - 168

    def frame(deg):
        u, v = rot(X, Y, px, py, deg)
        return px + u, py + v

    def bell(bx, by):
        dome = circ(bx, by, C, C - 58, 96)
        body = poly(bx, by, [(C - 96, C - 58), (C + 96, C - 58), (C + 146, C + 92), (C - 146, C + 92)])
        return union(dome, body)

    th = bell_angle(t)
    bx, by = frame(th)
    cx_, cy_ = frame(1.5 * bell_angle(t - 0.03))
    cv.soft(bell(bx - 10, by - 16), (40, 6, 0), 0.45, 30)
    cv.fill(circ(cx_, cy_, C, C + 136, 26), gold_at(cy_ + 120))         # clapper ball
    cv.fill(np.abs(circ(bx, by, C, C - 166, 17)) - 7, gold_at(by + 180))  # hanging loop
    cv.fill(bell(bx, by), SLATE)
    cv.fill(rrect(bx, by, C, C + 102, 166, 18, 16), gold_at(by + 60))    # lip
    zm(cv, bx, by, C, C + 14, 25, 34)
    for sx, sy, s, ph in ((C + 172, C - 128, 30, 0.0), (C - 180, C - 96, 22, 0.33), (C + 186, C + 20, 16, 0.66)):
        k = 0.8 + 0.25 * math.sin(2 * math.pi * (2 * t + ph))
        cv.fill(star4(X, Y, sx, sy, s * k), (255, 242, 196))


# inner colour ramps (centre, mid, edge) and icon per channel
VARIANTS = {
    "main": (((210, 46, 64), (150, 22, 44), (96, 12, 32)), icon_main),
    "database": (((30, 150, 150), (12, 96, 104), (6, 52, 62)), icon_database),
    "archive": (((128, 74, 206), (80, 38, 144), (42, 16, 86)), icon_archive),
    "logs": (((64, 112, 88), (34, 64, 50), (14, 30, 24)), icon_logs),
    "updates": (((252, 116, 54), (204, 58, 40), (120, 22, 26)), icon_updates),
}


def draw(X, Y, aa, t=0.0, variant="main"):
    inner, icon = VARIANTS[variant]
    cv = Canvas(X.shape, (14, 17, 42), aa)
    # gold rim
    rimcol = grad(Y / 640, [(0.08, (255, 240, 180)), (0.35, (226, 164, 44)), (0.55, (255, 220, 120)),
                            (0.92, (140, 90, 24))])
    cv.soft(circ(X, Y, C, C + 10, 300), (0, 0, 0), 0.5, 30)
    cv.fill(circ(X, Y, C, C, 300), rimcol)
    cv.fill(np.abs(circ(X, Y, C, C, 300)) - 2, (255, 248, 214), 0.6)
    g = glint_pos(t)
    if g is not None:
        band = np.exp(-(((X + Y) / math.sqrt(2) - g) / 26) ** 2)
        rim = np.maximum(circ(X, Y, C, C, 298), -circ(X, Y, C, C, 258))
        cv.blend(0.8 * band * cv.cov(rim), (255, 252, 236))
    cv.fill(circ(X, Y, C, C, 258), (100, 58, 16))
    # red velvet with a slowly turning 16-ray sunburst (45 deg per loop = seamless)
    r = np.hypot(X - C, Y - C)
    vel = grad(r / 250, [(0, inner[0]), (0.7, inner[1]), (1, inner[2])])
    turn = t * math.pi / 4
    ph = (np.arctan2(Y - C, X - C) - turn) / (2 * math.pi) * 16
    k = np.floor(ph)
    de = np.minimum(ph - k, k + 1 - ph) * (2 * math.pi / 16) * r
    ray = np.clip(np.where(k % 2 == 0, 0.5 + de / aa, 0.5 - de / aa), 0, 1)
    vel *= (1 - 0.07 * ray)[..., None]
    cv.fill(circ(X, Y, C, C, 250), vel)
    icon(cv, X, Y, t, aa)
    # gloss
    cv.fill(np.maximum(circ(X, Y, C, C - 150, 210), circ(X, Y, C, C, 248)), (255, 255, 255), 0.10, aa=6)
    return cv.img


def render(size, ss=1, t=0.0, variant="main", strip=256):
    """Render size x size, supersampled ss x ss, in horizontal strips to bound memory."""
    m = size * ss
    s = 640.0 / m
    xs = ((np.arange(m) + 0.5) * s).astype(np.float32)
    out = np.empty((size, size, 3), np.float32)
    rows = strip * ss
    for r0 in range(0, m, rows):
        ys = ((np.arange(r0, min(r0 + rows, m)) + 0.5) * s).astype(np.float32)
        Xg, Yg = np.meshgrid(xs, ys)
        part = draw(Xg, Yg, s, t, variant)
        h = part.shape[0] // ss
        out[r0 // ss:r0 // ss + h] = part.reshape(h, ss, size, ss, 3).mean((1, 3))
    return out


def to8(img, dither=False):
    if dither:
        img = img + np.random.default_rng(7).uniform(-0.5, 0.5, img.shape).astype(np.float32)
    return np.clip(img, 0, 255).round().astype(np.uint8)


def write_png(path, a):
    h, w, _ = a.shape
    raw = b"".join(b"\x00" + a[y].tobytes() for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


FONT = {
    "A": ".###.|#...#|#...#|#####|#...#|#...#|#...#", "B": "####.|#...#|#...#|####.|#...#|#...#|####.",
    "C": ".###.|#...#|#....|#....|#....|#...#|.###.", "D": "####.|#...#|#...#|#...#|#...#|#...#|####.",
    "E": "#####|#....|#....|####.|#....|#....|#####", "G": ".###.|#...#|#....|#.###|#...#|#...#|.####",
    "H": "#...#|#...#|#...#|#####|#...#|#...#|#...#", "I": ".###.|..#..|..#..|..#..|..#..|..#..|.###.",
    "K": "#...#|#..#.|#.#..|##...|#.#..|#..#.|#...#", "L": "#....|#....|#....|#....|#....|#....|#####",
    "M": "#...#|##.##|#.#.#|#.#.#|#...#|#...#|#...#", "N": "#...#|#...#|##..#|#.#.#|#..##|#...#|#...#",
    "O": ".###.|#...#|#...#|#...#|#...#|#...#|.###.", "P": "####.|#...#|#...#|####.|#....|#....|#....",
    "R": "####.|#...#|#...#|####.|#.#..|#..#.|#...#", "S": ".####|#....|#....|.###.|....#|....#|####.",
    "T": "#####|..#..|..#..|..#..|..#..|..#..|..#..", "U": "#...#|#...#|#...#|#...#|#...#|#...#|.###.",
    "V": "#...#|#...#|#...#|#...#|#...#|.#.#.|..#..",
}


def label(s, scale):
    cols = []
    for ch in s:
        g = np.array([[c == "#" for c in row] for row in FONT[ch].split("|")])
        cols += [g, np.zeros((7, 1), bool)]
    return np.kron(np.hstack(cols), np.ones((scale, scale), bool))


def contact_sheet(path):
    """All channels as circles at 160 and 40 px on light and dark."""
    names = list(VARIANTS)
    pw, rh, top = 420, 180, 44
    sheet = np.zeros((top + len(names) * rh + 8, 2 * pw, 3), np.uint8)
    crops = {}
    for n in names:
        for s, ss in ((160, 4), (40, 8)):
            img = render(s, ss=ss, variant=n)
            yy, xx = np.mgrid[0:s * 4, 0:s * 4]
            m = (np.hypot(xx + 0.5 - s * 2, yy + 0.5 - s * 2) < s * 2).reshape(s, 4, s, 4).mean((1, 3))
            crops[n, s] = img, m[..., None]
    for p, (bg, fg, name) in enumerate((((255, 255, 255), (23, 33, 43), "LIGHT"),
                                        ((23, 33, 43), (255, 255, 255), "DARK"))):
        ox = p * pw
        sheet[:, ox:ox + pw] = bg
        g = label(name, 3)
        sheet[12:12 + g.shape[0], ox + 16:ox + 16 + g.shape[1]][g] = fg
        for r, n in enumerate(names):
            y = top + r * rh
            g = label(n.upper(), 2)
            sheet[y + 73:y + 73 + g.shape[0], ox + 16:ox + 16 + g.shape[1]][g] = fg
            x = ox + 140
            for s in (160, 40):
                img, m = crops[n, s]
                yo = y + (160 - s) // 2
                sheet[yo:yo + s, x:x + s] = np.clip(img * m + np.array(bg) * (1 - m), 0, 255).round()
                x += s + 40
    write_png(path, sheet)


def make(variant):
    if variant == "main":
        still, mp4 = OUT / "movie_hub_avatar.png", OUT / "movie_hub_avatar.mp4"
    else:
        (OUT / "channels").mkdir(parents=True, exist_ok=True)
        still, mp4 = OUT / "channels" / f"{variant}.png", OUT / "channels" / f"{variant}.mp4"
    write_png(still, to8(render(2048, ss=2, variant=variant), dither=True))
    size = 800
    enc = subprocess.Popen(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{size}x{size}", "-framerate", str(FPS), "-i", "-", "-an",
         "-c:v", "libx264", "-preset", "veryslow", "-crf", "18", "-g", str(NF),
         "-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p",
         "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709",
         "-movflags", "+faststart", str(mp4)], stdin=subprocess.PIPE)
    for f in range(NF):
        enc.stdin.write(to8(render(size, ss=1, t=f / NF, variant=variant)).tobytes())
    enc.stdin.close()
    if enc.wait():
        raise SystemExit("ffmpeg mp4 encode failed")
    if variant == "main":
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(mp4), "-vf",
                        "fps=15,scale=320:320:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];"
                        "[b][p]paletteuse=dither=bayer:bayer_scale=4", "-loop", "0",
                        str(OUT / "movie_hub_avatar_preview.gif")], check=True)
    print("wrote", still.name, mp4.name)


def main():
    """Usage: make_avatar.py [main|database|archive|logs|updates|sheet ...]  (default: all)"""
    import sys
    jobs = sys.argv[1:] or [*VARIANTS, "sheet"]
    for j in jobs:
        if j == "sheet":
            (OUT / "channels").mkdir(parents=True, exist_ok=True)
            contact_sheet(OUT / "channels" / "preview.png")
            print("wrote channels/preview.png")
        else:
            make(j)


if __name__ == "__main__":
    main()
