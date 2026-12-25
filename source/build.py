#!/usr/bin/env python3
"""Generate HKNA_VFR_Landmarks (Nairobi region VFR landmarks) X-Plane 11 overlay from OSM
extracts + Ortho4XP imagery.

Usage: build.py <osm_dir> <out_pkg_dir> <ortho4xp_textures_dir> [DDSTool]

Building colours come from the same Ortho4XP DDS imagery the sim shows: low roofs are
textured with the imagery itself, walls/tall roofs are sampled from it (the imagery is
not true-ortho, so tall buildings lean; LEAN_E/LEAN_N compensate).
"""
import bisect, json, math, os, re, sys, random, hashlib, subprocess
import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ortho import Ortho, crop_px, make_ortho, tiles_for  # noqa: E402

OSM, OUT, ORTHO_DIR = sys.argv[1], sys.argv[2], sys.argv[3]
DDSTOOL = sys.argv[4] if len(sys.argv) > 4 else None
# optional: the installed X-Plane Custom Scenery folder + DSFTool, to read simHeaven's own
# placements at build time (nothing from simHeaven is stored in this repo)
XP_SCENERY = os.environ.get("XP_CUSTOM_SCENERY")
DSFTOOL = os.environ.get("DSFTOOL")
os.makedirs(f"{OUT}/objects", exist_ok=True)
os.makedirs(f"{OUT}/Earth nav data/-10+030", exist_ok=True)

M_LAT = 110574.0
FLOOR = 3.4                  # metres per level
SINK = 4.0                   # walls extend below ground for sloping terrain
LOD = 30000
LOD_NEAR = 5000              # small details (balcony edges, slats, frames) only show closer than this
LOD_MID = 12000              # objects holding only ordinary towers under 55 m
MIN_H = 34.0                 # m: every OSM building at least this tall is modelled (~10 storeys)
SIMPLIFY = 0.35              # m: outline vertices closer than this to a straight wall are dropped

# ---------------------------------------------------------------- atlas layout
TEX = 4096
FLOOR_PX = 16                # px per floor
FLOORS_PER_STRIP = 2         # one wall quad covers this many floors
STRIP = FLOOR_PX * FLOORS_PER_STRIP
STRIP_M = FLOORS_PER_STRIP * 3.5
# facade colours, by style: offices get continuous window bands between piers, apartments
# balconies, everything else punched windows
N_STYLE = {"punch": 24, "office": 12, "resi": 12}
N_PUNCH, N_GLASS = sum(N_STYLE.values()), 7
BINS = N_PUNCH + N_GLASS               # NCPB silo elevator tower (concrete, small windows)
# purpose-made strips for the landmarks (Atlas.special)
SPECIAL = ["clad", "tri", "balc", "bronze", "prism", "band", "podium", "gold", "stone", "bglass"]
SP = {n: BINS + 1 + k for k, n in enumerate(SPECIAL)}
SHOPFRONT = BINS + 1 + len(SPECIAL)    # ground-floor shopfronts, one floor high
FAC_H = SHOPFRONT * STRIP + FLOOR_PX   # facade region rows
U_M = (TEX // 16) * 3.5                # metres of wall per texture width (16 px bays)
BASE_H = 4.5                           # shopfront storey height

# imagery: IMAGERY=go2 (Ortho4XP's own textures, default) or open (Maxar via OpenAerialMap)
IMAGERY = os.environ.get("IMAGERY", "go2")
ortho = make_ortho(IMAGERY, ORTHO_DIR, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "imagery_cache"))
print(f"imagery: {IMAGERY} ({ortho.credit})")
# imagery lean of tall buildings (metres of roof displacement per metre of height, E and N):
# depends on the satellite's view, so each source carries its own (see ortho.py)
LEAN_E, LEAN_N = ortho.lean
MPP = 156543.03 * math.cos(math.radians(-1.3)) / 2 ** 19     # ZL19 metres per pixel


def gpx(lon, lat):
    return Ortho.gpx(lon, lat, 19)


def lean_px(h):
    return LEAN_E * h / MPP, -LEAN_N * h / MPP


# ---------------------------------------------------------------- imagery sampling
def poly_crop(pts, shift, pad=3):
    """Crop the imagery under lon/lat polygon pts shifted by (dx,dy) px. Returns
    (rgb array, mask, origin_px) or None."""
    P = [gpx(lo, la) for lo, la in pts]
    P = [(x + shift[0], y + shift[1]) for x, y in P]
    x0 = int(math.floor(min(p[0] for p in P))) - pad
    y0 = int(math.floor(min(p[1] for p in P))) - pad
    x1 = int(math.ceil(max(p[0] for p in P))) + pad
    y1 = int(math.ceil(max(p[1] for p in P))) + pad
    if (x1 - x0) * (y1 - y0) > 2500 * 2500:
        return None
    a = crop_px(ortho, x0, y0, x1, y1)
    if a is None:
        return None
    m = Image.new("L", (x1 - x0, y1 - y0), 0)
    ImageDraw.Draw(m).polygon([(x - x0, y - y0) for x, y in P], fill=255)
    return a, np.asarray(m) > 0, (x0, y0)


def robust_colour(a, mask, min_px=12):
    px = a[mask].astype(np.float32)
    if len(px) < min_px:
        return None
    r, g, b = px[:, 0], px[:, 1], px[:, 2]
    lum = 0.3 * r + 0.59 * g + 0.11 * b
    keep = (lum > 55) & ~((g > r + 10) & (g > b + 4))      # drop shadows and vegetation
    if keep.sum() < max(min_px, 0.15 * len(px)):
        keep = lum > 35
        if keep.sum() < min_px:
            return None
    sel = px[keep]
    lo, hi = np.percentile(sel, [20, 80], axis=0)
    trimmed = sel[np.all((sel >= lo) & (sel <= hi), axis=1)]
    return tuple(float(c) for c in (trimmed if len(trimmed) else sel).mean(axis=0))


def sat_lum(c):
    mx, mn = max(c), min(c)
    return (mx - mn) / (mx + 1e-6), 0.3 * c[0] + 0.59 * c[1] + 0.11 * c[2]


def mix(c, d, t):
    return tuple(a + (b - a) * t for a, b in zip(c, d))


NAMED = {"white": (240, 238, 230), "grey": (166, 161, 159), "gray": (166, 161, 159), "black": (58, 58, 58),
         "blue": (95, 125, 150), "red": (150, 70, 60), "brown": (138, 106, 95), "yellow": (220, 195, 120),
         "beige": (232, 220, 176), "silver": (204, 199, 196)}


def parse_colour(s):
    if not s:
        return None
    s = s.strip().lower()
    if s in NAMED:
        return NAMED[s]
    h = s.lstrip("#")
    if re.fullmatch(r"[0-9a-f]{6}|[0-9a-f]{3}", h):
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    return None


def outline_px(pts):
    return [gpx(lo, la) for lo, la in pts]


def refine_shift(pts, h):
    """Find where the building's roof outline actually sits in the imagery: slide the
    footprint around the expected lean offset and maximise image gradient along it.
    Returns (shift_px, confident)."""
    ex, ey = lean_px(h)
    R = int(max(6, 0.12 * h / MPP))
    P = outline_px(pts)
    x0 = int(min(p[0] for p in P) + ex) - R - 3
    y0 = int(min(p[1] for p in P) + ey) - R - 3
    x1 = int(max(p[0] for p in P) + ex) + R + 4
    y1 = int(max(p[1] for p in P) + ey) + R + 4
    if (x1 - x0) * (y1 - y0) > 1600 * 1600:
        return (ex, ey), False
    a = crop_px(ortho, x0, y0, x1, y1)
    if a is None:
        return (ex, ey), False
    g = a.astype(np.float32) @ np.array([0.3, 0.59, 0.11], np.float32)
    grad = np.zeros_like(g)
    grad[1:-1, 1:-1] = np.abs(g[1:-1, 2:] - g[1:-1, :-2]) + np.abs(g[2:, 1:-1] - g[:-2, 1:-1])
    S = []
    for k in range(len(P)):
        (ax, ay), (bx, by) = P[k - 1], P[k]
        n = max(1, int(math.hypot(bx - ax, by - ay)))
        for i in range(n):
            t = (i + 0.5) / n
            S.append((ax + (bx - ax) * t + ex - x0, ay + (by - ay) * t + ey - y0))
    S = np.array(S)
    if len(S) < 12:
        return (ex, ey), False
    offs = np.arange(-R, R + 1)
    dx, dy = np.meshgrid(offs, offs)
    dx, dy = dx.ravel(), dy.ravel()
    xi = np.clip((S[None, :, 0] + dx[:, None]).astype(int), 0, grad.shape[1] - 1)
    yi = np.clip((S[None, :, 1] + dy[:, None]).astype(int), 0, grad.shape[0] - 1)
    score = grad[yi, xi].mean(1)
    score -= 0.25 * score.mean() * np.hypot(dx, dy) / R          # prefer the expected lean
    best = int(np.argmax(score))
    confident = score[best] > 1.35 * np.median(score)
    return (ex + dx[best], ey + dy[best]), bool(confident)


def boost(c):
    """Imagery is hazy and darker than the real surfaces: lift contrast/saturation a bit."""
    m = sum(c) / 3
    return tuple(max(0, min(255, (m + (v - m) * 1.25) * 1.10)) for v in c)


def analyse(f):
    """Fill f['wall'] (rgb), f['glass'], f['roof'] ('img', crop) | ('rgb', colour), f['shift']."""
    t, h = f["t"], f["h"]
    mat = (t.get("building:material") or "").lower()
    osm_c = parse_colour(t.get("building:colour"))
    f["glass"] = mat in ("glass", "mirror")
    shift, ok = refine_shift(f["pts"], h)
    f["shift"] = shift
    roof_c = None
    f["roof"] = None
    c = poly_crop(f["pts"], shift)
    if c:
        roof_c = robust_colour(c[0], c[1])
        px = c[0][c[1]].astype(np.float32)
        veg = ((px[:, 1] > px[:, 0] + 10) & (px[:, 1] > px[:, 2] + 4)).mean() if len(px) else 1
        dark = ((px @ np.array([0.3, 0.59, 0.11], np.float32)) < 50).mean() if len(px) else 1
        plausible = h <= 30 or (veg < 0.2 and dark < 0.35)
        if (ok or h <= 30) and plausible:
            f["roof"] = ("img", c)
        elif not plausible:
            roof_c = None
    wall = None
    if h >= 25:
        # tall: facade pixels lie between the footprint and the displaced roof
        P = outline_px(f["pts"])
        xs = [p[0] + shift[0] * t_ for p in P for t_ in (0, 1)]
        ys = [p[1] + shift[1] * t_ for p in P for t_ in (0, 1)]
        x0, y0, x1, y1 = int(min(xs)) - 2, int(min(ys)) - 2, int(max(xs)) + 3, int(max(ys)) + 3
        a = crop_px(ortho, x0, y0, x1, y1) if (x1 - x0) * (y1 - y0) < 2500 * 2500 else None
        if a is not None:
            m = Image.new("L", (x1 - x0, y1 - y0), 0)
            d = ImageDraw.Draw(m)
            for t_ in (0.2, 0.35, 0.5, 0.65, 0.8):
                d.polygon([(p[0] + shift[0] * t_ - x0, p[1] + shift[1] * t_ - y0) for p in P], fill=255)
            d.polygon([(p[0] + shift[0] - x0, p[1] + shift[1] - y0) for p in P], fill=0)   # not the roof
            wall = robust_colour(a, np.asarray(m) > 0)
        if wall:
            wall = boost(wall)
            s_, l_ = sat_lum(wall)
            if not f["glass"] and wall[2] > wall[0] + 6 and l_ < 125:
                f["glass"] = True          # dark bluish facade = curtain wall
    elif roof_c:
        # low: only the roof is visible. painted iron-sheet roofs (blue/green/red) sit on
        # plastered walls; flat concrete roofs share the wall colour
        s_, l_ = sat_lum(roof_c)
        wall = mix((236, 230, 214), roof_c, 0.08) if s_ > 0.22 else boost(mix(roof_c, (240, 236, 226), 0.3))
    if f.get("core") and osm_c and h < 25:
        wall = osm_c
    if wall is None:
        wall = osm_c or (226, 218, 196)
    f["wall"] = wall
    if f["roof"] is None:
        f["roof"] = ("rgb", boost(roof_c) if roof_c else tuple(v * 0.8 for v in wall))


def kmeans(X, k, w=None, it=25):
    """Weighted k-means with farthest-first seeding, so rare colours of tall landmarks
    keep their own strip instead of being averaged into the common beige."""
    X = np.asarray(X, np.float32)
    w = np.ones(len(X), np.float32) if w is None else np.asarray(w, np.float32)
    if len(X) <= k:
        pad = np.tile(X.mean(0) if len(X) else np.array([200, 200, 200], np.float32), (k - len(X), 1))
        return np.vstack([X, pad])
    C = [X[int(np.argmax(w))]]
    d = ((X - C[0]) ** 2).sum(1)
    for _ in range(k - 1):
        C.append(X[int(np.argmax(d * np.sqrt(w)))])
        d = np.minimum(d, ((X - C[-1]) ** 2).sum(1))
    C = np.array(C)
    for _ in range(it):
        L = np.argmin(((X[:, None, :] - C[None]) ** 2).sum(-1), 1)
        for j in range(k):
            m = L == j
            if m.any():
                C[j] = (X[m] * w[m, None]).sum(0) / w[m].sum()
    return C


# ---------------------------------------------------------------- atlas
class Atlas:
    """Facade strips (top) + shelf-packed imagery roofs and solid swatches (bottom)."""

    def __init__(self):
        self.day = np.zeros((TEX, TEX, 3), np.float32)
        self.lit = np.zeros((TEX, TEX, 3), np.float32)
        self.items = []      # (key, w, h)
        self.pre = {}        # key -> extra shrink for imagery that need not be sharp
        self.place = {}
        self.swatches = {}

    def swatch(self, rgb):
        q = tuple(int(round(c / 3)) * 3 for c in rgb)
        if q not in self.swatches:
            key = ("sw", q)
            self.swatches[q] = key
            self.items.append((key, 8, 8, None))
        return self.swatches[q]

    def add_img(self, key, arr):
        self.items.append((key, arr.shape[1], arr.shape[0], arr))
        return key

    def pack(self):
        PAD = 4
        avail_h = TEX - FAC_H
        scale = 1.0
        while True:
            x = y = row_h = 0
            place = {}
            ok = True
            for key, w, h, arr in sorted(self.items, key=lambda it: -it[2] * self.pre.get(it[0], 1.0)):
                k = scale * self.pre.get(key, 1.0)
                sw = 8 if arr is None else max(2, int(w * k))
                sh = 8 if arr is None else max(2, int(h * k))
                if x + sw + 2 * PAD > TEX:
                    x, y, row_h = 0, y + row_h, 0
                if y + sh + 2 * PAD > avail_h:
                    ok = False
                    break
                place[key] = (x + PAD, FAC_H + y + PAD, sw, sh, w, h)
                x += sw + 2 * PAD
                row_h = max(row_h, sh + 2 * PAD)
            if ok:
                break
            scale *= 0.97
        self.place, self.scale = place, scale
        for key, w, h, arr in self.items:
            px, py, sw, sh, _, _ = place[key]
            if arr is None:
                block = np.ones((sh + 8, sw + 8, 3), np.float32) * np.array(key[1], np.float32)
            else:
                img = Image.fromarray(arr)
                if (sw, sh) != (w, h):
                    img = img.resize((sw, sh), Image.LANCZOS)
                a = np.asarray(img, np.float32)
                block = np.pad(a, ((4, 4), (4, 4), (0, 0)), mode="edge")   # bleed guard for mips
            self.day[py - 4:py + sh + 4, px - 4:px + sw + 4] = block
        return scale

    def uv_px(self, key, ix, iy):
        """Atlas uv for pixel (ix, iy) inside the source image registered as key."""
        px, py, sw, sh, w, h = self.place[key]
        ax = px + ix * sw / w
        ay = py + iy * sh / h
        return ax / TEX, 1.0 - ay / TEX

    def sw_uv(self, key):
        px, py, sw, sh, _, _ = self.place[key]
        return (px + sw / 2) / TEX, 1.0 - (py + sh / 2) / TEX

    def facades(self, punch, glass, bins):
        """punch: [(style, colour)], glass: [colour]"""
        rnd = random.Random(7)
        F, bpx = FLOOR_PX, 16
        warm = [(255, 214, 150), (255, 236, 200), (210, 230, 255)]
        styles = list(punch) + [("glass", c) for c in glass] + [("bins", bins)]
        for s, (style, col) in enumerate(styles):
            base = np.array(col, np.float32)
            y0 = s * STRIP
            self.day[y0:y0 + STRIP] = base
            for fl in range(FLOORS_PER_STRIP):
                fy = y0 + fl * F
                if style == "bins":
                    # silo elevator tower: plain concrete, a small dark window per floor every ~7 m
                    for bx in range(8, TEX, 32):
                        self.day[fy + 6:fy + 11, bx:bx + 5] = (52, 54, 56)
                        if rnd.random() < 0.15:
                            self.lit[fy + 7:fy + 10, bx + 1:bx + 4] = (255, 214, 150)
                    self.day[fy:fy + 1] *= 0.95
                    continue
                for b in range(TEX // bpx):
                    bx = b * bpx
                    if style == "punch":
                        wins, gl = [(4, 12, 3, 13)], np.array([46, 56, 66], np.float32) + rnd.uniform(-6, 10)
                    elif style == "office":      # window band between slim piers
                        wins, gl = [(4, 11, 1, 15)], np.array([44, 58, 72], np.float32) + rnd.uniform(-8, 12)
                    elif style == "resi":        # alternate bays: recessed balcony / small window
                        gl = np.array([52, 54, 58], np.float32) + rnd.uniform(-6, 12)
                        wins = [(2, 10, 0, 16)] if b % 3 else [(4, 11, 4, 12)]
                    else:
                        wins, gl = [(2, 15, 1, 16)], base * 0.82 + rnd.uniform(-9, 9)
                    for wy0, wy1, wx0, wx1 in wins:
                        w = self.day[fy + wy0:fy + wy1, bx + wx0:bx + wx1]
                        w[:] = np.clip(gl, 0, 255)
                        w[:2] += -10 if style in ("office", "resi") else 14      # shade under the slab / sky
                        if style == "resi" and b % 3:       # balcony parapet with a lit top edge
                            self.day[fy + 10:fy + 14, bx:bx + 16] = np.clip(base * 1.10, 0, 255)
                            self.day[fy + 14:fy + 16, bx:bx + 16] = base * 0.72
                        if rnd.random() < 0.30:
                            self.lit[fy + wy0 + 1:fy + wy1 - 1, bx + max(wx0, 1) + 1:bx + wx1 - 1] = \
                                np.array(rnd.choice(warm), np.float32) * rnd.uniform(0.55, 1.0)
                self.day[fy:fy + 1] *= 0.86
        for n in SPECIAL:
            self.special(n, SP[n] * STRIP, rnd, warm)
        fy = SHOPFRONT * STRIP              # shopfront: tall dark glazing with frames
        self.day[fy:fy + F] = (70, 72, 74)
        for bx in range(0, TEX, bpx):
            self.day[fy + 3:fy + 15, bx + 1:bx + 15] = np.array([34, 40, 46], np.float32) + rnd.uniform(-4, 8)
            if rnd.random() < 0.65:
                self.lit[fy + 4:fy + 14, bx + 2:bx + 14] = np.array(rnd.choice(warm), np.float32) * rnd.uniform(0.55, 1.0)

    def special(self, name, y0, rnd, warm):
        """Landmark facades: 2 floors (7 m) tall, 16 px = 3.5 m, repeating along the texture."""
        D, N = self.day[y0:y0 + STRIP], self.lit[y0:y0 + STRIP]
        yy, xx = np.mgrid[0:STRIP, 0:TEX].astype(np.float32)
        def light(p, y, h, x, w):
            if rnd.random() < p:
                N[y:y + h, x:x + w] = np.array(rnd.choice(warm), np.float32) * rnd.uniform(0.5, 0.95)
        if name == "clad":                  # grey metal panels, fine joints
            D[:] = (172, 173, 174)
            for y in range(0, STRIP, 4):
                for x in range(0, TEX, 8):
                    D[y:y + 4, x:x + 8] += rnd.uniform(-5, 5)
            D[::4] *= 0.90
            D[:, ::8] *= 0.92
        elif name == "tri":                 # triangulated blue-green glass, pale mullions
            h, w = 16, 16
            r = np.floor(yy / h)
            fy = (yy % h) / h
            sh = (r % 2) * 0.5
            p, q = xx / w + sh + fy / 2, xx / w + sh - fy / 2
            i, j = np.floor(p).astype(int), np.floor(q).astype(int)
            tone = np.random.RandomState(3).normal(0, 1, 4096)[(i * 7 + j * 131 + r.astype(int) * 977) % 4096]
            D[:] = np.array([44, 78, 98], np.float32) + tone[..., None] * np.array([5, 9, 11], np.float32)
            edge = (np.minimum(p % 1, 1 - p % 1) * w < 0.75) | (np.minimum(q % 1, 1 - q % 1) * w < 0.75) | (yy % h < 1)
            D[edge] = D[edge] * 0.45 + np.array([150, 158, 158], np.float32) * 0.55
            for y in range(1, STRIP, h):
                for x in range(0, TEX, w):
                    light(0.10, y + 5, 8, x + 5, 6)
        elif name == "balc":                # deep floor slabs with shaded glass behind
            D[:] = (52, 66, 80)
            for fl in range(FLOORS_PER_STRIP):
                y = fl * 16
                D[y:y + 6] = (186, 187, 186)
                D[y + 6:y + 8] = (30, 36, 42)
                for x in range(0, TEX, 16):
                    D[y + 8:y + 16, x + 1:x + 15] += rnd.uniform(-8, 14)
                    light(0.45, y + 8, 7, x + 1, 14)
        elif name == "bronze":              # Britam: horizontal louvres over glass, floor lines
            D[:] = (170, 158, 132)
            D[::2] *= 0.90
            for fl in range(FLOORS_PER_STRIP):
                D[fl * 16:fl * 16 + 2] = (112, 108, 96)
            for x in range(0, TEX, 16):
                D[:, x:x + 16] += rnd.uniform(-5, 5)
                D[:, x] *= 0.86
                for fl in range(FLOORS_PER_STRIP):
                    light(0.25, fl * 16 + 4, 9, x + 2, 12)
        elif name == "prism":               # pale blue glass, fine white grid
            for y in range(0, STRIP, 4):        # a 15.8 m tier maps onto this strip
                for x in range(0, TEX, 8):
                    D[y:y + 4, x:x + 8] = np.array([128, 160, 182], np.float32) + rnd.uniform(-14, 14)
                    light(0.12, y + 1, 3, x + 2, 5)
            D[::4] = (186, 202, 212)
            D[:, ::8] = (186, 202, 212)
        elif name == "band":                # Nation Centre: white spandrels, grey continuous windows
            D[:] = (226, 226, 222)
            for fl in range(FLOORS_PER_STRIP):
                y = fl * 16
                D[y + 1:y + 9] = (98, 104, 108)
                D[y + 1:y + 2] = (70, 74, 78)
                for x in range(0, TEX, 16):
                    D[y + 2:y + 9, x:x + 1] = (160, 162, 162)
                    light(0.35, y + 3, 5, x + 2, 12)
        elif name == "podium":              # large blue panes, grey mullions
            for y in range(0, STRIP, 16):
                for x in range(0, TEX, 16):
                    D[y:y + 16, x:x + 16] = np.array([62, 98, 136], np.float32) + rnd.uniform(-10, 12)
                    light(0.35, y + 3, 11, x + 2, 12)
            D[::16] = D[1::16] = (132, 138, 144)
            D[:, ::16] = (120, 128, 136)
        elif name == "gold":                # vertical gold slats
            D[:] = (206, 158, 48)
            D[:, 1::4] = (150, 108, 30)
            D[:, 2::4] = (84, 60, 22)
            N[:] = (70, 52, 14)             # floodlit crown
        elif name == "stone":               # Bunge Tower piers: brown stone, small square windows
            D[:] = (148, 108, 90)
            D[::8] *= 0.92
            D[:, ::8] *= 0.94
            for fl in range(FLOORS_PER_STRIP):
                for x in range(4, TEX, 32):
                    D[fl * 16 + 6:fl * 16 + 11, x:x + 4] = (46, 40, 40)
                    light(0.2, fl * 16 + 7, 3, x + 1, 2)
        elif name == "bglass":              # its flanks: dark bronze glass, faint frames
            for y in range(0, STRIP, 8):
                for x in range(0, TEX, 16):
                    D[y:y + 8, x:x + 16] = np.array([78, 69, 68], np.float32) + rnd.uniform(-4, 5)
                    light(0.15, y + 2, 5, x + 2, 12)
            D[::16] = (52, 44, 42)
            D[:, ::16] = (52, 44, 42)
        np.clip(D, 0, 255, out=D)

    def save(self):
        day = f"{OUT}/objects/landmarks.png"
        lit = f"{OUT}/objects/landmarks_LIT.png"
        Image.fromarray(np.clip(self.day, 0, 255).astype(np.uint8)).save(day)
        Image.fromarray(np.clip(self.lit, 0, 255).astype(np.uint8)).save(lit)
        if DDSTOOL:
            subprocess.run([DDSTOOL, "--png2dxt1", day, day[:-4] + ".dds"], check=True, capture_output=True)
            subprocess.run([DDSTOOL, "--png2dxt1", "--scale_half", lit, lit[:-4] + ".dds"], check=True,
                           capture_output=True)
            os.remove(day)
            os.remove(lit)
            return "landmarks.dds", "landmarks_LIT.dds"
        return "landmarks.png", "landmarks_LIT.png"


atlas = Atlas()


def strip_v(s, frac):
    """V coordinate (OBJ: v=0 bottom) for strip s at fractional height frac (0 bottom..1 top)."""
    top_px = s * STRIP + 0.5
    bot_px = s * STRIP + (FLOOR_PX if s == SHOPFRONT else STRIP) - 0.5
    return 1.0 - (bot_px - frac * (bot_px - top_px)) / TEX


# ---------------------------------------------------------------- geometry
def area2(P):
    return sum(P[i - 1][0] * P[i][1] - P[i][0] * P[i - 1][1] for i in range(len(P))) / 2


def centroid(P):
    return sum(p[0] for p in P) / len(P), sum(p[1] for p in P) / len(P)


def triangulate(P):
    """Ear clipping on a CCW polygon in (x, north). Returns index triples."""
    idx = list(range(len(P)))
    tris = []

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    def inside(p, a, b, c):
        return cross(a, b, p) >= 0 and cross(b, c, p) >= 0 and cross(c, a, p) >= 0

    guard = 0
    while len(idx) > 3 and guard < 10000:
        guard += 1
        n = len(idx)
        for k in range(n):
            i0, i1, i2 = idx[k - 1], idx[k], idx[(k + 1) % n]
            a, b, c = P[i0], P[i1], P[i2]
            if cross(a, b, c) <= 1e-9:
                continue
            if any(inside(P[j], a, b, c) for j in idx if j not in (i0, i1, i2)):
                continue
            tris.append((i0, i1, i2))
            idx.pop(k)
            break
        else:  # degenerate leftovers: fan them
            break
    for k in range(1, len(idx) - 1):
        tris.append((idx[0], idx[k], idx[k + 1]))
    return tris


class Ctx:
    """Local frame of the object being built (origin lon/lat)."""
    lon0 = lat0 = kx = 0.0

    @classmethod
    def set(cls, lon0, lat0):
        cls.lon0, cls.lat0 = lon0, lat0
        cls.kx = 111320.0 * math.cos(math.radians(lat0))

    @classmethod
    def lonlat(cls, x, n):
        return cls.lon0 + x / cls.kx, cls.lat0 + n / M_LAT


class Mat:
    """Roof/solid material: a swatch colour, or imagery registered in the atlas."""

    def __init__(self, rgb=None, img=None):
        self.key = atlas.swatch(rgb) if rgb is not None else None
        self.img = img      # (atlas key, origin_px, shift_px)

    def uv(self, x, n):
        if self.img is None:
            return atlas.sw_uv(self.key)
        key, (ox, oy), (sx, sy) = self.img
        gx, gy = gpx(*Ctx.lonlat(x, n))
        w, h = atlas.place[key][4:]             # parts standing outside the outline stay on its image
        return atlas.uv_px(key, min(max(gx + sx - ox, 0), w), min(max(gy + sy - oy, 0), h))


class Obj:
    def __init__(self):
        self.v, self.i, self.lights = [], [], []
        self.near_i, self.near = [], False      # triangles drawn only within LOD_NEAR
        self.lod, self.lod_near = LOD, LOD_NEAR

    def vert(self, x, y, n, nx, ny, nn, u, v):
        # OBJ space: +x east, +y up, -z north
        self.v.append((x, y, -n, nx, ny, -nn, u, v))
        return len(self.v) - 1

    def tri(self, a, b, c):
        (self.near_i if self.near else self.i).extend((a, b, c))

    def quad(self, a, b, c, d):
        self.tri(a, b, c)
        self.tri(a, c, d)

    def obs(self, x, y, n):
        self.lights.append(f"LIGHT_NAMED obs_red_night {x:.2f} {y:.2f} {-n:.2f}")

    def write(self, path, tex, lit):
        with open(path, "w") as f:
            f.write(f"I\n800\nOBJ\n\nTEXTURE {tex}\nTEXTURE_LIT {lit}\n")
            # the "lights" count is for VLIGHT entries only; LIGHT_NAMED/LIGHT_PARAM are not counted
            idx = self.i + self.near_i
            f.write(f"POINT_COUNTS {len(self.v)} 0 0 {len(idx)}\n\n")
            for x, y, z, nx, ny, nz, u, v in self.v:
                f.write(f"VT {x:.3f} {y:.3f} {z:.3f} {nx:.4f} {ny:.4f} {nz:.4f} {u:.5f} {v:.5f}\n")
            full = len(idx) - len(idx) % 10
            for k in range(0, full, 10):
                f.write("IDX10 " + " ".join(map(str, idx[k:k + 10])) + "\n")
            for c in idx[full:]:
                f.write(f"IDX {c}\n")
            # additive LODs (every near distance is 0): details on top of the building itself
            if self.near_i:
                f.write(f"\nATTR_LOD 0 {self.lod_near}\nATTR_no_cull\nTRIS {len(self.i)} {len(self.near_i)}\n")
            f.write(f"\nATTR_LOD 0 {self.lod}\nATTR_no_cull\nTRIS 0 {len(self.i)}\n")
            for l in self.lights:
                f.write(l + "\n")


def wall_band(o, a, b, y0, y1, s, u0, ta=None, tb=None, base=False):
    """Wall y0..y1 along edge a->b (optionally tapering to ta->tb), in facade strip s;
    with base=True the ground storey uses the shopfront strip."""
    ta = ta or a
    tb = tb or b
    dx, dn = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dn)
    if L < 0.05:
        return u0
    nx, nn = dn / L, -dx / L          # outward normal for CCW polygon
    u1 = u0 + L / U_M
    cuts = {y0, y1}
    k = math.floor(y0 / STRIP_M) + 1
    while k * STRIP_M < y1:
        cuts.add(k * STRIP_M)
        k += 1
    if base and y0 < BASE_H < y1:
        cuts.add(BASE_H)
    cuts = sorted(cuts)
    for ya, yb in zip(cuts, cuts[1:]):
        st = SHOPFRONT if base and yb <= BASE_H + 1e-6 else s
        cell = math.floor(max(ya, 0) / STRIP_M + 1e-6)
        f0 = max(0.0, ya / STRIP_M - cell)
        f1 = min(1.0, yb / STRIP_M - cell)
        if st == SHOPFRONT:
            f0, f1 = max(0.0, ya / BASE_H), min(1.0, max(0.0, yb / BASE_H))
        t0, t1 = (ya - y0) / (y1 - y0), (yb - y0) / (y1 - y0)
        P = [(a[0] + (ta[0] - a[0]) * t, a[1] + (ta[1] - a[1]) * t) for t in (t0, t1)]
        Q = [(b[0] + (tb[0] - b[0]) * t, b[1] + (tb[1] - b[1]) * t) for t in (t0, t1)]
        i0 = o.vert(P[0][0], ya, P[0][1], nx, 0, nn, u0, strip_v(st, f0))
        i1 = o.vert(Q[0][0], ya, Q[0][1], nx, 0, nn, u1, strip_v(st, f0))
        i2 = o.vert(Q[1][0], yb, Q[1][1], nx, 0, nn, u1, strip_v(st, f1))
        i3 = o.vert(P[1][0], yb, P[1][1], nx, 0, nn, u0, strip_v(st, f1))
        o.quad(i0, i1, i2, i3)
    return u1


def flat_cap(o, P, y, mat, up=True):
    ids = [o.vert(p[0], y, p[1], 0, 1 if up else -1, 0, *mat.uv(p[0], p[1])) for p in P]
    for a, b, c in triangulate(P):
        o.tri(ids[a], ids[b], ids[c]) if up else o.tri(ids[a], ids[c], ids[b])


def solid_walls(o, P, y0, y1, mat):
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        dx, dn = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dn) or 1
        nx, nn = dn / L, -dx / L
        u, v = mat.uv(*a)
        q = [o.vert(a[0], y0, a[1], nx, 0, nn, u, v), o.vert(b[0], y0, b[1], nx, 0, nn, u, v),
             o.vert(b[0], y1, b[1], nx, 0, nn, u, v), o.vert(a[0], y1, a[1], nx, 0, nn, u, v)]
        o.quad(*q)


def solid_prism(o, P, y0, y1, mat, roof=None):
    solid_walls(o, P, y0, y1, mat)
    flat_cap(o, P, y1, roof or mat)


def apex_roof(o, P, y0, y1, mat):
    cx, cn = centroid(P)
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        e1 = (b[0] - a[0], 0, b[1] - a[1])
        e2 = (cx - a[0], y1 - y0, cn - a[1])
        nx = e1[1] * e2[2] - e1[2] * e2[1]
        ny = e1[2] * e2[0] - e1[0] * e2[2]
        nz = e1[0] * e2[1] - e1[1] * e2[0]
        L = math.sqrt(nx * nx + ny * ny + nz * nz) or 1
        nx, ny, nz = nx / L, ny / L, nz / L
        if ny < 0:
            nx, ny, nz = -nx, -ny, -nz
        i0 = o.vert(a[0], y0, a[1], nx, ny, nz, *mat.uv(*a))
        i1 = o.vert(b[0], y0, b[1], nx, ny, nz, *mat.uv(*b))
        i2 = o.vert(cx, y1, cn, nx, ny, nz, *mat.uv(cx, cn))
        o.tri(i0, i1, i2)


def prism(o, P, h, minh, s, roof, roof_shape="flat", roof_h=0.0, taper=None, base=False):
    """P: CCW (x, north) local metres. s: facade strip, roof: Mat."""
    wall_top = h
    if roof_shape in ("cone", "pyramidal", "dome", "onion"):
        roof_h = roof_h or min(h * 0.25, 0.5 * math.sqrt(abs(area2(P))))
        wall_top = max(minh, h - roof_h)
    y0 = minh if minh > 0 else -SINK
    T = None
    if taper:
        cx, cn = centroid(P)
        T = [(cx + (p[0] - cx) * taper, cn + (p[1] - cn) * taper) for p in P]
    if wall_top > y0 + 0.1:
        u = 0.0
        for k in range(len(P)):
            u = wall_band(o, P[k - 1], P[k], y0, wall_top, s, u,
                          T[k - 1] if T else None, T[k] if T else None, base and minh <= 0)
    top = T or P
    if wall_top < h - 0.1:
        apex_roof(o, top, wall_top, h, roof)
    else:
        flat_cap(o, top, wall_top, roof)
    if minh > 0:
        flat_cap(o, P, minh, roof, up=False)
    return top, h


def pip(pt, poly):
    x, y = pt
    c = False
    for i in range(len(poly)):
        x1, y1 = poly[i - 1]
        x2, y2 = poly[i]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            c = not c
    return c


PLANT = (196, 194, 186)


TANK, ROOF_UNIT, ROOF_TOP = (44, 46, 50), (150, 152, 150), tuple(v * 0.82 for v in PLANT)


def trim_colours(strip):
    """(coping, fin) colours matching a facade strip"""
    c = PUNCH[strip][1] if strip < N_PUNCH else GLASS_C[strip - N_PUNCH] if strip < BINS else (190, 188, 182)
    if N_PUNCH <= strip < BINS:                     # glass towers: pale metal trim
        return mix(c, (205, 208, 210), 0.75), mix(c, (205, 208, 210), 0.45)
    return tuple(v * 0.88 for v in c), mix(c, (245, 243, 236), 0.35)


def inset(P, d):
    """P shrunk by d metres, or None if that breaks it up"""
    from shapely.geometry import Polygon
    g = Polygon(P).buffer(-d, join_style=2).simplify(0.3)
    if g.geom_type != "Polygon" or g.is_empty or g.area < 60:
        return None
    Q = list(g.exterior.coords)[:-1]
    return Q[::-1] if area2(Q) < 0 else Q


def slab(o, a, b, s0, s1, out, y0, y1, mat, sides=True, top=True):
    """Box standing `out` metres proud of wall a->b between distances s0..s1 along it"""
    L = math.hypot(b[0] - a[0], b[1] - a[1])
    d = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    n = (d[1], -d[0])
    pt = lambda s_, q: (a[0] + d[0] * s_ + n[0] * q, a[1] + d[1] * s_ + n[1] * q)
    A, B, C, D = pt(s0, out), pt(s1, out), pt(s1, 0), pt(s0, 0)
    face(o, [(A[0], y0, A[1]), (B[0], y0, B[1]), (B[0], y1, B[1]), (A[0], y1, A[1])], mat)
    if sides:
        face(o, [(D[0], y0, D[1]), (A[0], y0, A[1]), (A[0], y1, A[1]), (D[0], y1, D[1])], mat)
        face(o, [(B[0], y0, B[1]), (C[0], y0, C[1]), (C[0], y1, C[1]), (B[0], y1, B[1])], mat)
    if top:
        face(o, [(A[0], y1, A[1]), (B[0], y1, B[1]), (C[0], y1, C[1]), (D[0], y1, D[1])], mat)


def edges(P, min_len=0.0):
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L >= max(min_len, 0.1):
            yield a, b, L


def roof_details(o, P, h, seed, style="punch"):
    """Lift/plant room, then (near) AC units, black water tanks on flats, an antenna on offices."""
    A = abs(area2(P))
    if A < 120:
        return
    rnd = random.Random(str(seed))
    from shapely.geometry import Polygon
    c = Polygon(P).representative_point()
    cx, cn = centroid(P)
    if not pip((cx, cn), P):
        cx, cn = c.x, c.y
    # a room square to the longest wall, not a scaled copy of an awkward outline
    a, b, L = max(edges(P), key=lambda e: e[2])
    d = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    r_ = min(math.sqrt(A) * 0.22, 6.0)
    box_ = lambda x, n, hw, hd: [(x + d[0] * i * hw - d[1] * j * hd, n + d[1] * i * hw + d[0] * j * hd)
                                 for i, j in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    room = box_(cx, cn, r_ * 1.3, r_ * 0.8)
    if not all(pip(q, P) for q in room):
        room = box_(cx, cn, r_ * 0.6, r_ * 0.5)
    rise = rnd.choice((3.2, 3.8, 5.0))
    solid_prism(o, room, h, h + rise, Mat(PLANT), Mat(ROOF_TOP))
    o.near = True
    inner = inset(P, 2.0) or P
    xs, ns = [p[0] for p in inner], [p[1] for p in inner]
    placed, tries, want = 0, 0, min(5, int(A / 220) + 1)
    while placed < want and tries < 50:
        tries += 1
        px, pn = rnd.uniform(min(xs), max(xs)), rnd.uniform(min(ns), max(ns))
        if not pip((px, pn), inner) or pip((px, pn), room):
            continue
        if style == "resi" and placed < 3:
            solid_prism(o, circle(px, pn, 1.1, 6), h, h + 2.3, Mat(TANK))
        else:
            solid_prism(o, box_(px, pn, 1.3, 1.0), h, h + 1.5, Mat(ROOF_UNIT))
        placed += 1
    if style == "office" and h >= 50:
        solid_walls(o, circle(cx, cn, 0.22, 3), h + rise, h + rise + 9, Mat(ROOF_UNIT))
    o.near = False


def tower(o, P, f, base):
    """Ordinary flat-roofed building: facade walls, sometimes a stepped-back top, a parapet, and
    (near) relief by style: fins on offices and glass, balcony stacks on flats, ledges on the rest."""
    h, s, st = f["h"], f["strip"], ("glass" if f["glass"] else facade_style(f))
    rnd = random.Random("t" + str(f["id"]))
    roof = roof_mat(f)
    coping, fin = (Mat(c) for c in trim_colours(s))
    body, top_P, hb = h, P, h
    if h >= 38 and "roof_img" not in f and abs(area2(P)) > 380 and rnd.random() < 0.5:
        Q = inset(P, rnd.choice((2.2, 3.0)))
        if Q and abs(area2(Q)) > 0.5 * abs(area2(P)):
            hb = STRIP_M * math.floor((h - 5.0) / STRIP_M)
            top_P = Q
    u = 0.0
    for a, b, L in edges(P):
        u = wall_band(o, a, b, -SINK, hb, s, u, base=base)
    flat_cap(o, P, hb, roof)
    if top_P is not P:
        solid_walls(o, P, hb, hb + 1.0, coping)
        u = 0.0
        for a, b, L in edges(top_P):
            u = wall_band(o, a, b, hb, h, s, u)
        flat_cap(o, top_P, h, roof)
    crown = 2.2 if st == "glass" or (st == "office" and rnd.random() < 0.4) else 1.1
    solid_walls(o, top_P, h, h + crown, coping)
    if h >= 25:
        roof_details(o, top_P, h, f["id"], st)
    if h < 25:
        return h
    o.near = True
    y0 = BASE_H if base else 0.0
    if st in ("office", "glass"):
        step, out, w = (7.0, 0.45, 0.7) if st == "office" else (rnd.choice((5.25, 8.75)), 0.25, 0.3)
        for a, b, L in edges(P, 6.0):
            n = min(8, max(1, round(L / (step if h >= 55 else step * 1.5))))
            for k in range(n + 1):
                c = min(max(L * k / n, w / 2), L - w / 2)
                slab(o, a, b, c - w / 2, c + w / 2, out, y0, hb + 0.6, fin, top=False)
    elif st == "resi":
        for a, b, L in sorted(edges(P, 9.0), key=lambda e: -e[2])[:4 if h >= 55 else 2]:
            n, w = (1, 5.2) if L < 17 else (2, 5.2)
            for k in range(n):
                c = L * (k + 0.5) / n
                balcony_stack(o, a, b, c - w / 2, c + w / 2, 1.4, y0, hb - 0.4, s, coping)
    else:
        gap = rnd.choice((3, 4)) * 3.5
        for a, b, L in edges(P, 6.0):
            y = 7.0
            while y < hb - 2.0:
                slab(o, a, b, 0, L, 0.5, y - 0.25, y + 0.15, fin, sides=False)
                y += gap
    o.near = False
    return h


def balcony_stack(o, a, b, s0, s1, out, y0, y1, strip, mat):
    """Column of balconies standing proud of the wall: facade texture in front, plain cheeks"""
    L = math.hypot(b[0] - a[0], b[1] - a[1])
    d = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    pt = lambda s_: (a[0] + d[0] * s_ + d[1] * out, a[1] + d[1] * s_ - d[0] * out)
    A, B = pt(s0), pt(s1)
    # whole bays, starting on a balcony bay
    wall_band(o, A, B, y0, y1, strip, 3.5 / U_M)
    for p, q in (((a[0] + d[0] * s0, a[1] + d[1] * s0), A), (B, (a[0] + d[0] * s1, a[1] + d[1] * s1))):
        face(o, [(p[0], y0, p[1]), (q[0], y0, q[1]), (q[0], y1, q[1]), (p[0], y1, p[1])], mat)
    C, D = (a[0] + d[0] * s1, a[1] + d[1] * s1), (a[0] + d[0] * s0, a[1] + d[1] * s0)
    face(o, [(A[0], y1, A[1]), (B[0], y1, B[1]), (C[0], y1, C[1]), (D[0], y1, D[1])], mat)


def hip_roof(o, P, h, rise, mat):
    """Hipped roof on a four-sided plan: ridge along the longer axis"""
    m = lambda p, q, t=0.5: (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)
    d = lambda p, q: math.hypot(q[0] - p[0], q[1] - p[1])
    if d(P[0], P[1]) < d(P[1], P[2]):
        P = P[1:] + P[:1]                        # P0-P1 and P2-P3 are the long eaves
    e0, e1 = m(P[3], P[0]), m(P[1], P[2])
    t = min(0.45, 0.5 * d(P[1], P[2]) / max(d(e0, e1), 0.1))
    r0, r1 = m(e0, e1, t), m(e0, e1, 1 - t)
    v = lambda p, y: (p[0], y, p[1])
    face(o, [v(P[0], h), v(P[1], h), v(r1, h + rise), v(r0, h + rise)], mat)
    face(o, [v(P[2], h), v(P[3], h), v(r0, h + rise), v(r1, h + rise)], mat)
    face(o, [v(P[1], h), v(P[2], h), v(r1, h + rise)], mat)
    face(o, [v(P[3], h), v(P[0], h), v(r0, h + rise)], mat)


# ---------------------------------------------------------------- OSM helpers
def num(s):
    if not s:
        return None
    m = re.match(r"[-\d.]+", s.replace(",", "."))
    try:
        return float(m.group()) if m else None
    except ValueError:
        return None


def heights(t):
    h = num(t.get("height"))
    lv = num(t.get("building:levels"))
    if h is None and lv is not None:
        h = lv * FLOOR + 1.5
    minh = num(t.get("min_height"))
    ml = num(t.get("building:min_level"))
    if minh is None and ml is not None:
        minh = ml * FLOOR
    return h, (minh or 0.0)


def ring(geom):
    pts = [(p["lon"], p["lat"]) for p in geom]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    return pts


def to_local(pts, lon0, lat0):
    kx = 111320.0 * math.cos(math.radians(lat0))
    P = [((lo - lon0) * kx, (la - lat0) * M_LAT) for lo, la in pts]
    Q = []
    for p in P:
        if not Q or math.hypot(p[0] - Q[-1][0], p[1] - Q[-1][1]) > 0.2:
            Q.append(p)
    if len(Q) > 2 and math.hypot(Q[0][0] - Q[-1][0], Q[0][1] - Q[-1][1]) < 0.2:
        Q.pop()
    if len(Q) > 5:
        from shapely.geometry import Polygon
        g = Polygon(Q).simplify(SIMPLIFY)
        if g.geom_type == "Polygon" and len(g.exterior.coords) > 3:
            Q = list(g.exterior.coords)[:-1]
    if area2(Q) < 0:
        Q.reverse()
    return Q


# ---------------------------------------------------------------- collect features
raw = json.load(open(f"{OSM}/raw.json"))["elements"]
parts = json.load(open(f"{OSM}/parts.json"))["elements"]

# simHeaven_X-Africa-1-vfr has hand-made models of these (Time_tower, Hilton_Hotel,
# Kenyatta_International_Conference_Centre). If that pack is installed, don't draw ours on
# top of them; if it isn't, model them from OSM like every other tower.
HANDMADE_OSM = {"Times Tower": {1429682196, 1431934015, 1436349700},
                "Hilton": {239055333},
                "KICC": {123414928, 123414930, 1396270912, 1553682723}}   # tower/amphitheatre/saucer/podium
KICC_PODIUM = 1553682723
SIMHEAVEN_VFR = bool(XP_SCENERY) and os.path.exists(
    f"{XP_SCENERY}/simHeaven_X-Africa-1-vfr/Earth nav data/-10+030/-02+036.dsf")
SIMHEAVEN_HAS = set().union(*HANDMADE_OSM.values()) if SIMHEAVEN_VFR else set()
print("simHeaven X-Africa-1-vfr " + ("installed: KICC, Times Tower, Hilton left to it" if SIMHEAVEN_VFR
                                     else "not installed: modelling KICC, Times Tower, Hilton"))
BRITAM_OUTLINE = 1413935255
# 1413935254: a 133 m core part inside the tapered tower, which would poke through its faces
BRITAM_SKIP = {1412128802, 1412128801, 1413935254} | {x["id"] for x in parts if x["tags"].get("roof:shape") == "skillion"
                              and abs(x["geometry"][0]["lat"] + 1.3000) < 0.0005
                              and abs(x["geometry"][0]["lon"] - 36.8132) < 0.0005}

features = []   # dicts: pts(lonlat), t, h, minh, kind, id, name
part_centroids = []
for x in parts:
    t = x["tags"]
    if x["id"] in BRITAM_SKIP or x["id"] in SIMHEAVEN_HAS:
        continue
    pts = ring(x["geometry"])
    if len(pts) < 3:
        continue
    if x["id"] == BRITAM_OUTLINE:
        features.append(dict(id=x["id"], pts=pts, t={}, h=190.0, minh=0.0,
                             kind="britam", name="Britam Tower"))
        part_centroids.append((centroid(pts), 0.0))
        continue
    h, minh = heights(t)
    if h is None:
        continue
    if "building:part" in t:
        part_centroids.append((centroid(pts), minh))
    if h < 18 and x["id"] != KICC_PODIUM:
        continue
    features.append(dict(id=x["id"], pts=pts, t=t, h=h, minh=minh, kind="part", name=t.get("name", "")))

seen = {f["id"] for f in features}
floating_bases = []
for x in raw:
    t = x["tags"]
    if x["type"] != "way" or x["id"] in seen or x["id"] in SIMHEAVEN_HAS:
        continue
    pts = ring(x["geometry"])
    if t.get("leisure") == "stadium":
        if t.get("name") in ("Nyayo National Stadium", "Kasarani Stadium"):
            features.append(dict(id=x["id"], pts=pts, t=t, kind="stadium", name=t["name"],
                                 h=22.0 if "Nyayo" in t["name"] else 30.0, minh=0,
                                 roofed=(252, 288, 29.0, 25.0) if "Nyayo" in t["name"] else (0, 360, 37.0, 33.0)))
        continue
    if t.get("man_made") == "silo":
        features.append(dict(id=x["id"], pts=pts, t=t, kind="silo", name="NCPB silos", h=42.0, minh=0))
        continue
    if "building" not in t:
        continue
    h, minh = heights(t)
    inner = [m for c, m in part_centroids if pip(c, pts)]
    if inner and min(inner) <= 0.5:
        continue   # modelled by its building:parts
    if inner:      # its parts all start above ground: the outline is the base under them
        h = max(h or 0.0, min(inner))
        floating_bases.append(x["id"])
    elif not h or h < MIN_H:
        continue
    features.append(dict(id=x["id"], pts=pts, t=t, h=h, minh=minh, kind="bldg", name=t.get("name", "")))

if floating_bases:
    print(f"ground sections added under floating building:parts: {floating_bases}")
turbines = [(x["lon"], x["lat"]) for x in raw if x["type"] == "node"]

# core national landmarks: always modelled, whatever their height (osm_fetch "core" query).
# CORE_SPEC (by OSM way id, or relation member id) overrides height/colour from the user's
# street-view screenshots and adds the details built by build_core(); facades are picked by
# the compass bearing they face, checked against the OSM streets.
CORE_SPEC = {
    # Kenya National Archives: cream, 3 storeys, giant red columns with gold capitals on the
    # City Hall Way (S) and Moi Avenue (WSW) fronts, paired at the ends
    78308386: dict(h=14.0, wall=(222, 200, 140),
                   colonnades=[dict(face=179, n=8, paired=True, out=1.1, r=0.55, top=10.0,
                                    col=(150, 48, 42), cap=(205, 165, 70), beam=(226, 208, 156)),
                               dict(face=243, n=8, paired=True, out=1.1, r=0.55, top=10.0,
                                    col=(150, 48, 42), cap=(205, 165, 70), beam=(226, 208, 156))]),
    # McMillan Memorial Library: off-white neoclassical, columned portico + pediment to Banda St
    123357804: dict(h=10.0, wall=(226, 222, 208),
                    colonnades=[dict(face=154, n=6, out=3.5, r=0.45, top=8.0, col=(232, 230, 220),
                                     beam=(226, 222, 208), roof=True, pediment=2.6)]),
    123357801: dict(h=7.0, wall=(226, 222, 208)),
    123357803: dict(h=7.0, wall=(226, 222, 208)),
    # Nairobi City Hall (relation 21299747 members): dressed brown stone; the old City Hall
    # has a tall slim white-pillared portico with a flat canopy facing City Hall Way
    241193505: dict(h=13.0, wall=(146, 124, 98),
                    colonnades=[dict(face=154, n=9, out=5.0, r=0.3, top=9.0, col=(236, 236, 230),
                                     beam=(236, 236, 230), roof=True)]),
    241193506: dict(h=13.0, wall=(146, 124, 98)),
    241193507: dict(h=10.0, wall=(146, 124, 98)),
    241193508: dict(h=15.0, wall=(150, 130, 104)),
    # Parliament (relation 3224460): buff, 4 storeys around a courtyard, colour from OSM
    77397161: dict(h=4 * FLOOR + 1.5),
    # Nairobi Central Railway Station: buff stone, red-brown gabled roof, arcade to Station Rd
    499873616: dict(h=6.0, wall=(214, 196, 160), gable=4.0,
                    colonnades=[dict(face=333, n=30, out=3.0, r=0.35, top=4.2, col=(214, 196, 160),
                                     beam=(214, 196, 160), roof=True)]),
    # Jamia Mosque: grey-stone prayer hall (N) with three silver domes, two tall minarets and
    # two corner turrets, positions from the imagery corrected for its lean; white arcaded
    # courtyard ranges (S) and a green-domed gate pavilion on Banda St
    140320795: dict(jamia=True),
    # Westlands (osm_fetch "westlands"). Safaricom House 2 (W) and House (E), Waiyaki Way:
    # ~9-storey reflective blue-grey glass in light grey frames (street view); House 2 has
    # full-height blue glass drums at both front corners, House a green glass drum at its SE
    # corner
    241570054: dict(h=34.0, wall=(128, 156, 178), glass=True, crown=(2.0, (206, 206, 200)),
                    drums=[dict(face=200, end=0, r=3.2, col=(64, 104, 156)),
                           dict(face=200, end=1, r=3.2, col=(64, 104, 156))]),
    241570055: dict(h=36.0, wall=(120, 150, 170), glass=True, crown=(2.0, (206, 206, 200)),
                    drums=[dict(face=200, end=1, r=4.0, col=(82, 140, 120))]),
    # Nation Centre (1997, Kimathi St; street views from all sides): a ~10-storey white/grey
    # banded block with a concave SW face, the two OSM drums rising from its roof to 83 m
    # (levels 10-17). OSM's outline is only 10 levels and was dropped under the 55 m cut
    1408601890: dict(h=49.0, wall=(222, 222, 218), strip="band", flare=(1.0, 1.2, 0.0, (222, 222, 218))),
    123355543: dict(minh=49.0, h=78.5, wall=(222, 222, 218), strip="band", flare=(1.6, 1.2, 3.0, (226, 226, 222))),
    123355544: dict(minh=49.0, h=78.5, wall=(222, 222, 218), strip="band", flare=(1.6, 1.2, 3.0, (226, 226, 222))),
    # ABC Place mall: pink concrete, 4 storeys at the west end (street view)
    26989734: dict(h=13.0, wall=(196, 140, 122), name="ABC Place"),
    # CBK Pension Towers (2022, 110 m): camera-matched to street views from N and S, shape from an
    # aerial photo (photos/: Commons 172640599), see build_twin_slabs
    699395720: dict(wall=(172, 173, 174), cbk=dict(front=333.0, podium=24.0, width=19.5, depth=13.0, gap=1.6,
                                                   off=(7.0, -5.0), lean=7.0, peak=114.0, low=102.0,
                                                   glass=(40, 62, 78), frame=(150, 151, 152))),
    # Prism Tower (2018, 133 m; street views from the N, SE and below): pale blue-grey glass folded
    # into triangular facets, the tower zig-zagging up in 8 tiers, an open white frame crown
    1189990505: dict(wall=(178, 200, 212), prism=dict(tiers=8, twist=9.0, crown=7.0,
                                                      glass=(178, 200, 212), frame=(236, 238, 238))),
    # Bunge Tower (125 m): brown stone piers, dark bronze glass flanks (Expressway street view)
    1547851522: dict(wall=(146, 106, 88), bunge=dict(pier=60.0, strips=("stone", "bglass"), roof=(148, 143, 120))),
    222009878: dict(wall=(206, 160, 62), style="punch"),      # Nyayo House: ochre (street view)
    # Social Security House: off-white concrete grid (street view)
    239051499: dict(wall=(214, 214, 200), style="office"),
    # Britam Tower (2017, 200 m to the mast's tip, roof ~176 m judged from the photos; street views from N, W, SE): tapering faces of bronze-grey
    # glass to a flat top ~36% of the base, a blue glass V channel widening up each wide face
    1413935255: dict(wall=(178, 166, 138), tapered=dict(taper=0.36, roof=176.0, colour=(178, 166, 138),
                                                        vglass=(62, 128, 140), mast=24.0)),
}
# second batch (osm_fetch "more"): worship, civic, hotels, malls, campuses; low buildings that are
# easy to pick out from the air. Default heights where OSM has none
MORE_SPEC = {
    # --- worship. `extras` are parts placed by lat/lon (read off the imagery, lean-corrected):
    # see build_extras
    # All Saints' Cathedral: grey stone, red tiled nave and transepts
    105268971: dict(h=7.5, wall=(150, 144, 132), extras=[
        dict(k="gable", at=(-1.289379, 36.813459), half=30.9, wide=8.4, brg=2.1, eave=11.0, rise=6.0),
        dict(k="gable", at=(-1.289156, 36.813498), half=21.0, wide=6.5, brg=91.5, eave=10.0, rise=5.5)]),
    # Holy Family Basilica (photos): cream concrete, tall gabled nave and transept
    101814681: dict(h=9.0, wall=(204, 196, 166), extras=[
        dict(k="gable", at=(-1.287196, 36.820661), half=38.0, wide=8.5, brg=66.8, eave=17.0, rise=4.0),
        dict(k="gable", at=(-1.287214, 36.820745), half=22.0, wide=8.5, brg=148.0, eave=16.0, rise=4.0)]),
    1558490052: dict(wall=(176, 170, 146), campanile=(120, 114, 96)),       # its slim bell tower
    14115494: dict(h=5.0, wall=(150, 142, 126), extras=[                    # St Andrew's (PCEA)
        dict(k="gable", at=(-1.282726, 36.813448), half=21.2, wide=8.5, brg=167.1, eave=8.0, rise=5.0)]),
    # Khoja Mosque (photos): dark dressed stone, 3 storeys, clock tower with a silver dome
    125107762: dict(h=13.5, wall=(136, 124, 100), extras=[
        dict(k="tower", at=(-1.281595, 36.821564), wide=2.3, brg=20.0, h=21.0, col=(136, 124, 100),
             cap="dome", capcol=(200, 202, 204), clock=True)]),
    129380490: dict(h=9.0, wall=(224, 220, 208)),                           # Jamatkhana
    # East Africa Satsang Swaminarayan Temple (photo): cream, three tall shikhara spires
    446049106: dict(h=11.0, wall=(228, 206, 154), extras=[
        dict(k="spire", at=(-1.268733, 36.816231), r=3.2, y0=11.0, h=9.5, col=(214, 170, 122)),
        dict(k="spire", at=(-1.268784, 36.816205), r=3.6, y0=11.0, h=12.0, col=(214, 170, 122)),
        dict(k="spire", at=(-1.268835, 36.816178), r=3.2, y0=11.0, h=9.5, col=(214, 170, 122))]),
    # Shree Kutch Satsang temple, Langata Rd: OSM's way is the whole plot, outline from the imagery
    557003594: dict(h=14.0, wall=(206, 168, 138), outline=[
        (-1.329805, 36.798232), (-1.329787, 36.798852), (-1.329896, 36.798861), (-1.329905, 36.79904),
        (-1.330556, 36.799049), (-1.330565, 36.79887), (-1.330692, 36.79887), (-1.330692, 36.798259)],
        rim_domes=dict(step=14.0, r=1.9, col=(206, 160, 130)), extras=[
        dict(k="dome", at=(-1.330230, 36.798940), r=5.0, y0=14.0, col=(206, 160, 130))]),
    # Siri Guru Singh Sabha: ribbed white dome 25 m across
    21199610: dict(h=10.0, wall=(226, 218, 200), extras=[
        dict(k="dome", at=(-1.286196, 36.828982), r=12.4, y0=10.0, rise=0.72, col=(232, 228, 214), top=(205, 165, 70)),
        dict(k="dome", at=(-1.286381, 36.829067), r=3.1, y0=10.0, col=(232, 228, 214), top=(205, 165, 70))]),
    # Consolata Shrine (photo): folded grey roof coming down to a low eave, open concrete bell tower
    679226642: dict(h=3.5, wall=(134, 126, 114), extras=[
        dict(k="peak", pts=[(-1.267295, 36.802814), (-1.267575, 36.802799), (-1.267658, 36.80292),
                            (-1.267454, 36.803177), (-1.267219, 36.803147)], at=(-1.267377, 36.802976), y0=5.0, h=16.0),
        dict(k="tower", at=(-1.267264, 36.803123), wide=1.9, brg=20.0, h=24.0, col=(150, 142, 128), cap="flat",
             capcol=(150, 142, 128))]),
    129001264: dict(h=8.0, wall=(206, 202, 192), gable=4.0),                # Jubilee Christian Church
    1556156974: dict(h=9.0, wall=(214, 204, 184), gable=5.0),               # Nairobi Central SDA
    262588570: dict(h=15.0, wall=(214, 198, 168)),                          # Parklands Mosque
    # --- civic
    106302138: dict(h=17.0, wall=(176, 168, 154)), 123614169: dict(h=16.0, wall=(224, 214, 190)),
    1516207: dict(h=11.0, wall=(240, 238, 230)), 21500214: dict(h=12.0, wall=(190, 176, 148)),
    123713852: dict(h=11.0, wall=(214, 204, 184)),
    # Uhuru Gardens independence monument: three-legged white shaft, 24 m
    369119733: dict(h=0.6, wall=(200, 192, 172), monument=dict(at=(-1.324461, 36.799597), h=24.0, col=(226, 220, 204))),
    # --- hotels, malls, campuses (street views / photos; roofs from the imagery)
    290323492: dict(h=29.0, wall=(204, 190, 160)), 239940264: dict(h=22.0, wall=(196, 180, 150)),
    40925985: dict(wall=(212, 206, 192), style="office"),                   # InterContinental
    239044333: dict(wall=(216, 172, 160), style="punch"),                   # Villa Rosa Kempinski: pink
    # Panari Sky Centre (photo): tan podium, silver-blue glass slab
    663146547: dict(h=17.0, wall=(196, 176, 136), extras=[
        dict(k="slab", at=(-1.32901, 36.855931), half=36.7, wide=9.0, brg=118.8, y0=17.0, h=43.0, strip="prism",
             col=(176, 182, 184))]),
    238852394: dict(h=17.0, wall=(214, 196, 158)), 19282875: dict(h=18.0, wall=(222, 222, 218), strip="band"),
    26772773: dict(h=15.0, wall=(222, 222, 218), strip="band"), 95790444: dict(h=12.0, wall=(222, 216, 200)),
    95932150: dict(h=12.0, wall=(220, 204, 170)), 963923390: dict(h=20.0, wall=(190, 154, 130)),
    321619732: dict(h=17.0, wall=(222, 216, 200)), 21414875: dict(h=11.0, wall=(224, 210, 178)),
    105267056: dict(h=15.0, wall=(196, 170, 136)), 366626389: dict(h=15.0, wall=(222, 216, 200)),
    # Kenyatta University (photos): library with a blue glass drum under a dark scalloped crown;
    # administration with a glass entrance drum and a pointed roof
    555718442: dict(h=16.0, wall=(222, 216, 200), extras=[
        dict(k="drum", at=(-1.178237, 36.936502), r=19.5, y0=0.0, h=25.0, strip="podium", cone=3.0, flare=2.4,
             col=(92, 84, 82))]),
    515556355: dict(h=21.0, wall=(222, 214, 190), extras=[
        dict(k="drum", at=(-1.179647, 36.93631), r=8.6, y0=0.0, h=28.0, strip="podium", cone=5.0, flare=0.5,
             col=(150, 156, 156))]),
    # Two Rivers: "Eye of Nairobi" Ferris wheel (51 m across, plane bearing 114 deg, from the imagery)
    "wheel": dict(h=57.0, wall=(236, 238, 238), name="Two Rivers Ferris wheel",
                  wheel=dict(at=(-1.208391, 36.796609), r=25.5, hub=31.0, brg=113.8, col=(236, 238, 238), leg=(178, 40, 36))),
}
CORE_SPEC.update({k: v for k, v in MORE_SPEC.items() if k not in CORE_SPEC})
# ABC Place: the OSM outline (12 levels) is the whole tower complex; the two towers are cut
# out of it with boxes read off the imagery (lean-corrected), the rest is the dark glass podium.
# Salmon-pink towers with full-height dark blue glass bands; the taller north tower carries
# the "ABC PLACE" crown (street view)
ABC_OUTLINE = 1317733647
ABC_PARTS = [  # id, (S, W, N, E) or None = remainder, spec
    ("abcA", (-1.259610, 36.777783, -1.259389, 36.778085),
     dict(h=46.0, wall=(196, 140, 122), bands=(38, 52, 80), crown=(3.5, (196, 140, 122)))),
    ("abcB", (-1.259912, 36.777797, -1.259650, 36.778085),
     dict(h=40.0, wall=(196, 140, 122), bands=(38, 52, 80))),
    ("abcP", None, dict(h=12.0, wall=(52, 60, 72), glass=True)),
]
JAMIA = dict(hall_south=(-1.283649, 36.820711), axis=333.0,
             domes=[(-1.283202, 36.820528, 5.0, 15.5), (-1.283200, 36.820455, 3.2, 14.5),
                    (-1.283184, 36.820602, 3.2, 14.5)],                       # lat, lon, r, base
             turrets=[(-1.283216, 36.820436), (-1.283200, 36.820677)],
             minarets=[(-1.283507, 36.820432), (-1.283496, 36.820689)])
PARLIAMENT_TOWER = 1560748160      # building:part, 56 m clock tower
WALL_FIX = {PARLIAMENT_TOWER: (204, 160, 96)}   # ochre (photo)


# per-building edits from the viewer (source/overrides.json, in git): merged over CORE_SPEC
OVERRIDES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "overrides.json")
OVERRIDES = json.load(open(OVERRIDES_FILE)) if os.path.exists(OVERRIDES_FILE) else {}


def as_tuples(v):
    """JSON lists of 3 numbers (colours) back to tuples, recursively"""
    if isinstance(v, list) and len(v) == 3 and all(isinstance(x, (int, float)) for x in v):
        return tuple(v)
    if isinstance(v, dict):
        return {k: as_tuples(x) for k, x in v.items()}
    if isinstance(v, list):
        return [as_tuples(x) for x in v]
    return v


def with_override(key, spec):
    """spec with the viewer's edits for this building applied (one level deep for sub-dicts)"""
    ov = OVERRIDES.get(str(key))
    if not ov:
        return spec
    out = dict(spec)
    for k, v in as_tuples(ov).items():
        out[k] = {**out[k], **v} if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


for _k in OVERRIDES:
    _key = int(_k) if _k.isdigit() else _k
    CORE_SPEC[_key] = with_override(_k, CORE_SPEC.get(_key, {}))
if OVERRIDES:
    print(f"viewer edits: {len(OVERRIDES)} buildings from source/overrides.json")


def core_feature(fid, pts, t, holes=()):
    spec = CORE_SPEC.get(fid, {})
    h, minh = heights(t)
    f = dict(id=fid, pts=pts, t=t, h=spec.get("h") or h or 12.0, minh=minh, kind="part",
             name=t.get("name", ""), core=True, spec=spec, holes=list(holes))
    if "wall" in spec:
        WALL_FIX[fid] = spec["wall"]
    return f


if os.path.exists(f"{OSM}/core.json"):
    seen = {f["id"] for f in features}
    for x in json.load(open(f"{OSM}/core.json"))["elements"]:
        t = x["tags"]
        if x["id"] in seen or x["id"] in SIMHEAVEN_HAS:
            continue
        if x["type"] == "relation" and t.get("type") == "multipolygon":
            outers = [(m["ref"], ring(m["geometry"])) for m in x["members"]
                      if m.get("role") == "outer" and m.get("geometry")]
            inners = [ring(m["geometry"]) for m in x["members"] if m.get("role") == "inner" and m.get("geometry")]
            for ref, pts in outers:
                if ref in seen:
                    continue
                f = core_feature(ref, pts, t, [r for r in inners if pip(centroid(r), pts)])
                f["rel_name"] = t.get("name", "")
                f["name"] = ""            # one landmark-table entry per relation
                features.append(f)
            continue
        if x["type"] != "way" or "building" not in t:
            continue
        features.append(core_feature(x["id"], ring(x["geometry"]), t))
# CORE_SPEC also restyles ordinary towers (raw/parts features) by OSM id
for f in features:
    if f["id"] in CORE_SPEC and "spec" not in f:
        f["spec"] = CORE_SPEC[f["id"]]
        if "wall" in f["spec"]:
            WALL_FIX[f["id"]] = f["spec"]["wall"]
        if f["spec"].get("h"):
            f["h"] = f["spec"]["h"]
        if "minh" in f["spec"]:
            f["minh"] = f["spec"]["minh"]

if os.path.exists(f"{OSM}/westlands.json"):
    from shapely.geometry import Polygon, box
    seen = {f["id"] for f in features}
    for x in json.load(open(f"{OSM}/westlands.json"))["elements"]:
        if x["id"] in seen or x["type"] != "way":
            continue
        if x["id"] == ABC_OUTLINE:
            rest = Polygon(ring(x["geometry"])).buffer(0)
            for pid, bb, spec in ABC_PARTS:
                g = rest.intersection(box(bb[1], bb[0], bb[3], bb[2])) if bb else rest
                if bb:
                    rest = rest.difference(g)
                for k, part in enumerate(getattr(g, "geoms", [g])):
                    if part.geom_type != "Polygon" or part.area < 1e-9:
                        continue
                    CORE_SPEC[f"{pid}{k}"] = with_override(f"{pid}{k}", spec)
                    f = core_feature(f"{pid}{k}", list(part.exterior.coords)[:-1], {})
                    f["rel_name"] = "ABC Place"
                    features.append(f)
        elif x["id"] in CORE_SPEC:
            f = core_feature(x["id"], ring(x["geometry"]), x["tags"])
            if CORE_SPEC[x["id"]].get("name"):
                f["name"], f["rel_name"] = "", CORE_SPEC[x["id"]]["name"]
            features.append(f)

if os.path.exists(f"{OSM}/more.json"):
    seen = {f["id"] for f in features}
    done = [Polygon(f["pts"]).buffer(0) for f in features if f["kind"] in ("part", "bldg", "britam")]
    for x in json.load(open(f"{OSM}/more.json"))["elements"]:
        if x["id"] not in MORE_SPEC or x["id"] in seen or x["type"] == "node":
            continue
        mem = x.get("members")
        own = CORE_SPEC[x["id"]].get("outline")
        rings = [[(lo, la) for la, lo in own]] if own else [ring(x["geometry"])] if not mem else \
            [ring(m["geometry"]) for m in mem if m.get("role") == "outer" and m.get("geometry")]
        holes = [ring(m["geometry"]) for m in mem or [] if m.get("role") == "inner" and m.get("geometry")]
        for k, pts in enumerate(r for r in rings if len(r) > 3):
            f = core_feature(x["id"], pts, x["tags"], [r for r in holes if pip(centroid(r), pts)])
            if k:                     # further outer rings of a relation: same look, own id
                f["id"] = f"{x['id']}_{k}"
                WALL_FIX.update({f["id"]: f["spec"]["wall"]} if "wall" in f["spec"] else {})
            f["rel_name"], f["name"] = f["spec"].get("name") or x["tags"].get("name", ""), ""
            g = Polygon(pts).buffer(0)
            if any(g.intersection(d).area > 0.3 * min(g.area, d.area) for d in done):
                print(f"  {f['rel_name']}: already modelled, skipped")
                continue
            features.append(f)
    la, lo = CORE_SPEC["wheel"]["wheel"]["at"]
    d_ = 6.0 / M_LAT
    f = core_feature("wheel", [(lo - d_, la - d_), (lo + d_, la - d_), (lo + d_, la + d_), (lo - d_, la + d_)], {})
    f["rel_name"] = CORE_SPEC["wheel"]["name"]
    features.append(f)


# ---------------------------------------------------------------- core landmark details
GOLD, SILVER, MOSQUE_GREEN = (205, 165, 70), (196, 198, 200), (38, 120, 72)
JAMIA_STONE, JAMIA_WHITE, JAMIA_OCHRE = (128, 126, 120), (236, 234, 226), (214, 170, 90)
CLOCK_FACE, CLOCK_HAND = (240, 238, 228), (30, 30, 30)
TALANTA_SKIN, TALANTA_SEATS, TALANTA_FASCIA = (196, 199, 203), (176, 44, 44), (70, 72, 76)


def DETAIL_COLOURS():
    cs = {GOLD, SILVER, MOSQUE_GREEN, JAMIA_STONE, JAMIA_WHITE, JAMIA_OCHRE, CLOCK_FACE, CLOCK_HAND}
    for sp in list(CORE_SPEC.values()) + [p[2] for p in ABC_PARTS]:
        for c in sp.get("colonnades", []):
            cs |= {tuple(c[k]) for k in ("col", "cap", "beam") if k in c}
        cs |= {tuple(d["col"]) for d in sp.get("drums", [])}
        if "bands" in sp:
            cs.add(tuple(sp["bands"]))
        if "crown" in sp:
            cs.add(tuple(sp["crown"][1]))
        if "tapered" in sp:
            cs |= {tuple(sp["tapered"]["colour"]), tuple(sp["tapered"]["vglass"])}
        if "prism" in sp:
            cs |= {tuple(sp["prism"]["glass"]), tuple(sp["prism"]["frame"])}
        if "cbk" in sp:
            cs |= {tuple(sp["cbk"][k]) for k in ("glass", "frame")}
        if "tapered" in sp:
            cs.add(tuple(v * 0.7 for v in sp["tapered"]["colour"]))
        if "bunge" in sp:
            cs.add(tuple(sp["bunge"]["roof"]))
        if "flare" in sp:
            cs |= {tuple(sp["flare"][3]), (70, 74, 78)}
        for e in sp.get("extras", []):
            cs |= {tuple(e[k]) for k in ("col", "capcol", "top") if k in e}
        if "campanile" in sp:
            cs.add(tuple(sp["campanile"]))
        for k in ("rim_domes", "monument", "wheel"):
            cs |= {tuple(sp[k][c]) for c in ("col", "leg") if c in sp.get(k, {})}
    cs |= {tuple(c) for c in WALL_FIX.values()}
    cs |= {TALANTA_SKIN, TALANTA_SEATS, TALANTA_FASCIA}
    return sorted(cs)


def loc(lat, lon):
    return (lon - Ctx.lon0) * Ctx.kx, (lat - Ctx.lat0) * M_LAT


def circle(cx, cn, r, seg=8):
    return [(cx + r * math.cos(2 * math.pi * k / seg), cn + r * math.sin(2 * math.pi * k / seg)) for k in range(seg)]


def rect(c, u, nrm, u0, u1, d0, d1):
    """CCW rectangle spanning u0..u1 along unit u and d0..d1 along unit nrm from point c."""
    pt = lambda s, d: (c[0] + u[0] * s + nrm[0] * d, c[1] + u[1] * s + nrm[1] * d)
    R = [pt(u0, d0), pt(u1, d0), pt(u1, d1), pt(u0, d1)]
    return R if area2(R) > 0 else R[::-1]


def facing_edge(P, bearing, tol=35.0, outermost=False):
    """Longest edge of CCW P whose outward normal faces the compass bearing (or, with
    outermost, the one furthest out that way, e.g. the street front of a stepped outline)."""
    best = None
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        dx, dn = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dn)
        if L < 1:
            continue
        nx, nn = dn / L, -dx / L
        diff = abs((math.degrees(math.atan2(nx, nn)) - bearing + 180) % 360 - 180)
        key = (a[0] + b[0]) / 2 * nx + (a[1] + b[1]) / 2 * nn if outermost else L
        if diff <= tol and (best is None or key > best[0]):
            best = (key, L, a, (dx / L, dn / L), (nx, nn))
    return best[1:] if best else None


def dome(o, cx, cn, r, y0, mat, rise=1.15, seg=16, rings=6):
    """Hemisphere (rise > 1 = slightly pointed) on a circle of radius r at height y0."""
    us, vs = mat.uv(cx, cn)
    rows = []
    for i in range(rings + 1):
        phi = math.pi / 2 * i / rings
        rr, yy = r * math.cos(phi), y0 + r * rise * math.sin(phi)
        row = []
        for k in range(seg):
            t = 2 * math.pi * k / seg
            nx, ny, nz = math.cos(phi) * math.cos(t), math.sin(phi), math.cos(phi) * math.sin(t)
            row.append(o.vert(cx + rr * math.cos(t), yy, cn + rr * math.sin(t), nx, ny, nz, us, vs))
        rows.append(row)
    for i in range(rings):
        for k in range(seg):
            a, b = rows[i][k], rows[i][(k + 1) % seg]
            c, d = rows[i + 1][(k + 1) % seg], rows[i + 1][k]
            o.quad(a, b, c, d)
    return y0 + r * rise


def column(o, cx, cn, r, y0, y1, mat, seg=8):
    C = circle(cx, cn, r, seg)
    solid_walls(o, C, y0, y1, mat)
    flat_cap(o, C, y1, mat)


def colonnade(o, P, c):
    e = facing_edge(P, c["face"])
    if not e:
        return
    L, a, u, nrm = e
    n, r, out, top = c["n"], c["r"], c["out"], c["top"]
    n = max(2, min(n, int(L / (r * 6)) + 1))
    inset = r * 2.5
    if c.get("paired") and n >= 6:
        mid = [inset + r * 3.2 + (L - 2 * inset - r * 6.4) * k / (n - 3) for k in range(1, n - 3)]
        ss = [inset, inset + r * 3.2] + mid + [L - inset - r * 3.2, L - inset]
    else:
        ss = [inset + (L - 2 * inset) * k / (n - 1) for k in range(n)]
    col, beam = Mat(c["col"]), Mat(c["beam"])
    cap = Mat(c["cap"]) if "cap" in c else col
    shaft0 = 1.2 if "cap" in c else 0.0
    for s_ in ss:
        cx, cn = a[0] + u[0] * s_ + nrm[0] * out, a[1] + u[1] * s_ + nrm[1] * out
        if shaft0:   # plinth
            solid_prism(o, rect((cx, cn), u, nrm, -r * 1.3, r * 1.3, -r * 1.3, r * 1.3), -1.0, shaft0, beam)
        column(o, cx, cn, r, shaft0 or -1.0, top - 0.5, col)
        solid_prism(o, rect((cx, cn), u, nrm, -r * 1.25, r * 1.25, -r * 1.25, r * 1.25), top - 0.5, top, cap)
    u0, u1 = ss[0] - r * 1.6, ss[-1] + r * 1.6
    depth = out + r * 1.6
    bh = 0.6 if c.get("roof") and not c.get("pediment") else 1.0
    solid_prism(o, rect(a, u, nrm, u0, u1, -0.2, depth), top, top + bh, beam)
    if c.get("pediment"):
        y0, y1, um = top + bh, top + bh + c["pediment"], (u0 + u1) / 2
        us, vs = beam.uv(*a)
        pt = lambda s_, d: (a[0] + u[0] * s_ + nrm[0] * d, a[1] + u[1] * s_ + nrm[1] * d)
        for d, sign in ((depth, 1), (-0.2, -1)):   # front and back triangles
            A, B, C = pt(u0, d), pt(u1, d), pt(um, d)
            nx, nn = nrm[0] * sign, nrm[1] * sign
            i0, i1, i2 = (o.vert(A[0], y0, A[1], nx, 0, nn, us, vs), o.vert(B[0], y0, B[1], nx, 0, nn, us, vs),
                          o.vert(C[0], y1, C[1], nx, 0, nn, us, vs))
            o.tri(i0, i1, i2) if sign > 0 else o.tri(i0, i2, i1)
        for s0, s1 in ((u0, um), (um, u1)):        # sloping tops
            ys0, ys1 = (y0, y1) if s0 == u0 else (y1, y0)
            q = [o.vert(*(lambda p: (p[0], yy, p[1]))(pt(ss_, d)), 0, 1, 0, us, vs)
                 for ss_, yy, d in ((s0, ys0, -0.2), (s1, ys1, -0.2), (s1, ys1, depth), (s0, ys0, depth))]
            o.quad(q[0], q[3], q[2], q[1])
        return y1
    return top + bh


def holes_local(f):
    H = []
    for r in f.get("holes", []):
        Q = to_local(r, Ctx.lon0, Ctx.lat0)
        if len(Q) >= 3:
            H.append(Q[::-1])     # clockwise: walls face into the courtyard
    return H


def cap_with_holes(o, P, H, y, mat):
    import shapely
    from shapely.geometry import Polygon
    poly = Polygon(P, [h[::-1] for h in H])
    for tri in shapely.constrained_delaunay_triangles(poly).geoms:
        T = list(tri.exterior.coords)[:3]
        if area2(T) < 0:
            T = T[::-1]
        ids = [o.vert(p[0], y, p[1], 0, 1, 0, *mat.uv(p[0], p[1])) for p in T]
        o.tri(*ids)


def walls_and_cap(o, P, H, y0, y1, strip, roof):
    for R in [P] + H:
        u = 0.0
        for k in range(len(R)):
            u = wall_band(o, R[k - 1], R[k], y0, y1, strip, u)
    if H:
        cap_with_holes(o, P, H, y1, roof)
    else:
        flat_cap(o, P, y1, roof)


def gable_roof(o, P, h, rise, wall, roof):
    """Ridge along the long axis of P's minimum rectangle, gable ends in the wall colour."""
    ang, x0, x1, y0, y1 = min_rect(P)
    if x1 - x0 < y1 - y0:
        ang += math.pi / 2
        x0, x1, y0, y1 = y0, y1, -x1, -x0
    c, s_ = math.cos(ang), math.sin(ang)
    W = lambda uu, vv: (uu * c - vv * s_, uu * s_ + vv * c)
    ov = 0.5
    x0, x1, y0, y1 = x0 - ov, x1 + ov, y0 - ov, y1 + ov
    ym = (y0 + y1) / 2
    v3 = lambda p, y: (p[0], y, p[1])
    face(o, [v3(W(x0, y0), h), v3(W(x1, y0), h), v3(W(x1, ym), h + rise), v3(W(x0, ym), h + rise)], roof)
    face(o, [v3(W(x1, y1), h), v3(W(x0, y1), h), v3(W(x0, ym), h + rise), v3(W(x1, ym), h + rise)], roof)
    face(o, [v3(W(x1 - ov, y0 + ov), h), v3(W(x1 - ov, y1 - ov), h), v3(W(x1 - ov, ym), h + rise)], wall)
    face(o, [v3(W(x0 + ov, y1 - ov), h), v3(W(x0 + ov, y0 + ov), h), v3(W(x0 + ov, ym), h + rise)], wall)
    return h + rise


def build_clock_tower(o, P, f):
    """Parliament clock tower (photo): ochre shaft with small windows, a clock face on each
    side, open lantern on corner piers, a lattice-like crown and a flagpole."""
    h, wall = f["h"], Mat(f["wall"])
    shaft = h - 9.0
    u = 0.0
    for k in range(len(P)):
        u = wall_band(o, P[k - 1], P[k], -SINK, shaft, f["strip"], u)
    flat_cap(o, P, shaft, wall)
    cx, cn = centroid(P)
    face, hand = Mat(CLOCK_FACE), Mat(CLOCK_HAND)
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        dx, dn = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dn)
        if L < 3:
            continue
        ux, un, nx, nn = dx / L, dn / L, dn / L, -dx / L
        mx, mn = (a[0] + b[0]) / 2 + nx * 0.2, (a[1] + b[1]) / 2 + nn * 0.2
        r, yc = min(2.6, L * 0.33), shaft - 4.0
        for mat, rr, off in ((face, r, 0.0), (hand, r * 0.1, 0.1)):
            us, vs = mat.uv(0, 0)
            ctr = o.vert(mx + nx * off, yc, mn + nn * off, nx, 0, nn, us, vs)
            rim = [o.vert(mx + nx * off + ux * rr * math.cos(t), yc + rr * math.sin(t), mn + nn * off + un * rr * math.cos(t),
                          nx, 0, nn, us, vs) for t in [2 * math.pi * j / 16 for j in range(16)]]
            for j in range(16):
                o.tri(ctr, rim[(j + 1) % 16], rim[j])
        us, vs = hand.uv(0, 0)
        for ang, ln in ((math.radians(60), r * 0.55), (math.radians(-80), r * 0.8)):   # hour, minute
            ex, ey = math.cos(ang), math.sin(ang)
            px, py = -ey * 0.09, ex * 0.09
            q = [(0 + px, 0 + py), (ex * ln + px, ey * ln + py), (ex * ln - px, ey * ln - py), (0 - px, 0 - py)]
            ids = [o.vert(mx + nx * 0.1 + ux * qx, yc + qy, mn + nn * 0.06 + un * qx, nx, 0, nn, us, vs) for qx, qy in q]
            o.quad(*ids)
    # open lantern: corner piers, then cornice slab, then the crown
    for p in P:
        k = 0.85
        qx, qn = cx + (p[0] - cx) * k, cn + (p[1] - cn) * k
        solid_prism(o, circle(qx, qn, 0.7, 4), shaft, shaft + 4.5, wall)
    big = [(cx + (p[0] - cx) * 1.06, cn + (p[1] - cn) * 1.06) for p in P]
    solid_prism(o, big, shaft + 4.5, shaft + 5.3, wall)
    crown = [(cx + (p[0] - cx) * 0.7, cn + (p[1] - cn) * 0.7) for p in P]
    solid_walls(o, crown, shaft + 5.3, h - 1.2, wall)
    apex_roof(o, crown, h - 1.2, h, wall)
    column(o, cx, cn, 0.1, h, h + 5.0, Mat(STEEL), 4)
    return h


def minaret(o, cx, cn, h, r, wall, cap):
    column(o, cx, cn, r, -SINK, h * 0.72, wall)
    solid_prism(o, circle(cx, cn, r * 1.55), h * 0.72, h * 0.72 + 0.6, wall)
    column(o, cx, cn, r * 0.8, h * 0.72 + 0.6, h * 0.9, wall)
    solid_prism(o, circle(cx, cn, r * 1.25), h * 0.9, h * 0.9 + 0.4, wall)
    top = dome(o, cx, cn, r * 0.85, h * 0.9 + 0.4, cap, rise=1.5, seg=8, rings=4)
    column(o, cx, cn, 0.07, top, top + 1.2, Mat(GOLD), 4)


def build_jamia(o, P, f):
    from shapely.geometry import Polygon
    roof, stone, white, ochre = roof_mat(f), Mat(JAMIA_STONE), Mat(JAMIA_WHITE), Mat(JAMIA_OCHRE)
    green, silver = Mat(MOSQUE_GREEN), Mat(SILVER)
    sx, sn = loc(*JAMIA["hall_south"])
    b = math.radians(JAMIA["axis"])
    d = (math.sin(b), math.cos(b))                    # towards the qibla (prayer hall)
    e = (d[1], -d[0])
    big = 400.0
    half = lambda sgn: Polygon([(sx + e[0] * s1 + d[0] * s2, sn + e[1] * s1 + d[1] * s2)
                                for s1, s2 in ((-big, 0), (big, 0), (big, sgn * big), (-big, sgn * big))])
    poly = Polygon(P).buffer(0)

    def parts(g):
        return [g] if g.geom_type == "Polygon" else [x for x in getattr(g, "geoms", []) if x.geom_type == "Polygon"]

    def ccw(coords):
        Q = list(coords)[:-1]
        return Q if area2(Q) > 0 else Q[::-1]

    HALL_H, RANGE_H = 12.0, 8.0
    for g in parts(poly.intersection(half(1))):       # prayer hall: grey stone, white parapet
        Q = ccw(g.exterior.coords)
        solid_walls(o, Q, -SINK, HALL_H, stone)
        flat_cap(o, Q, HALL_H, roof)
        solid_walls(o, Q, HALL_H, HALL_H + 1.0, white)
    for g in parts(poly.intersection(half(-1))):      # courtyard ranges: white arcades, ochre bays
        Q = ccw(g.exterior.coords)
        court = g.buffer(-7.0, join_style=2)
        H = [ccw(c.exterior.coords)[::-1] for c in parts(court) if c.area > 50]
        for R in [Q] + H:
            solid_walls(o, R, -SINK, 3.6, ochre)
            solid_walls(o, R, 3.6, RANGE_H, white)
        cap_with_holes(o, Q, H, RANGE_H, roof)
    for lat, lon, r, base in JAMIA["domes"]:
        cx, cn = loc(lat, lon)
        column(o, cx, cn, r * 0.92, HALL_H, base, white, 16)
        dome(o, cx, cn, r, base, silver)
        column(o, cx, cn, 0.09, base + r * 1.15, base + r * 1.15 + 1.6, Mat(GOLD), 4)
    for lat, lon in JAMIA["turrets"]:
        minaret(o, *loc(lat, lon), 19.0, 0.9, white, green)
    for lat, lon in JAMIA["minarets"]:
        minaret(o, *loc(lat, lon), 30.0, 1.4, white, green)
    gate = facing_edge(P, 153.0, outermost=True)      # Banda St gate pavilion
    if gate:
        L, a, u, nrm = gate
        mid = (a[0] + u[0] * L / 2, a[1] + u[1] * L / 2)
        G = rect(mid, u, nrm, -4.5, 4.5, -7.0, 1.5)
        solid_walls(o, G, -SINK, 3.6, ochre)
        solid_walls(o, G, 3.6, 10.0, white)
        flat_cap(o, G, 10.0, white)
        gc = centroid(G)
        column(o, gc[0], gc[1], 3.0, 10.0, 11.0, white, 16)
        dome(o, gc[0], gc[1], 3.2, 11.0, green, rise=1.25)
        for p in G:
            column(o, gc[0] + (p[0] - gc[0]) * 0.9, gc[1] + (p[1] - gc[1]) * 0.9, 0.45, 10.0, 12.5, white)
    return 30.0


def face(o, pts, mat, uvs=None):
    """Flat polygon (3 or 4 points (x, y, north)) with its own normal; mat is a Mat, or uvs given.
    Objects are ATTR_no_cull but lit by the normal, so list points anticlockwise from outside."""
    a, b, c = pts[0], pts[1], pts[-1]
    e1 = [b[i] - a[i] for i in range(3)]
    e2 = [c[i] - a[i] for i in range(3)]
    # (x, up, north) is left-handed, hence e2 x e1
    n = (e2[1] * e1[2] - e2[2] * e1[1], e2[2] * e1[0] - e2[0] * e1[2], e2[0] * e1[1] - e2[1] * e1[0])
    L = math.sqrt(sum(v * v for v in n)) or 1
    n = [v / L for v in n]
    uvs = uvs or [mat.uv(p[0], p[2]) for p in pts]
    ids = [o.vert(*p, *n, *uv) for p, uv in zip(pts, uvs)]
    o.tri(*ids[:3])
    if len(ids) == 4:
        o.tri(ids[0], ids[2], ids[3])


def ruled(o, left, right, y0, y1, strip, z0=0.0, flat=False):
    """Facade between two edges given as functions of height, left(y) and right(y) -> (x, north),
    seen from outside; textured with a facade strip, floors counted from z0. Split at the strip's
    height, which also bends it along curved edges."""
    cuts = [y0] + [z0 + STRIP_M * k for k in range(math.floor((y0 - z0) / STRIP_M + 1e-6) + 1, 99)
                   if z0 + STRIP_M * k < y1 - 0.05] + [y1]
    a, b = left(y0), right(y0)
    W = math.hypot(b[0] - a[0], b[1] - a[1]) or 1
    d = ((b[0] - a[0]) / W, (b[1] - a[1]) / W)
    U = lambda p: ((p[0] - a[0]) * d[0] + (p[1] - a[1]) * d[1]) / U_M + 0.25
    for ya, yb in zip(cuts, cuts[1:]):
        cell = math.floor((ya - z0) / STRIP_M + 1e-6)
        va, vb = strip_v(strip, max(0, (ya - z0) / STRIP_M - cell)), strip_v(strip, min(1, (yb - z0) / STRIP_M - cell))
        la, ra, lb, rb = left(ya), right(ya), left(yb), right(yb)
        face(o, [(la[0], ya, la[1]), (ra[0], ya, ra[1]), (rb[0], yb, rb[1]), (lb[0], yb, lb[1])], None,
             [(U(la), va), (U(ra), va), (U(rb), vb), (U(lb), vb)])


def sign_face(o, key, pts):
    """pts: bottom left, bottom right, top right, top left"""
    _, _, _, _, w, h = atlas.place[key]
    face(o, pts, None, [atlas.uv_px(key, 0.5, h - 0.5), atlas.uv_px(key, w - 0.5, h - 0.5),
                        atlas.uv_px(key, w - 0.5, 0.5), atlas.uv_px(key, 0.5, 0.5)])


def build_twin_slabs(o, P, f):
    """CBK Pension Towers (aerial photos + street views from N and S): two crescents back to back
    on a glass podium, each bowing one way and leaning the other, the rear one the front one turned
    180 degrees. Each is a pair of grey clad fins with balcony floors recessed between them; the
    outer fin carries the triangulated glass and, above it, an open gold-lined crown under a top
    sloping from `peak` to `low`. Front glass faces bearing `front` (Harambee Avenue)."""
    c = f["spec"]["cbk"]
    b = math.radians(c["front"])
    back, rt = (-math.sin(b), -math.cos(b)), (-math.cos(b), math.sin(b))   # into the plot; right seen from the front
    cx, cn = centroid(P)
    ph, D, W = c["podium"], c["depth"], c["width"]
    grey, deck, plant = Mat(f["wall"]), Mat(c["frame"]), Mat(PLANT)
    pk, lo_ = c["peak"] - ph, c["low"] - ph          # above the podium
    zc = lo_ - 7.5                                   # crown opening starts
    zg = zc - 1.5                                    # glass top
    # edge line: a parabola bowing out at 0.4 of the height and leaning back over the base
    zm = 0.38 * pk
    lean = c["lean"] / ((pk - zm) ** 2 - zm ** 2)
    off = lambda z: lean * ((z - zm) ** 2 - zm ** 2)
    ox, oy = c["off"]                                # tower centre from the plot's, right / back

    def tower(sg):
        def at(x, d):                                # x right of the axis, d behind the outer face
            x, d = ox + sg * x, oy + sg * (d - D - c["gap"] / 2)
            return cx + rt[0] * x + back[0] * d, cn + rt[1] * x + back[1] * d
        pt = lambda x, d, z: (lambda q: (q[0], ph + z, q[1]))(at(x, d))
        L, R = (lambda z: off(z) - W / 2), (lambda z: off(z) + W / 2)
        E = lambda e, dx, d: (lambda y: at(e(y - ph) + dx, d))      # edge function for ruled()
        T = 1.6                                      # fin thickness
        hole = [(L(zc + 1.5) + 3.0, zc + 1.5), (R(zc + 1.5) - 3.0, zc + 1.5),
                (R(lo_) - 3.0, lo_ - 1.8), (L(pk - 6) + 2.8, pk - 6.0)]
        rim = [(L(zc), zc), (R(zc), zc), (R(lo_), lo_), (L(pk), pk)]
        clad = SP["clad"]
        for d0, d1, open_ in ((0, T, True), (D - T, D, sg > 0)):
            outer = d0 == 0
            # broad face looking out (outer fin) or at the other tower (inner fin), below the crown
            if outer:
                ruled(o, E(L, 0, 0), E(R, 0, 0), ph, ph + zc, clad, ph)
            else:
                ruled(o, E(R, 0, D), E(L, 0, D), ph, ph + zc, clad, ph)
            for dd, flip in ((d0, False), (d1, True)):      # crown, both sides of each fin
                quads = [[rim[k], rim[(k + 1) % 4], hole[(k + 1) % 4], hole[k]] for k in range(4)] if open_ \
                    else [rim]
                for q in quads:
                    q3 = [pt(x, dd, z) for x, z in (q[::-1] if flip else q)]
                    u = [((x + 40) / U_M, strip_v(clad, min(1, max(0, (z - zc) / 24)))) for x, z in (q[::-1] if flip else q)]
                    face(o, q3, None, u)
            ruled(o, E(L, 0, d1), E(L, 0, d0), ph, ph + pk, clad, ph)       # fin edges
            ruled(o, E(R, 0, d0), E(R, 0, d1), ph, ph + lo_, clad, ph)
            face(o, [pt(L(pk), d0, pk), pt(R(lo_), d0, lo_), pt(R(lo_), d1, lo_), pt(L(pk), d1, pk)], grey)
        # floors between the fins: slab edges and shaded glass
        ruled(o, E(L, 1.2, D - T), E(L, 1.2, T), ph, ph + zc, SP["balc"], ph)
        ruled(o, E(R, -1.2, T), E(R, -1.2, D - T), ph, ph + zc, SP["balc"], ph)
        face(o, [pt(L(zc), T, zc), pt(R(zc), T, zc), pt(R(zc), D - T, zc), pt(L(zc), D - T, zc)], deck)
        # gold slats up both sides of the crown and under its sloping top
        g0, g1 = strip_v(SP["gold"], 0.05), strip_v(SP["gold"], 0.95)
        gu = (D - 2 * T) / U_M
        for q in ([(L(zc) + .5, zc), (L(pk) + .7, pk - 1.2)], [(R(zc) - .5, zc), (R(lo_) - .7, lo_ - 0.8)],
                  [(L(pk) + .7, pk - 1.2), (R(lo_) - .7, lo_ - 0.8)]):
            (xa, za), (xb, zb) = q
            face(o, [pt(xa, D - T, za), pt(xa, T, za), pt(xb, T, zb), pt(xb, D - T, zb)], None,
                 [(0, g0), (gu, g0), (gu, g1), (0, g1)])
        # triangulated glass, standing proud of the outer fin
        gl, gr = (lambda z: L(z) + 2.3), (lambda z: R(z) - 3.4)
        G = 1.2
        ruled(o, E(gl, 0, -G), E(gr, 0, -G), ph, ph + zg, SP["tri"], ph)
        dark = Mat(c["glass"])
        n = 5
        for k in range(n):
            za, zb = zg * k / n, zg * (k + 1) / n
            face(o, [pt(gl(za), 0, za), pt(gl(za), -G, za), pt(gl(zb), -G, zb), pt(gl(zb), 0, zb)], dark)
            face(o, [pt(gr(za), -G, za), pt(gr(za), 0, za), pt(gr(zb), 0, zb), pt(gr(zb), -G, zb)], dark)
        face(o, [pt(gl(zg), -G, zg), pt(gr(zg), -G, zg), pt(gr(zg), 0, zg), pt(gl(zg), 0, zg)], grey)
        xm = (gl(zg - 6) + gr(zg - 6)) / 2
        sign_face(o, "cbk_glass", [pt(xm + dx, -G - 0.15, zg - dz)
                                   for dx, dz in ((-5, 9.0), (5, 9.0), (5, 2.5), (-5, 2.5))])
        # close up: projecting floor edges and the rooftop plant in the crown
        o.near = True
        for k in range(1, int(zc / 3.5) + 1):
            z = 3.5 * k
            for e, s_ in ((L, 1), (R, -1)):
                x0, x1 = e(z) + 0.2 * s_, e(z) + 1.25 * s_
                y0, y1 = (T, D - T) if s_ < 0 else (D - T, T)
                face(o, [pt(x0, y0, z - 1.1), pt(x0, y1, z - 1.1), pt(x0, y1, z), pt(x0, y0, z)], deck)
                face(o, [pt(x0, y0, z), pt(x0, y1, z), pt(x1, y1, z), pt(x1, y0, z)], deck)
        xc = (hole[0][0] + hole[1][0]) / 2
        for hw, z0, z1 in ((2.8, zc, zc + 5.0), (3.6, zc + 5.0, zc + 5.5), (2.4, zc + 7.5, zc + 8.0)):
            Q = [at(xc - hw, 3.5), at(xc + hw, 3.5), at(xc + hw, D - 3.5), at(xc - hw, D - 3.5)]
            solid_prism(o, Q if area2(Q) > 0 else Q[::-1], ph + z0, ph + z1, plant)
        o.near = False

    tower(1)
    tower(-1)

    # podium: grey bands and blue glass over the plot, a leaning frame with the name on the front
    # and gold louvres on the left flank and the roof
    H = [(p[0] - cx) * rt[0] + (p[1] - cn) * rt[1] for p in P]
    V = [(p[0] - cx) * back[0] + (p[1] - cn) * back[1] for p in P]
    x0, x1, d0, d1 = min(H), max(H), min(V), max(V)
    pw = lambda x, d: (cx + rt[0] * x + back[0] * d, cn + rt[1] * x + back[1] * d)
    def box_ring(m):
        Q = [pw(x0 + m, d0 + m), pw(x1 - m, d0 + m), pw(x1 - m, d1 - m), pw(x0 + m, d1 - m)]
        return Q if area2(Q) > 0 else Q[::-1]
    inner, rim_, up = box_ring(1.5), box_ring(0.2), box_ring(3.0)
    def glazed(Q, y0, y1, strip):
        for k in range(4):
            a, b_ = Q[k - 1], Q[k]
            ruled(o, lambda y: a, lambda y: b_, y0, y1, strip, y0)
    solid_walls(o, inner, -SINK, 0.3, deck)
    glazed(inner, 0.3, 4.2, SHOPFRONT)
    glazed(inner, 5.4, 16.0, SP["podium"])
    glazed(up, 17.4, ph - 1.4, SP["podium"])
    for Q, y0, y1 in ((rim_, 4.2, 5.4), (rim_, 16.0, 17.4), (box_ring(1.8), ph - 1.4, ph)):
        solid_walls(o, Q, y0, y1, deck)
        flat_cap(o, Q, y1, deck)
        flat_cap(o, Q, y0, deck, up=False)
    fx = lambda x, y: x - 6.0 * (y - 5) / 18                   # the frame leans left going up
    pf = lambda x, y, d: (lambda q: (q[0], y, q[1]))(pw(fx(x, y), d0 + d))
    fr = [(-9.0, 5.0), (13.0, 5.0), (13.0, ph - 0.5), (-9.0, ph - 0.5)]
    fi = [(-7.2, 6.6), (11.2, 6.6), (11.2, ph - 2.1), (-7.2, ph - 2.1)]
    for k in range(4):
        j = (k + 1) % 4
        face(o, [pf(*fr[k], -1.4), pf(*fr[j], -1.4), pf(*fi[j], -1.4), pf(*fi[k], -1.4)], deck)
        face(o, [pf(*fr[j], -1.4), pf(*fr[k], -1.4), pf(*fr[k], 3.2), pf(*fr[j], 3.2)], deck)
    v0, v1 = strip_v(SP["podium"], 0), strip_v(SP["podium"], 1)
    face(o, [pf(*q, -0.6) for q in fi], None, [(0.0, v0), (18.4 / U_M, v0), (18.4 / U_M, v1), (0.0, v1)])
    sign_face(o, "cbk_podium", [pf(-3.5, 9, -0.8), pf(7.5, 9, -0.8), pf(7.5, 18.5, -0.8), pf(-3.5, 18.5, -0.8)])
    gv0, gv1 = strip_v(SP["gold"], 0.05), strip_v(SP["gold"], 0.95)
    dm = (d0 + d1) / 2
    q = [pw(x0 + 1.2, dm + 9), pw(x0 + 1.2, dm - 5)]
    face(o, [(q[0][0], 5.4, q[0][1]), (q[1][0], 5.4, q[1][1]), (q[1][0], 16, q[1][1]), (q[0][0], 16, q[0][1])], None,
         [(0, gv0), (14 / U_M, gv0), (14 / U_M, gv1), (0, gv1)])
    for xa, xb in ((x0 + 3, ox - W / 2 - 4), (ox + W / 2 + 3, x1 - 3)):    # sloping roof louvres
        xb = min(xb, xa + 7.0)
        if xb - xa > 2.5:
            q = [pw(xa, d0 + 6), pw(xb, d0 + 6), pw(xb, d1 - 8), pw(xa, d1 - 8)]
            face(o, [(p_[0], y, p_[1]) for p_, y in zip(q, (ph + 3, ph + 3, ph + 1, ph + 1))], None,
                 [(0, gv0), (0, gv1), (0.12, gv1), (0.12, gv0)])
    return c["peak"]


def build_prism(o, P, f):
    """Prism Tower: the footprint's rectangle in `tiers` stacked tiers whose corners turn alternately
    -twist/+twist degrees, each face two flat triangles (diagonals alternating), so the glass folds
    into the zig-zag facets of the real tower; white frames along the folds close up, and an open
    glass crown with a white rim."""
    c = f["spec"]["prism"]
    h = f["h"]
    ang, x0, x1, y0, y1 = min_rect(P)
    ca, sa = math.cos(ang), math.sin(ang)
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    hx, hy = (x1 - x0) / 2 * c.get("shrink", 0.94), (y1 - y0) / 2 * c.get("shrink", 0.94)
    corners = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]

    def ring(rot, k=1.0):
        cr, sr = math.cos(rot) * k, math.sin(rot) * k
        out = []
        for u, v in corners:
            u, v = u * cr - v * sr + mx, u * sr + v * cr + my
            out.append((u * ca - v * sa, u * sa + v * ca))
        return out if area2(out) > 0 else out[::-1]

    glass, frame = Mat(c["glass"]), Mat(c["frame"])
    top = h - c["crown"]
    n = c["tiers"]
    tw = math.radians(c["twist"])
    ys = [top * k / n for k in range(n + 1)]
    rings = [ring(tw if k % 2 else -tw) for k in range(n + 1)]
    strip = SP["prism"]
    centre = (mx * ca - my * sa, mx * sa + my * ca)

    def bar(a, b, w=0.55):          # flat white strip along a fold, just off the glass
        m = [(a[i] + b[i]) / 2 for i in range(3)]
        out = (m[0] - centre[0], 0.0, m[2] - centre[1])
        L = math.hypot(out[0], out[2]) or 1
        out = (out[0] / L, 0.0, out[2] / L)
        d = [b[i] - a[i] for i in range(3)]
        s_ = (out[1] * d[2] - out[2] * d[1], out[2] * d[0] - out[0] * d[2], out[0] * d[1] - out[1] * d[0])
        L = math.sqrt(sum(v * v for v in s_)) or 1
        s_ = [v / L * w / 2 for v in s_]
        q = lambda p_, sg: tuple(p_[i] + out[i] * 0.18 + s_[i] * sg for i in range(3))
        us, vs = frame.uv(0, 0)
        ids = [o.vert(*p_, *out, us, vs) for p_ in (q(a, -1), q(b, -1), q(b, 1), q(a, 1))]
        o.quad(*ids)

    solid_walls(o, rings[0], -SINK, 0.0, glass)          # below ground, for sloping terrain
    for k in range(n):
        A, B = rings[k], rings[k + 1]
        for j in range(4):
            a0, a1 = (A[j - 1][0], ys[k], A[j - 1][1]), (A[j][0], ys[k], A[j][1])
            b0, b1 = (B[j - 1][0], ys[k + 1], B[j - 1][1]), (B[j][0], ys[k + 1], B[j][1])
            W = math.hypot(a1[0] - a0[0], a1[2] - a0[2]) / U_M
            v0, v1, u0 = strip_v(strip, 0), strip_v(strip, 1), j * 0.2
            A0, A1, B0, B1 = (u0, v0), (u0 + W, v0), (u0, v1), (u0 + W, v1)
            if k % 2:                                      # alternate the fold diagonal
                face(o, [a0, a1, b1], None, [A0, A1, B1])
                face(o, [a0, b1, b0], None, [A0, B1, B0])
            else:
                face(o, [a0, a1, b0], None, [A0, A1, B0])
                face(o, [a1, b1, b0], None, [A1, B1, B0])
            o.near = True
            bar(a0, b1) if k % 2 else bar(a1, b0)
            bar(a1, b1)
            bar(b0, b1)
            o.near = False
    R = rings[-1]
    flat_cap(o, R, top, frame)
    for k in range(4):                                     # open crown: glass screen, white rim
        a, b = R[k - 1], R[k]
        ruled(o, lambda y: a, lambda y: b, top, h - 1.0, strip, top)
    solid_walls(o, R, h - 1.0, h, frame)
    return h


def build_tapered_glass(o, P, f):
    """Britam Tower: louvred bronze faces tapering to a small flat top; on every face two teal glass
    channels rise from near the middle of the foot to the top corners; a lattice mast with rings."""
    c = f["spec"]["tapered"]
    roof = c.get("roof", f["h"])
    cx, cn = centroid(P)
    tf = c["taper"]
    vg, steel, dark = Mat(c["vglass"]), Mat(STEEL), Mat(tuple(v * 0.7 for v in c["colour"]))
    k_at = lambda y: 1 + (tf - 1) * max(y, 0) / roof
    solid_walls(o, P, -SINK, 0.0, dark)

    def on(p, y):
        k = k_at(y)
        return cx + (p[0] - cx) * k, cn + (p[1] - cn) * k
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        # floors: a shopfront storey, then the louvres
        ruled(o, lambda y: on(a, y), lambda y: on(b, y), 0.0, BASE_H, SHOPFRONT, 0.0)
        ruled(o, lambda y: on(a, y), lambda y: on(b, y), BASE_H, roof, SP["bronze"], 0.0)
        L = math.hypot(b[0] - a[0], b[1] - a[1])
        if L < c.get("v_min", 15.0):
            continue
        nx, nn = (b[1] - a[1]) / L, -(b[0] - a[0]) / L
        def onf(t, y):
            p = on((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), y)
            return p[0] + nx * 0.3, y, p[1] + nn * 0.3
        w0, w1 = 1.3 / L, 1.3 / (L * tf)                  # channel ~1.3 m wide top and bottom
        for t0, t1 in ((0.46, 0.05), (0.54, 0.95)):
            face(o, [onf(t0 - w0, 6), onf(t0 + w0, 6), onf(t1 + w1, roof - 1), onf(t1 - w1, roof - 1)], vg)
    T = [on(p, roof) for p in P]
    solid_walls(o, T, roof, roof + 1.5, dark)
    flat_cap(o, T, roof + 0.2, dark)
    y = roof
    for r_, frac in ((1.1, 0.45), (0.6, 0.85), (0.25, 1.0)):     # stepped mast
        solid_walls(o, circle(cx, cn, r_, 4), y, roof + c["mast"] * frac, steel)
        y = roof + c["mast"] * frac
    o.near = True
    for fr_, r_ in ((0.2, 2.6), (0.36, 2.3), (0.52, 2.0), (0.68, 1.6)):
        solid_walls(o, circle(cx, cn, r_, 8), roof + c["mast"] * fr_, roof + c["mast"] * fr_ + 0.5, steel)
    o.near = False
    o.obs(cx, roof + c["mast"] + 0.5, cn)
    return roof + c["mast"]


def build_bunge(o, P, f):
    """Bunge Tower (street view from the Expressway): two curved dark bronze glass flanks around
    brown stone piers, sides swelling slightly at mid-height, the piers rising above a roof that
    steps up to them, and a lattice mast."""
    c = f["spec"]["bunge"]
    h = f["h"]
    cx, cn = centroid(P)
    bulge = lambda y: 0.94 + 0.09 * math.sin(math.pi * min(1, max(0, y / h) * 0.8 + 0.12))
    on = lambda p, y: (cx + (p[0] - cx) * bulge(y), cn + (p[1] - cn) * bulge(y))
    stone = [math.hypot(P[k][0] - P[k - 1][0], P[k][1] - P[k - 1][1]) < c["pier"] and
             _notched(P, k) for k in range(len(P))]
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        solid_walls(o, [on(a, 0), on(b, 0)], -SINK, 0, Mat(f["wall"]))
        ruled(o, lambda y: on(a, y), lambda y: on(b, y), 0.0, h, SP[c["strips"][0 if stone[k] else 1]], 0.0)
    T = [on(p, h) for p in P]
    flat_cap(o, T, h, Mat(c["roof"]))
    top = [(cx + (p[0] - cx) * 0.45, cn + (p[1] - cn) * 0.45) for p in T]
    solid_prism(o, top, h, h + 6, Mat(f["wall"]))
    for r_, y0, y1 in ((1.0, h + 6, h + 14), (0.45, h + 14, h + 20)):
        solid_walls(o, circle(cx, cn, r_, 4), y0, y1, Mat(STEEL))
    o.obs(cx, h + 20.5, cn)
    return h + 6


def _notched(P, k):
    """edge k of P lies in the re-entrant piers rather than on the hull of the plan"""
    from shapely.geometry import Point, Polygon
    hull = Polygon(P).convex_hull.exterior
    a, b = P[k - 1], P[k]
    m = Point((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    return hull.distance(m) > 1.0 or any(hull.distance(Point(p)) > 1.5 for p in (a, b))


def spire(o, cx, cn, r, y0, h, mat):
    """Temple shikhara: curved eight-sided spire with a finial"""
    prof = [(0.0, 1.0), (0.25, 0.92), (0.5, 0.72), (0.75, 0.42), (0.92, 0.17)]
    for (t0, r0), (t1, r1) in zip(prof, prof[1:]):
        A, B = circle(cx, cn, r * r0, 8), circle(cx, cn, r * r1, 8)
        for k in range(8):
            face(o, [(A[k - 1][0], y0 + h * t0, A[k - 1][1]), (A[k][0], y0 + h * t0, A[k][1]),
                     (B[k][0], y0 + h * t1, B[k][1]), (B[k - 1][0], y0 + h * t1, B[k - 1][1])], mat)
    solid_prism(o, circle(cx, cn, r * 0.24, 6), y0 + h * 0.92, y0 + h * 0.96, mat)
    apex_roof(o, circle(cx, cn, r * 0.12, 4), y0 + h * 0.96, y0 + h * 1.08, Mat(GOLD))


def build_extras(o, items, top, roof, wall, strip):
    """Landmark parts placed by lat/lon in Ctx's frame (CORE_SPEC `extras`); returns the new top"""
    for e in items:
        cx, cn = loc(*e["at"])
        k = e["k"]
        if k in ("gable", "slab", "tower"):
            br = math.radians(e["brg"])
            u, v = (math.sin(br), math.cos(br)), (math.cos(br), -math.sin(br))
            hl, hw = e.get("half", e["wide"]), e["wide"]
            box_ = [(cx + u[0] * i * hl + v[0] * j * hw, cn + u[1] * i * hl + v[1] * j * hw)
                    for i, j in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
            if area2(box_) < 0:
                box_.reverse()
        if k == "gable":                # nave: plain walls from the ground, ridge along the bearing
            q = 0.0
            for a, b, _ in edges(box_):
                q = wall_band(o, a, b, 0.0, e["eave"], strip, q)
            top = max(top, gable_roof(o, box_, e["eave"], e["rise"], wall, roof))
        elif k == "slab":
            q = 0.0
            for a, b, _ in edges(box_):
                q = wall_band(o, a, b, e["y0"], e["h"], SP[e["strip"]], q)
            flat_cap(o, box_, e["h"], Mat(e["col"]))
            solid_walls(o, box_, e["h"], e["h"] + 1.2, Mat(e["col"]))
            roof_details(o, box_, e["h"], "slab")
            top = max(top, e["h"] + 1.2)
        elif k == "tower":
            h, col, cap = e["h"], Mat(e["col"]), Mat(e["capcol"])
            solid_walls(o, box_, 0.0, h, col)
            big = [(cx + (p[0] - cx) * 1.25, cn + (p[1] - cn) * 1.25) for p in box_]
            solid_prism(o, big, h, h + 0.8, col)
            flat_cap(o, big, h, col, up=False)
            if e["cap"] == "dome":
                solid_prism(o, circle(cx, cn, hw * 0.95, 8), h + 0.8, h + 2.6, col)
                top = max(top, dome(o, cx, cn, hw * 1.05, h + 2.6, cap, rise=0.9, seg=8, rings=3))
            else:
                top = max(top, h + 0.8)
            if e.get("clock"):
                for a, b, L in edges(box_):
                    slab(o, a, b, L / 2 - 1.1, L / 2 + 1.1, 0.12, h - 3.2, h - 1.0, Mat(CLOCK_FACE), sides=False, top=False)
        elif k == "dome":
            y = dome(o, cx, cn, e["r"], e["y0"], Mat(e["col"]), rise=e.get("rise", 1.1), seg=20 if e["r"] > 8 else 12,
                     rings=6 if e["r"] > 8 else 4)
            if "top" in e:
                apex_roof(o, circle(cx, cn, e["r"] * 0.09, 6), y - 0.1, y + e["r"] * 0.25, Mat(e["top"]))
            top = max(top, y)
        elif k == "spire":
            spire(o, cx, cn, e["r"], e["y0"], e["h"], Mat(e["col"]))
            top = max(top, e["y0"] + e["h"])
        elif k == "drum":               # glass drum, oversailing rim, shallow cone
            C, col = circle(cx, cn, e["r"], 20), Mat(e["col"])
            q = 0.0
            for a, b, _ in edges(C):
                q = wall_band(o, a, b, e["y0"], e["h"], SP[e["strip"]], q)
            B = circle(cx, cn, e["r"] + e["flare"], 20)
            for i in range(20):
                face(o, [(C[i - 1][0], e["h"], C[i - 1][1]), (C[i][0], e["h"], C[i][1]),
                         (B[i][0], e["h"] + 2.0, B[i][1]), (B[i - 1][0], e["h"] + 2.0, B[i - 1][1])], col)
            apex_roof(o, B, e["h"] + 2.0, e["h"] + 2.0 + e["cone"], col)
            top = max(top, e["h"] + 2.0 + e["cone"])
        elif k == "peak":               # folded roof: eaves polygon up to one off-centre apex
            Q = [loc(*p) for p in e["pts"]]
            if area2(Q) < 0:
                Q.reverse()
            for i in range(len(Q)):
                a, b = Q[i - 1], Q[i]
                face(o, [(a[0], e["y0"], a[1]), (b[0], e["y0"], b[1]), (cx, e["h"], cn)], roof)
            solid_walls(o, Q, 0.0, e["y0"], wall)
            top = max(top, e["h"])
    return top


def build_campanile(o, P, f):
    """Holy Family's bell tower: plain concrete shaft, louvred slots, a cross on top"""
    h = f["h"]
    solid_prism(o, P, -SINK, h, Mat(f["wall"]))
    dark = Mat(f["spec"]["campanile"])
    for a, b, L in edges(P, 2.0):
        slab(o, a, b, L * 0.3, L * 0.7, 0.08, 10.0, h - 2.0, dark, sides=False, top=False)
    cx, cn = centroid(P)
    solid_walls(o, rect((cx, cn), (1, 0), (0, 1), -0.2, 0.2, -0.2, 0.2), h, h + 5.0, dark)
    solid_prism(o, rect((cx, cn), (1, 0), (0, 1), -1.4, 1.4, -0.2, 0.2), h + 3.2, h + 3.6, dark)
    o.obs(cx, h + 5.3, cn)
    return h


def build_monument(o, c):
    """Uhuru Gardens: three raking legs merging into one tapering shaft"""
    cx, cn = loc(*c["at"])
    mat, h = Mat(c["col"]), c["h"]
    for k in range(3):
        t = math.radians(90 + 120 * k)
        d, w = (math.cos(t), math.sin(t)), (-math.sin(t), math.cos(t))
        prof = [(0.0, 7.5, 1.3), (5.0, 3.2, 1.2), (12.0, 1.5, 1.0), (h, 0.5, 0.35)]     # height, reach, half width
        for (y0, r0, w0), (y1, r1, w1) in zip(prof, prof[1:]):
            q = lambda r_, w_, y: (cx + d[0] * r_ + w[0] * w_, y, cn + d[1] * r_ + w[1] * w_)
            i0, i1 = max(r0 - 2.6, 0), max(r1 - 2.6, 0)
            face(o, [q(r0, -w0, y0), q(r0, w0, y0), q(r1, w1, y1), q(r1, -w1, y1)], mat)
            face(o, [q(r0, w0, y0), q(i0, w0, y0), q(i1, w1, y1), q(r1, w1, y1)], mat)
            face(o, [q(i0, -w0, y0), q(r0, -w0, y0), q(r1, -w1, y1), q(i1, -w1, y1)], mat)
    return h


def build_wheel(o, c):
    """Ferris wheel: two flat rims, spokes, cabins (near), and splayed legs either side of the hub"""
    cx, cn = loc(*c["at"])
    br = math.radians(c["brg"])
    u, v = (math.sin(br), math.cos(br)), (math.cos(br), -math.sin(br))      # in the plane / axle
    white, red, R_, hub = Mat(c["col"]), Mat(c["leg"]), c["r"], c["hub"]
    pt = lambda r_, t, q: (cx + u[0] * r_ * math.cos(t) + v[0] * q, hub + r_ * math.sin(t), cn + u[1] * r_ * math.cos(t) + v[1] * q)
    N = 28
    for q in (-1.3, 1.3):
        for k in range(N):
            t0, t1 = 2 * math.pi * k / N, 2 * math.pi * (k + 1) / N
            face(o, [pt(R_ - 0.9, t0, q), pt(R_, t0, q), pt(R_, t1, q), pt(R_ - 0.9, t1, q)], white)
        for k in range(N // 2):
            t = 4 * math.pi * k / N
            e = 0.16
            face(o, [pt(R_ - 0.9, t - e / R_, q), pt(R_ - 0.9, t + e / R_, q), pt(1.0, t + e, q * 0.8), pt(1.0, t - e, q * 0.8)], white)
    for q in (-4.5, 4.5):               # A-frame legs
        for sgn in (-1, 1):
            g = lambda s_, y, off: (cx + u[0] * s_ + v[0] * off, y, cn + u[1] * s_ + v[1] * off)
            w = 0.7
            face(o, [g(sgn * 13 - w, -SINK, q * 1.5), g(sgn * 13 + w, -SINK, q * 1.5), g(w, hub, q * 0.4), g(-w, hub, q * 0.4)], red)
    o.near = True
    for k in range(N):                  # cabins hang outside the rim
        x, y, n = pt(R_ + 0.9, 2 * math.pi * k / N, 0)
        solid_prism(o, rect((x, n), u, v, -0.9, 0.9, -0.9, 0.9), y - 1.1, y + 0.9, white)
    o.near = False
    o.obs(cx, hub + R_ + 2.0, cn)
    return hub + R_


def build_core(o, P, f):
    """Core landmark from CORE_SPEC: walls (with courtyards), roof, and its details."""
    sp = f.get("spec", {})
    if f["id"] == PARLIAMENT_TOWER:
        return build_clock_tower(o, P, f)
    if sp.get("jamia"):
        return build_jamia(o, P, f)
    if sp.get("cbk"):
        return build_twin_slabs(o, P, f)
    if sp.get("prism"):
        return build_prism(o, P, f)
    if sp.get("tapered"):
        return build_tapered_glass(o, P, f)
    if sp.get("bunge"):
        return build_bunge(o, P, f)
    if sp.get("wheel"):
        return build_wheel(o, sp["wheel"])
    if sp.get("campanile"):
        return build_campanile(o, P, f)
    h, roof = f["h"], roof_mat(f)
    H = holes_local(f)
    if sp.get("gable"):
        u = 0.0
        for k in range(len(P)):
            u = wall_band(o, P[k - 1], P[k], -SINK, h, f["strip"], u)
        top = gable_roof(o, P, h, sp["gable"], Mat(f["wall"]), roof)
    else:
        walls_and_cap(o, P, H, f["minh"] if f["minh"] > 0 else -SINK, h, f["strip"], roof)
        top = h
    if "flare" in sp:               # oversailing roof slab, on an open top storey if `open` is set
        out, th, gap, col = sp["flare"]
        cx, cn = centroid(P)
        r_ = math.sqrt(abs(area2(P)) / math.pi)
        big = [(cx + (p[0] - cx) * (1 + out / r_), cn + (p[1] - cn) * (1 + out / r_)) for p in P]
        if gap:
            solid_walls(o, [(cx + (p[0] - cx) * 0.8, cn + (p[1] - cn) * 0.8) for p in P], h, h + gap, Mat((70, 74, 78)))
            o.near = True
            for p in P[::2]:
                solid_walls(o, circle(p[0] * 0.97 + cx * 0.03, p[1] * 0.97 + cn * 0.03, 0.45, 4), h, h + gap, Mat(col))
            o.near = False
        solid_walls(o, big, h + gap, h + gap + th, Mat(col))
        flat_cap(o, big, h + gap + th, Mat(col))
        flat_cap(o, big, h + gap, Mat(col), up=False)
        top = h + gap + th
    for c in sp.get("colonnades", []):
        colonnade(o, P, c)
    if "rim_domes" in sp:           # small domes along the parapet
        c = sp["rim_domes"]
        for a, b, L in edges(P, c["step"]):
            n = round(L / c["step"])
            for k in range(n):
                t_ = (k + 0.5) / n
                q = (a[0] + (b[0] - a[0]) * t_ - (b[1] - a[1]) / L * 2.5, a[1] + (b[1] - a[1]) * t_ + (b[0] - a[0]) / L * 2.5)
                dome(o, *q, c["r"], h, Mat(c["col"]), rise=1.3, seg=8, rings=3)
    if "monument" in sp:
        top = max(top, build_monument(o, sp["monument"]))
    top = build_extras(o, sp.get("extras", []), top, roof, Mat(f["wall"]), f["strip"])
    if "bands" in sp:               # full-height glass band down the middle of each face
        band = Mat(sp["bands"])
        us, vs = band.uv(0, 0)
        for k in range(len(P)):
            a, b = P[k - 1], P[k]
            dx, dn = b[0] - a[0], b[1] - a[1]
            L = math.hypot(dx, dn)
            if L < 8:
                continue
            nx, nn = dn / L, -dx / L
            w = min(L * 0.36, 9.0)
            pt = lambda s_: (a[0] + dx / L * s_ + nx * 0.12, a[1] + dn / L * s_ + nn * 0.12)
            A, B = pt((L - w) / 2), pt((L + w) / 2)
            o.quad(o.vert(A[0], 4.0, A[1], nx, 0, nn, us, vs), o.vert(B[0], 4.0, B[1], nx, 0, nn, us, vs),
                   o.vert(B[0], h - 0.8, B[1], nx, 0, nn, us, vs), o.vert(A[0], h - 0.8, A[1], nx, 0, nn, us, vs))
    for d in sp.get("drums", []):   # full-height glass corner drums
        e = facing_edge(P, d["face"], 50.0)
        if e:
            L, a, u, _ = e
            cx, cn = (a[0] + u[0] * L * d["end"], a[1] + u[1] * L * d["end"])
            column(o, cx, cn, d["r"], -SINK, h + 1.0, Mat(d["col"]), 16)
    if "crown" in sp:               # parapet / sign crown in the given colour
        ch, col = sp["crown"]
        solid_walls(o, P, h, h + ch, Mat(col))
        top = max(top, h + ch)
    return top

# Talanta Stadium (Jamhuri / Ngong Rd), under construction: OSM only has its pitch, so the
# bowl is a rounded rectangle around that pitch, sized from the Ortho4XP imagery (~210 x 260 m)
if os.path.exists(f"{OSM}/kasongo.json"):
    pitch = next((e for e in json.load(open(f"{OSM}/kasongo.json"))["elements"] if e["id"] == 1466403080), None)
    if pitch:
        g = ring(pitch["geometry"])
        lo0, la0 = centroid(g)
        kx = 111320.0 * math.cos(math.radians(la0))
        # bowl base measured on the imagery: centre 3 m W / 13 m N of the pitch's vertex mean
        lo0, la0 = lo0 - 3.0 / kx, la0 + 13.0 / M_LAT
        A, B, N = 105.0, 130.0, 3.0          # semi-axes E-W / N-S (m), superellipse exponent
        rot = math.radians(1.0)              # pitch long axis is ~1 deg off north
        pts = []
        for k in range(48):
            t = 2 * math.pi * k / 48
            c, s_ = math.cos(t), math.sin(t)
            x = A * math.copysign(abs(c) ** (2 / N), c)
            n = B * math.copysign(abs(s_) ** (2 / N), s_)
            x, n = x * math.cos(rot) - n * math.sin(rot), x * math.sin(rot) + n * math.cos(rot)
            pts.append((lo0 + x / kx, la0 + n / M_LAT))
        features.append(dict(id="talanta", pts=pts, t={}, kind="stadium", name="Talanta Stadium",
                             h=38.0, minh=0, inner=0.50, talanta=True))


def sign_image(key, lines, bg, fg, w=128, h=64):
    """A sign as a small atlas image (call before atlas.pack())."""
    from PIL import ImageFont
    k = 4
    im = Image.new("RGB", (w * k, h * k), bg)
    d = ImageDraw.Draw(im)
    size = int(h * k / len(lines) * 0.86)
    while size > 8:
        font = ImageFont.load_default(size)
        if max(d.textlength(t, font=font) for t in lines) < w * k * 0.94:
            break
        size -= 2
    for i, t in enumerate(lines):
        d.text((w * k / 2, h * k * (i + 0.5) / len(lines)), t, fill=fg, font=font, anchor="mm",
               stroke_width=k // 2, stroke_fill=fg)
    atlas.add_img(key, np.asarray(im.resize((w, h), Image.LANCZOS)))


def point_feature(fid, lon, lat, kind, name, h, r=2.0):
    kx = 111320.0 * math.cos(math.radians(lat))
    dl, dn = r / kx, r / M_LAT
    pts = [(lon - dl, lat - dn), (lon + dl, lat - dn), (lon + dl, lat + dn), (lon - dl, lat + dn)]
    return dict(id=fid, pts=pts, t={}, kind=kind, name=name, h=h, minh=0)


report = []
# AIP HKNW AD 2.22 visual reference sites: real OSM buildings replace simHeaven's generic
# houses inside each site boundary. Default storeys per site.
SITES = [  # name, default levels, OSM boundary id
    ("Langata Barracks", 2, 26744501),
    ("Kenya Defence Forces Memorial Hospital", 3, 1544752632),
    ("KBC Ngong transmitter (WHISKY 1)", 1, 21187670),
]
site_bounds = {}   # name -> list of rings (lon, lat)
if os.path.exists(f"{OSM}/sites.json"):
    site_els = json.load(open(f"{OSM}/sites.json"))["elements"]
    ids = {sid: name for name, _, sid in SITES}
    for x in site_els:
        if x["id"] in ids and x["type"] == "way":
            site_bounds[ids[x["id"]]] = [ring(x["geometry"])]
        elif x["id"] in ids and x["type"] == "relation":
            site_bounds[ids[x["id"]]] = [ring(m["geometry"]) for m in x["members"]
                                         if m.get("role") == "outer" and m.get("geometry")]
    seen = {f["id"] for f in features}
    for x in site_els:
        t = x["tags"]
        if x["type"] == "relation" and x["id"] == 13995868:   # MONASTERY FINAL, 3 NM RWY 07
            for k, m in enumerate(m for m in x["members"] if m.get("role") == "outer" and m.get("geometry")):
                features.append(dict(id=f"sem{k}", pts=ring(m["geometry"]), t={},
                                     h=2 * FLOOR + 3, minh=0, kind="part", name="", site="seminary"))
            report.append("St. Thomas Aquinas Seminary (MONASTERY FINAL)")
            continue
        if x["type"] == "node" and t.get("man_made") == "mast":
            features.append(point_feature(x["id"], x["lon"], x["lat"], "mast", "KBC mast",
                                          num(t.get("height")) or 60.0, 1.2))
            continue
        if x["type"] != "way" or "building" not in t or x["id"] in seen or x["id"] in SIMHEAVEN_HAS:
            continue
        if t.get("building") in ("bridge", "roof"):
            continue
        pts = ring(x["geometry"])
        if len(pts) < 3:
            continue
        c = centroid(pts)
        site = next((sd for sd in SITES if any(pip(c, r) for r in site_bounds.get(sd[0], []))), None)
        if not site:
            continue
        h, minh = heights(t)
        if h is None:
            h = site[1] * FLOOR + 1.5
        features.append(dict(id=x["id"], pts=pts, t=t, h=h, minh=minh, kind="part", name="", site=site[0]))
        seen.add(x["id"])
    for name, _, _ in SITES:
        n = sum(1 for f in features if f.get("site") == name)
        if n:
            report.append(f"{name}: {n} buildings")

# AIP: "Visual Marker" beacon, black/white horizontal stripes, 100 ft white circle on ground
# position S01 24 00.01 E036 47 21.41 (Africa Nazarene University)
features.append(point_feature(-1, 36.0 + 47 / 60 + 21.41 / 3600, -(1 + 24 / 60 + 0.01 / 3600),
                              "beacon", "Visual Marker (Nazarene Univ.)", 12.0, 16.0))
# buildings removed by hand (viewer "Remove", or edit the file): one feature id per line
REMOVED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "removed.txt")
REMOVED = set()
if os.path.exists(REMOVED_FILE):
    for line in open(REMOVED_FILE):
        line = line.split("#")[0].strip()
        if line:
            REMOVED.add(line)
n0 = len(features)
features = [f for f in features if str(f["id"]) not in REMOVED]
if REMOVED:
    print(f"removed by hand: {n0 - len(features)} of {len(REMOVED)} listed in source/removed.txt")
print(f"features: {len(features)}  turbines: {len(turbines)}")

# downloaded imagery: fetch every tile pass 1 will look at in one parallel go
if IMAGERY == "open":
    need = set()
    for f in features:
        if f["kind"] not in ("part", "bldg", "britam", "silo", "stadium"):
            continue
        P = [gpx(lo, la) for lo, la in f["pts"]]
        ex, ey = lean_px(f["h"])
        m = 12 + 0.12 * f["h"] / MPP
        xs = [p[0] + ex * t for p in P for t in (0, 1)]
        ys = [p[1] + ey * t for p in P for t in (0, 1)]
        x0, y0, x1, y1 = int(min(xs) - m), int(min(ys) - m), int(max(xs) + m) + 1, int(max(ys) + m) + 1
        if (x1 - x0) * (y1 - y0) < 2500 * 2500:
            need.update(tiles_for(x0, y0, x1, y1))
    ortho.prefetch(need)

# ---------------------------------------------------------------- pass 1: colours from imagery
for f in features:
    if f["kind"] in ("part", "bldg", "britam", "silo"):
        analyse(f)
        if f["kind"] == "silo":
            f["glass"] = False
    elif f["kind"] == "stadium":
        h = f["h"]
        c = poly_crop(f["pts"], lean_px(h * 0.5))
        f["roof"] = ("img", c) if c else ("rgb", (170, 168, 160))
        wall = robust_colour(c[0], c[1]) if c else None
        f["wall"] = mix(wall, (235, 232, 222), 0.4) if wall else (215, 212, 204)
        f["glass"] = False

for f in features:
    if f["id"] in WALL_FIX and "wall" in f:
        f["wall"] = WALL_FIX[f["id"]]      # street-view colour beats the imagery sample
    if f.get("spec", {}).get("glass"):
        f["glass"] = True
bld = [f for f in features if "wall" in f and f["kind"] != "silo"]


def spread_colours(group, k_lum, k_chroma):
    """The imagery puts most towers in a narrow grey-beige band: push each facade away from
    the group mean (luma and chroma separately) so neighbouring towers stay distinguishable.
    Hue order is preserved; nothing is invented."""
    if len(group) < 3:
        return
    Y = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
    ys = np.array([Y(f["wall"]) for f in group])
    chroma = np.array([[c - Y(f["wall"]) for c in f["wall"]] for f in group])   # rgb minus luma
    my, mc = ys.mean(), chroma.mean(0)
    for f, y, c in zip(group, ys, chroma):
        f["wall_raw"] = f["wall"]
        ny = my + (y - my) * k_lum
        nc = mc + (c - mc) * k_chroma
        f["wall"] = tuple(float(np.clip(ny + v, 18, 245)) for v in nc)


tall = [f for f in bld if f["h"] >= 25 and f["kind"] != "stadium" and f["id"] not in WALL_FIX]
spread_colours([f for f in tall if not f["glass"]], 1.35, 1.8)
spread_colours([f for f in tall if f["glass"]], 1.2, 1.4)
# the facade sample at the silos is dominated by the red roof; the bin bottoms visible in
# the imagery are pale grey concrete
silo_wall = (208, 205, 196)
RESI = re.compile(r"apartment|residen|homes|suites|court|heights|garden|oak|villa|hill|park", re.I)


def facade_style(f):
    b, name = (f["t"].get("building") or "").lower(), f.get("name") or f["t"].get("name") or ""
    if f.get("spec", {}).get("style"):
        return f["spec"]["style"]
    if f.get("core") or f["h"] < 25 or f["kind"] == "stadium":
        return "punch"
    if b in ("apartments", "residential", "hotel") or RESI.search(name):
        return "resi"
    if b in ("commercial", "office", "government", "government_office", "retail") or f["h"] >= 75:
        return "office"
    return ("resi", "office", "punch")[int(hashlib.md5(str(f["id"]).encode()).hexdigest(), 16) % 3]


glass_X = [f["wall"] for f in bld if f["glass"]] or [(90, 110, 125)]
# colour weight: tall towers, and named core landmarks as if 100 m, get the most faithful strips
weight = lambda f: max(100.0 if f.get("core") else f["h"], 8) ** 1.5
PUNCH = []                                   # (style, colour) per strip
for st, k in N_STYLE.items():
    G = [f for f in bld if not f["glass"] and facade_style(f) == st]
    # named landmarks keep their exact colour (one strip per distinct one), the rest share
    own = []
    for f in sorted((f for f in G if f.get("spec") or f["id"] in WALL_FIX), key=weight, reverse=True):
        c = np.array(f["wall"], np.float32)
        if len(own) < k * 2 // 3 and all(np.abs(c - q).max() > 14 for q in own):
            own.append(c)
    rest = [f for f in G if not any(np.abs(np.array(f["wall"]) - q).max() <= 14 for q in own)]
    C = kmeans([f["wall"] for f in rest], k - len(own), [weight(f) for f in rest])
    C = np.vstack([np.array(own, np.float32).reshape(-1, 3), C])
    for f in G:
        f["strip"] = len(PUNCH) + int(np.argmin(((C - np.array(f["wall"])) ** 2).sum(1)))
    PUNCH += [(st, tuple(c)) for c in C]
GLASS_C = kmeans(glass_X, N_GLASS, [max(f["h"], 8) ** 1.5 for f in bld if f["glass"]] or None)
for f in bld:
    if f["glass"]:
        f["strip"] = N_PUNCH + int(np.argmin(((GLASS_C - np.array(f["wall"])) ** 2).sum(1)))
    if f.get("spec", {}).get("strip"):       # a landmark's own facade
        f["strip"] = SP[f["spec"]["strip"]]
    kind, val = f["roof"]
    if kind == "img":
        arr, mask, origin = val
        key = ("img", f["id"])
        atlas.add_img(key, arr)
        if f["h"] >= MIN_H and not f.get("spec"):
            atlas.pre[key] = 0.5
        elif f["kind"] != "stadium":            # malls: big enough to read at lower resolution
            atlas.pre[key] = min(1.0, 420 / max(arr.shape[:2]))
        f["roof_img"] = (key, origin)
    else:
        atlas.swatch(val)

for f in features:
    if f["kind"] == "silo":
        f["strip"] = BINS
        kind, val = f["roof"]
        if kind == "img":
            f["roof_img"] = (atlas.add_img(("img", f["id"]), val[0]), val[2])
        else:
            atlas.swatch(val)
atlas.facades(PUNCH, [tuple(c) for c in GLASS_C], silo_wall)
# fixed swatches used by masts, markers, stadium furniture
RED, WHITE, BLACK, STEEL = (178, 40, 36), (238, 238, 232), (28, 28, 28), (120, 122, 124)
SEATS = (150, 92, 86)
SILO_CAP = (140, 150, 142)             # grey-green roof cap edge seen in street view
BRICK = (176, 112, 78)                 # Ndula seed plant brick walls (street view)
for c in (RED, WHITE, BLACK, STEEL, PLANT, SEATS, (150, 146, 138), (92, 96, 104), tuple(v * 0.82 for v in PLANT), (150, 152, 150), silo_wall, SILO_CAP, BRICK):
    atlas.swatch(c)
for c in [*DETAIL_COLOURS(), TANK, *(c for k in range(BINS + 1) for c in trim_colours(k))]:
    atlas.swatch(c)
sign_image("cbk_glass", ["CBK", "PENSION", "TOWERS"], (44, 78, 98), (214, 164, 70))
sign_image("cbk_podium", ["CBK", "PENSION", "TOWERS"], (62, 98, 136), (214, 164, 70))
scale = atlas.pack()
if os.environ.get("ATLAS_REPORT"):
    use = {}
    for f in features:
        if "roof_img" in f:
            _, _, w_, h_, *_ = atlas.place[f["roof_img"][0]]
            k_ = (f["kind"], bool(f.get("spec")), "site" in f, int(f["h"] // 20) * 20)
            n_, a_, m_ = use.get(k_, (0, 0, 0))
            use[k_] = (n_ + 1, a_ + (w_ + 8) * (h_ + 8), max(m_, w_ * h_))
    print("roof imagery px by (kind, spec, site, height):", *sorted(use.items(), key=lambda t: -t[1][1])[:12], sep="\n  ")
print(f"atlas: {len(atlas.items)} items, roof imagery scale {scale:.2f} "
      f"({MPP / scale:.2f} m/px)")


def roof_mat(f):
    if "roof_img" in f:
        key, origin = f["roof_img"]
        sh = f.get("shift") or lean_px(f["h"] * 0.5 if f["kind"] == "stadium" else f["h"])
        return Mat(img=(key, origin, sh))
    return Mat(f["roof"][1])


# ---------------------------------------------------------------- special builders


def build_talanta(o, P, f):
    """Talanta Stadium (drone photo + renders): silver-grey facade crossed by a white diamond
    lattice, red/black Maasai shields at the four corners and mid-sides, a white cushioned roof
    ring sloping up to an oval opening, red seats. Low-poly: plain swatch colours."""
    h = f["h"]
    cx, cn = centroid(P)
    nP = len(P)
    skin, white, black, red = Mat(TALANTA_SKIN), Mat(WHITE), Mat(BLACK), Mat(RED)
    solid_walls(o, P, -SINK, h, skin)
    # stands: red seats from the facade top down to the pitch edge, low inner wall
    ki = f.get("inner", 0.5)
    inner = [(cx + (p[0] - cx) * ki, cn + (p[1] - cn) * ki) for p in P]
    seats = Mat(TALANTA_SEATS)
    us, vs = seats.uv(0, 0)
    for k in range(nP):
        a, b, ia, ib = P[k - 1], P[k], inner[k - 1], inner[k]
        o.quad(o.vert(a[0], h - 4, a[1], 0, 1, 0, us, vs), o.vert(b[0], h - 4, b[1], 0, 1, 0, us, vs),
               o.vert(ib[0], 3, ib[1], 0, 1, 0, us, vs), o.vert(ia[0], 3, ia[1], 0, 1, 0, us, vs))
    solid_walls(o, inner[::-1], -SINK, 3, skin)
    # roof ring: rounded shoulder at the facade top, rising gently to the opening's edge,
    # with a dark fascia hanging under the edge (the steel truss seen through the opening)
    ring_at = lambda kk: [(cx + (p[0] - cx) * kk, cn + (p[1] - cn) * kk) for p in P]
    profile = [(1.0, h), (0.96, h + 4.0), (0.57, h + 7.0)]
    wu, wv = white.uv(0, 0)
    for (k0, y0), (k1, y1) in zip(profile, profile[1:]):
        R0, R1 = ring_at(k0), ring_at(k1)
        for k in range(nP):
            o.quad(o.vert(R0[k - 1][0], y0, R0[k - 1][1], 0, 1, 0, wu, wv), o.vert(R0[k][0], y0, R0[k][1], 0, 1, 0, wu, wv),
                   o.vert(R1[k][0], y1, R1[k][1], 0, 1, 0, wu, wv), o.vert(R1[k - 1][0], y1, R1[k - 1][1], 0, 1, 0, wu, wv))
    edge = ring_at(0.57)
    solid_walls(o, edge[::-1], h + 1.0, h + 7.0, Mat(TALANTA_FASCIA))
    for k in range(0, nP, 2):       # floodlights along the opening's edge, aimed at the pitch
        ex, en = edge[k]
        dx, dn = cx - ex, cn - en
        L = math.hypot(dx, dn) or 1
        o.lights.append(f"LIGHT_PARAM spot_params_bb {ex:.2f} {h + 1.5:.2f} {-en:.2f} "
                        f"1 1 0.95 2.5 {dx / L * 2.5:.3f} -1.5 {-dn / L * 2.5:.3f} -2")

    # facade frame by arc length: point, tangent and outward normal at distance u
    cum = [0.0]
    for k in range(nP):
        a, b = P[k], P[(k + 1) % nP]
        cum.append(cum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
    perim = cum[-1]

    def seg_of(u):
        u %= perim
        k = max(0, min(nP - 1, bisect.bisect_right(cum, u) - 1))
        return k, u - cum[k]

    def frame(k):
        a, b = P[k], P[(k + 1) % nP]
        L = math.hypot(b[0] - a[0], b[1] - a[1]) or 1
        t = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
        return a, t, (t[1], -t[0])

    def at(u, off):
        k, d = seg_of(u)
        a, t, nr = frame(k)
        return (a[0] + t[0] * d + nr[0] * off, a[1] + t[1] * d + nr[1] * off), nr

    # white diamond lattice: straight diagonals crossing at mid-height, diamonds a full storey of
    # the facade tall; each diagonal is split at the facade's vertices so it hugs the curve
    n_d = max(8, round(perim / 36.0))
    W, y_lo, y_hi, tw = perim / n_d, 0.0, h, 2.2
    wu, wv = white.uv(0, 0)
    for j in range(n_d):
        for sgn in (1, -1):
            u0 = j * W
            cuts = sorted({0.0, W} | {((c - u0) * sgn) % perim for c in cum[:-1]
                                       if 0 < ((c - u0) * sgn) % perim < W})
            for s0, s1 in zip(cuts, cuts[1:]):
                um = u0 + sgn * (s0 + s1) / 2
                k, _ = seg_of(um)
                a, t, nr = frame(k)
                pts = []
                for sv in (s0, s1):
                    q, _ = at(u0 + sgn * sv, 0.25)
                    y = y_lo + (y_hi - y_lo) * sv / W
                    pts.append((q, y))
                (qa, ya), (qb, yb) = pts
                if sgn < 0:
                    (qa, ya), (qb, yb) = (qb, yb), (qa, ya)
                o.quad(o.vert(qa[0], ya - tw / 2, qa[1], nr[0], 0, nr[1], wu, wv),
                       o.vert(qb[0], yb - tw / 2, qb[1], nr[0], 0, nr[1], wu, wv),
                       o.vert(qb[0], yb + tw / 2, qb[1], nr[0], 0, nr[1], wu, wv),
                       o.vert(qa[0], ya + tw / 2, qa[1], nr[0], 0, nr[1], wu, wv))

    # Maasai shields: at the four corners and mid-sides, by angle around the centre
    def u_at_bearing(deg):
        best = None
        for k in range(nP):
            bx, bn = P[k][0] - cx, P[k][1] - cn
            d = abs((math.degrees(math.atan2(bx, bn)) - deg + 180) % 360 - 180)
            if best is None or d < best[0]:
                best = (d, cum[k])
        return best[1]

    def ellipse(u, yc, w, hh, off, mat, seg=14):
        k, d = seg_of(u)
        a, t, nr = frame(k)
        base = (a[0] + t[0] * d + nr[0] * off, a[1] + t[1] * d + nr[1] * off)
        mu, mv = mat.uv(0, 0)
        c = o.vert(base[0], yc, base[1], nr[0], 0, nr[1], mu, mv)
        ring_ids = []
        for i in range(seg):
            th = 2 * math.pi * i / seg
            x, y = w / 2 * math.cos(th), hh / 2 * math.sin(th)
            if seg > 8:                   # shields: a pointed leaf, not an oval
                y = hh / 2 * math.sin(th) * (0.72 + 0.28 * math.sin(th) ** 2)
                x = w / 2 * math.copysign(1 - (2 * y / hh) ** 2, math.cos(th)) if abs(math.cos(th)) > 1e-6 else 0
            ring_ids.append(o.vert(base[0] + t[0] * x, yc + y, base[1] + t[1] * x, nr[0], 0, nr[1], mu, mv))
        for i in range(seg):
            o.tri(c, ring_ids[i], ring_ids[(i + 1) % seg])

    def bar(u, y0, y1, w, off, mat):
        k, d = seg_of(u)
        a, t, nr = frame(k)
        mu, mv = mat.uv(0, 0)
        p0 = (a[0] + t[0] * (d - w / 2) + nr[0] * off, a[1] + t[1] * (d - w / 2) + nr[1] * off)
        p1 = (a[0] + t[0] * (d + w / 2) + nr[0] * off, a[1] + t[1] * (d + w / 2) + nr[1] * off)
        o.quad(o.vert(p0[0], y0, p0[1], nr[0], 0, nr[1], mu, mv), o.vert(p1[0], y0, p1[1], nr[0], 0, nr[1], mu, mv),
               o.vert(p1[0], y1, p1[1], nr[0], 0, nr[1], mu, mv), o.vert(p0[0], y1, p0[1], nr[0], 0, nr[1], mu, mv))

    yc = h * 0.5
    for deg in range(0, 360, 45):
        u = u_at_bearing(deg)
        ellipse(u, yc, 17.0, 34.0, 1.0, black)
        ellipse(u, yc, 12.0, 34.0, 1.3, red)
        bar(u, yc - 12.0, yc + 12.0, 1.1, 1.6, white)
        ellipse(u, yc, 3.0, 3.0, 1.7, white, seg=8)
    return h + 7.0


def build_stadium(o, P, f):
    if f.get("talanta"):
        return build_talanta(o, P, f)
    h = f["h"]
    cx, cn = centroid(P)
    ki = f.get("inner", 0.80)          # stand edge as a fraction of the outer outline
    inner = [(cx + (p[0] - cx) * ki, cn + (p[1] - cn) * ki) for p in P]
    s = f["strip"]
    u = 0.0
    for k in range(len(P)):
        u = wall_band(o, P[k - 1], P[k], -SINK, h, s, u)
    seats = roof_mat(f)
    for k in range(len(P)):
        a, b, ia, ib = P[k - 1], P[k], inner[k - 1], inner[k]
        e1 = (b[0] - a[0], 0, b[1] - a[1])
        e2 = (ia[0] - a[0], 4 - h, ia[1] - a[1])
        nx = e1[1] * e2[2] - e1[2] * e2[1]
        ny = e1[2] * e2[0] - e1[0] * e2[2]
        nz = e1[0] * e2[1] - e1[1] * e2[0]
        L = math.sqrt(nx * nx + ny * ny + nz * nz) or 1
        nx, ny, nz = nx / L, ny / L, nz / L
        if ny < 0:
            nx, ny, nz = -nx, -ny, -nz
        i0 = o.vert(a[0], h, a[1], nx, ny, nz, *seats.uv(*a))
        i1 = o.vert(b[0], h, b[1], nx, ny, nz, *seats.uv(*b))
        i2 = o.vert(ib[0], 4, ib[1], nx, ny, nz, *seats.uv(*ib))
        i3 = o.vert(ia[0], 4, ia[1], nx, ny, nz, *seats.uv(*ia))
        o.quad(i0, i1, i2, i3)
    u = 0.0
    inner_cw = inner[::-1]
    for k in range(len(inner_cw)):   # pitch-side wall (faces inwards)
        u = wall_band(o, inner_cw[k - 1], inner_cw[k], -SINK, 4, s, u)
    if f.get("roofed"):
        # the imagery on the stands above is really their roof seen from above: put it on a canopy
        # over them (all round at Kasarani, the west stand at Nyayo) with plain seats below
        lo_b, hi_b, y_out, y_in = f["roofed"]
        steel, roof = Mat(STEEL), roof_mat(f)
        tx = Mat((92, 96, 104))          # seats in the roof's shade
        for k in range(len(P)):
            a, b, ia, ib = P[k - 1], P[k], inner[k - 1], inner[k]
            brg = math.degrees(math.atan2(b[1] - a[1], -(b[0] - a[0]))) % 360    # outward normal
            if not lo_b <= brg <= hi_b:
                continue
            top_ = [(a[0], y_out, a[1]), (b[0], y_out, b[1]), (ib[0], y_in, ib[1]), (ia[0], y_in, ia[1])]
            face(o, top_, roof)
            ma, mb = [((p[0] + q[0]) / 2, (p[1] + q[1]) / 2) for p, q in ((a, ia), (b, ib))]
            ym = (h + 4) / 2 + 0.3                  # two tiers of seats
            face(o, [(p[0], y, p[1]) for p, y in zip((a, b, mb, ma), (h + .3, h + .3, ym, ym))], tx)
            face(o, [(p[0], y, p[1]) for p, y in zip((ma, mb, ib, ia), (ym, ym, 4.3, 4.3))], Mat(SEATS if "Nyayo" in f["name"] else (150, 146, 138)))
            face(o, [(ib[0], y_in - 1.2, ib[1]), (ia[0], y_in - 1.2, ia[1]), (ia[0], y_in, ia[1]), (ib[0], y_in, ib[1])], steel)
            solid_walls(o, circle(a[0], a[1], 0.6, 4), h, y_out, steel)
            solid_walls(o, [a, b], y_out - 1.5, y_out, steel)
    if f.get("canopy"):
        # roof canopy ring over the stands, lights along its inner edge aimed at the pitch
        white = Mat(WHITE)
        kc = ki + (1 - ki) * 0.35
        edge = [(cx + (p[0] - cx) * kc, cn + (p[1] - cn) * kc) for p in P]
        us, vs = white.uv(0, 0)
        for k in range(len(P)):
            a, b, ea, eb = P[k - 1], P[k], edge[k - 1], edge[k]
            q = [o.vert(a[0], h + 2, a[1], 0, 1, 0, us, vs), o.vert(b[0], h + 2, b[1], 0, 1, 0, us, vs),
                 o.vert(eb[0], h + 6, eb[1], 0, 1, 0, us, vs), o.vert(ea[0], h + 6, ea[1], 0, 1, 0, us, vs)]
            o.quad(*q)
        solid_walls(o, P, h, h + 2, white)
        for k in range(0, len(edge), 2):
            ex, en = edge[k]
            dx, dn = cx - ex, cn - en
            L = math.hypot(dx, dn) or 1
            o.lights.append(f"LIGHT_PARAM spot_params_bb {ex:.2f} {h + 5.5:.2f} {-en:.2f} "
                            f"1 1 0.95 2.5 {dx / L * 2.5:.3f} -1.5 {-dn / L * 2.5:.3f} -2")
        return h + 6
    # floodlight masts with lamp heads aimed at the pitch centre
    steel = Mat(STEEL)
    top = h + 18
    for p in (max(P), min(P), max(P, key=lambda q: q[1]), min(P, key=lambda q: q[1])):
        sq = [(p[0] - 1.0, p[1] - 1.0), (p[0] + 1.0, p[1] - 1.0), (p[0] + 1.0, p[1] + 1.0), (p[0] - 1.0, p[1] + 1.0)]
        solid_prism(o, sq, 0, top, steel)
        dx, dn = cx - p[0], cn - p[1]
        L = math.hypot(dx, dn) or 1
        dx, dn = dx / L, dn / L
        head = [(p[0] - 3 * dn, p[1] + 3 * dx), (p[0] + 3 * dn, p[1] - 3 * dx)]
        for k in range(5):
            t = k / 4
            lx = head[0][0] + (head[1][0] - head[0][0]) * t
            ln = head[0][1] + (head[1][1] - head[0][1]) * t
            o.lights.append(f"LIGHT_PARAM spot_params_bb {lx:.2f} {top + 1:.2f} {-ln:.2f} "
                            f"1 1 0.95 2.5 {dx * 2.5:.3f} -1.2 {-dn * 2.5:.3f} -2")
    return top


def min_rect(P):
    """Minimum-area bounding rectangle: (angle, x0, x1, y0, y1) in the rotated frame."""
    best = None
    for k in range(len(P)):
        a, b = P[k - 1], P[k]
        ang = math.atan2(b[1] - a[1], b[0] - a[0])
        c, s_ = math.cos(-ang), math.sin(-ang)
        R = [(p[0] * c - p[1] * s_, p[0] * s_ + p[1] * c) for p in P]
        xs, ys = [r[0] for r in R], [r[1] for r in R]
        A = (max(xs) - min(xs)) * (max(ys) - min(ys))
        if best is None or A < best[0]:
            best = (A, ang, min(xs), max(xs), min(ys), max(ys))
    return best[1:]


def build_silos(o, P, f):
    """NCPB Nairobi silo (street view): a grid of 9.2 m concrete bins under a flat roof deck
    with a grey-green cap, and a taller elevator tower with small windows at the north end."""
    h = f["h"]
    ang, x0, x1, y0, y1 = min_rect(P)
    if x1 - x0 < y1 - y0:                       # make u the long axis
        ang += math.pi / 2
        x0, x1, y0, y1 = y0, y1, -x1, -x0
    c, s_ = math.cos(ang), math.sin(ang)

    def world(u, v):
        return (u * c - v * s_, u * s_ + v * c)

    # the tower is at the north end (both street views)
    north_high = world(x1, 0)[1] > world(x0, 0)[1]
    TOWER, D = 18.0, 9.2
    tu0, tu1 = (x1 - TOWER, x1) if north_high else (x0, x0 + TOWER)
    bu0, bu1 = (x0, x1 - TOWER) if north_high else (x0 + TOWER, x1)
    rect = lambda a0, a1, b0, b1: [world(a0, b0), world(a1, b0), world(a1, b1), world(a0, b1)]
    roof = roof_mat(f)
    tower_strip = BINS
    prism(o, rect(tu0, tu1, y0, y1), h + 12, 0, tower_strip, roof)
    concrete = Mat(silo_wall)
    nu, nv = int((bu1 - bu0) // D), int((y1 - y0) // D)
    ou = bu0 + ((bu1 - bu0) - nu * D) / 2 + D / 2
    ov = y0 + ((y1 - y0) - nv * D) / 2 + D / 2
    for i in range(nu):
        for j in range(nv):
            cx, cn = world(ou + i * D, ov + j * D)
            if 0 < i < nu - 1 and 0 < j < nv - 1:
                continue                          # hidden inside the block
            circ = [(cx + 4.55 * math.cos(t), cn + 4.55 * math.sin(t)) for t in
                    [2 * math.pi * k / 16 for k in range(16)]]
            solid_walls(o, circ, -SINK, h - 1, concrete)
    deck = rect(bu0 - 0.3, bu1, y0 - 0.3, y1 + 0.3)
    solid_walls(o, deck, h - 1, h + 2, Mat(SILO_CAP))
    flat_cap(o, deck, h + 2, roof)
    flat_cap(o, deck, h - 1, Mat(SILO_CAP), up=False)
    return h + 12, nu * nv


# ---------------------------------------------------------------- pass 2: objects
def cell_key(f):
    lo, la = centroid(f["pts"])
    if f["kind"] in ("stadium", "silo"):
        return f"{f['kind']}_{f['id']}"
    if f["kind"] == "bldg" and f["h"] < 55 and not f.get("spec"):
        return f"m_{int((lo - 36) / 0.005)}_{int((la + 2) / 0.005)}"
    return f"c_{int((lo - 36) / 0.0025)}_{int((la + 2) / 0.0025)}"


clusters = {}
for f in features:
    clusters.setdefault(cell_key(f), []).append(f)

TEX_NAME, LIT_NAME = atlas.save()
dsf_objs, dsf_excl = [], []
feature_index = {}   # objects/<cell>.obj -> buildings and their triangle ranges (viewer)
for key, fs in sorted(clusters.items()):
    allpts = [p for f in fs for p in f["pts"]]
    lon0, lat0 = centroid(allpts)
    Ctx.set(lon0, lat0)
    o = Obj()
    if key.startswith("m_"):
        o.lod, o.lod_near = LOD_MID, 3000
    tallest = (0, None, None)
    near_starts = []     # same for its near-only details in o.near_i
    starts = []          # each building's first index in o.i (it ends where the next starts)
    for f in fs:
        starts.append((f, len(o.i)))
        near_starts.append(len(o.near_i))
        P = to_local(f["pts"], lon0, lat0)
        if len(P) < 3 or abs(area2(P)) < 0.5:
            continue
        t = f["t"]
        if f["kind"] == "stadium":
            top = build_stadium(o, P, f)
            report.append(f"{f['name']}: stadium bowl {f['h']:.0f} m, imagery stands, floodlights")
            tallest = max(tallest, (top, P, f), key=lambda z: z[0])
            continue
        if f["kind"] == "silo":
            top, n = build_silos(o, P, f)
            report.append(f"{f['name']}: {n} bins {f['h']:.0f} m + elevator tower {top:.0f} m, imagery roof")
            tallest = max(tallest, (top, P, f), key=lambda z: z[0])
            continue
        if f["kind"] == "mast":
            cx, cn = centroid(P)
            band = f["h"] / 7
            red, white = Mat(RED), Mat(WHITE)
            for k in range(7):   # aviation red/white bands
                solid_prism(o, P, k * band if k else -SINK, (k + 1) * band, red if k % 2 == 0 else white)
            o.obs(cx, f["h"] + 0.3, cn)
            o.obs(cx + 1.0, f["h"] / 2, cn)
            report.append(f"KBC Ngong mast: {f['h']:.0f} m")
            continue
        if f["kind"] == "beacon":
            cx, cn = centroid(P)
            post = [(cx + 1.3 * math.cos(a), cn + 1.3 * math.sin(a)) for a in [2 * math.pi * k / 12 for k in range(12)]]
            band = f["h"] / 6
            black, white = Mat(BLACK), Mat(WHITE)
            for k in range(6):   # alternate black and white horizontal stripes
                solid_prism(o, post, k * band if k else -SINK, (k + 1) * band, black if k % 2 == 0 else white)
            us, vs = white.uv(0, 0)  # 100 ft (30.5 m) diameter white circle on the ground
            seg = 48
            for k in range(seg):
                a0, a1 = 2 * math.pi * k / seg, 2 * math.pi * (k + 1) / seg
                q = [o.vert(cx + r * math.cos(a), 0.35, cn + r * math.sin(a), 0, 1, 0, us, vs)
                     for r, a in ((13.7, a0), (15.24, a0), (15.24, a1), (13.7, a1))]
                o.quad(q[0], q[3], q[2], q[1])
            report.append("Visual Marker beacon (Nazarene Univ.): striped post + 100 ft white circle")
            continue
        if f.get("spec") or f["id"] == PARLIAMENT_TOWER:
            top = build_core(o, P, f)
            report.append(f"{f.get('rel_name') or f['name'] or f['id']}: core landmark {top:.0f} m")
            tallest = max(tallest, (top, P, f), key=lambda z: z[0])
            continue
        if f["kind"] == "britam":
            top, _ = prism(o, P, 190, 0, f["strip"], roof_mat(f), taper=0.22, base=True)
            cx, cn = centroid(P)
            mast = [(cx + 0.8 * math.cos(a), cn + 0.8 * math.sin(a)) for a in [2 * math.pi * k / 6 for k in range(6)]]
            steel = Mat(STEEL)
            solid_walls(o, mast, 190, 198, steel)
            apex_roof(o, mast, 198, 200, steel)
            o.obs(cx, 200.5, cn)
            report.append("Britam Tower: tapered prism 190 m + mast 200 m")
            tallest = max(tallest, (190, top, f), key=lambda z: z[0])
            continue
        h, minh = f["h"], f["minh"]
        shape = (t.get("roof:shape") or "flat").lower()
        rh = num(t.get("roof:height")) or 0.0
        if shape in ("cone", "pyramidal", "dome", "onion") and rh >= h - minh:
            rh = h - minh
        if shape not in ("cone", "pyramidal", "dome", "onion"):
            shape = "flat"
        shop = "site" not in f and h >= 12 and minh <= 0
        if shape == "flat" and minh <= 0 and h >= 12:
            tower(o, P, f, shop)
            top = P
        else:
            hip = shape == "flat" and minh <= 0 and h < 9 and len(P) == 4 and abs(area2(P)) < 900
            top, _ = prism(o, P, h, minh, f["strip"], roof_mat(f), shape, rh, base=shop)
            if hip:
                w_ = min(math.hypot(P[i][0] - P[i - 1][0], P[i][1] - P[i - 1][1]) for i in range(4))
                hip_roof(o, P, h, min(2.6, w_ * 0.22), roof_mat(f))
            elif shape == "flat" and h >= 35:
                roof_details(o, P, h, f["id"], facade_style(f))
        if f["name"] and h >= 55:
            report.append(f"{f['name']}: {h:.0f} m")
        if h > tallest[0]:
            tallest = (h, top, f)
    if not o.i:
        continue
    # obstruction lights on the tallest structure of the cluster if >= 60 m
    if tallest[0] >= 60 and tallest[2]["kind"] not in ("britam",):
        P = tallest[1]
        for p in {max(P), min(P), max(P, key=lambda q: q[1]), min(P, key=lambda q: q[1])}:
            o.obs(p[0], tallest[0] + 0.5, p[1])
    name = f"{key}.obj"
    o.write(f"{OUT}/objects/{name}", TEX_NAME, LIT_NAME)
    ends = [i0 for _, i0 in starts[1:]] + [len(o.i)]
    base = len(o.i)      # details follow the buildings in the file
    near = [((base + a) // 3, (base + b) // 3) for a, b in zip(near_starts, near_starts[1:] + [len(o.near_i)])]
    def where(f):        # footprint centroid and radius, for the viewer and tools/fetch_photos.py
        lo, la = centroid(f["pts"])
        kx = 111320.0 * math.cos(math.radians(la))
        r = max(math.hypot((p[0] - lo) * kx, (p[1] - la) * M_LAT) for p in f["pts"])
        return dict(lat=round(la, 6), lon=round(lo, 6), r=round(r, 1))
    feature_index[f"objects/{name}"] = [
        dict(id=str(f["id"]), name=f.get("rel_name") or f.get("name") or f.get("site") or "",
             kind=f["kind"], h=round(f["h"], 1), tri0=i0 // 3, tri1=i1 // 3, near=nr, **where(f),
             wall=[round(c) for c in f["wall"]] if f.get("wall") else None, glass=bool(f.get("glass")),
             spec=f.get("spec") or None, edited=str(f["id"]) in OVERRIDES)
        for (f, i0), i1, nr in zip(starts, ends, near) if i1 > i0]
    dsf_objs.append((f"objects/{name}", lon0, lat0, 0.0))
    for f in fs:
        lons, lats = [p[0] for p in f["pts"]], [p[1] for p in f["pts"]]
        dsf_excl.append(((min(lons), min(lats), max(lons), max(lats)), ("obj", "fac", "for")))

# whole-site exclusion of simHeaven generic houses/facades: ~44 m cells whose centre is
# inside the site boundary (trees are kept)
CELL = 0.0004
for name, rings in site_bounds.items():
    for r in rings:
        w, s_, e, n = min(p[0] for p in r), min(p[1] for p in r), max(p[0] for p in r), max(p[1] for p in r)
        la = s_
        while la < n:
            lo = w
            while lo < e:
                if pip((lo + CELL / 2, la + CELL / 2), r):
                    dsf_excl.append(((lo, la, lo + CELL, la + CELL), ("obj", "fac")))
                lo += CELL
            la += CELL

def installed_objects(pack, tile="-02+036"):
    """(definition, lon, lat) of every object another installed pack places on a tile;
    empty if that pack (or DSFTool) isn't available."""
    f = f"{XP_SCENERY}/{pack}/Earth nav data/-10+030/{tile}.dsf"
    if not (XP_SCENERY and DSFTOOL and os.path.exists(f)):
        print(f"  {pack} {tile}: not installed, skipped")
        return []
    tmp = f"{OUT}/_{pack}{tile}.txt"
    subprocess.run([DSFTOOL, "--dsf2text", f, tmp], check=True, capture_output=True)
    defs, out = [], []
    with open(tmp) as fh:
        for line in fh:
            if line.startswith("OBJECT_DEF"):
                defs.append(line.split()[1])
            elif line.startswith("OBJECT "):
                _, i, lo, la, *_ = line.split()
                out.append((defs[int(i)], float(lo), float(la)))
    os.remove(tmp)
    return out


# never let an exclusion reach simHeaven's hand-made models (X-Africa-1-vfr: KICC, Times
# Tower, Hilton on this tile)
HANDMADE = [(lo, la) for _, lo, la in installed_objects("simHeaven_X-Africa-1-vfr")]
GUARD = 60.0


def box_dist(box, p):
    w, s_, e, n = box
    dx = max(w - p[0], 0, p[0] - e) * 111320 * math.cos(math.radians(p[1]))
    dy = max(s_ - p[1], 0, p[1] - n) * M_LAT
    return math.hypot(dx, dy)


n0 = len(dsf_excl)
dsf_excl = [(b, k) for b, k in dsf_excl if all(box_dist(b, h) > GUARD for h in HANDMADE)]
print(f"exclusions: {len(dsf_excl)} ({n0 - len(dsf_excl)} dropped near simHeaven hand-made models)")

# simHeaven X-Africa-6 places its own generic turbine on (older) OSM positions of the same
# Ngong farm, up to ~80 m off ours: exclude exactly those, so each turbine is drawn once
n_dup = 0
for d_, lo, la in installed_objects("simHeaven_X-Africa-6-scenery"):
    if d_.endswith("wind-turbine.obj") and any(
            math.hypot((lo - tlo) * 111320 * math.cos(math.radians(la)), (la - tla) * M_LAT) < 1500
            for tlo, tla in turbines):
        d = 12.0 / M_LAT
        dsf_excl.append(((lo - d, la - d, lo + d, la + d), ("obj",)))
        n_dup += 1
print(f"simHeaven duplicate Ngong turbines excluded: {n_dup}")

# ---------------------------------------------------------------- AIP painted markers
def axes(bearing):
    b = math.radians(bearing)
    return (math.sin(b), math.cos(b)), (math.cos(b), -math.sin(b))   # along, across (east, north)


def offset_ll(lat, lon, metres_along, bearing):
    b = math.radians(bearing)
    kx = 111320.0 * math.cos(math.radians(lat))
    return lat + metres_along * math.cos(b) / M_LAT, lon + metres_along * math.sin(b) / kx


def build_ndula(lat, lon):
    """Ndula Marker: gabled brick shed (Delmonte seed plant, Canary Rd) whose roof is
    painted in black and white squares. Position = Google pin; size/heading measured on
    the Google aerial (scale bar): ~26 x 13 m, ridge along 127 deg."""
    Ctx.set(lon, lat)
    o = Obj()
    (ax, an), (cx_, cn_) = axes(127.0)
    L, W, WALL, RISE, OH, SQ = 26.0, 13.0, 4.2, 3.2, 0.5, 1.8
    P = lambda s, t: (ax * s + cx_ * t, an * s + cn_ * t)
    base = [P(-L / 2, -W / 2), P(L / 2, -W / 2), P(L / 2, W / 2), P(-L / 2, W / 2)]
    if area2(base) < 0:
        base.reverse()
    brick = Mat(BRICK)
    solid_walls(o, base, -SINK, WALL, brick)
    for s_end in (-L / 2, L / 2):                         # gable triangles
        a, b, r = P(s_end, -W / 2), P(s_end, W / 2), P(s_end, 0)
        u, v = brick.uv(0, 0)
        nx, nn = ax * (1 if s_end > 0 else -1), an * (1 if s_end > 0 else -1)
        i0 = o.vert(a[0], WALL, a[1], nx, 0, nn, u, v)
        i1 = o.vert(b[0], WALL, b[1], nx, 0, nn, u, v)
        i2 = o.vert(r[0], WALL + RISE, r[1], nx, 0, nn, u, v)
        o.tri(i0, i1, i2)
    black, white = atlas.sw_uv(Mat(BLACK).key), atlas.sw_uv(Mat(WHITE).key)
    half = W / 2 + OH
    drop = RISE * OH / (W / 2)
    n_s, n_t = int(math.ceil((L + 2 * OH) / SQ)), int(math.ceil(math.hypot(half, RISE + drop) / SQ))
    for side in (-1, 1):                                  # two roof slopes
        eave_t, eave_y = side * half, WALL - drop
        nrm = (cx_ * side * RISE, half, cn_ * side * RISE)
        k = math.sqrt(sum(c * c for c in nrm))
        nx, ny, nn = nrm[0] / k, nrm[1] / k, nrm[2] / k
        for i in range(n_s):
            s0 = -L / 2 - OH + i * (L + 2 * OH) / n_s
            s1 = s0 + (L + 2 * OH) / n_s
            for j in range(n_t):
                f0, f1 = j / n_t, (j + 1) / n_t                 # 0 = eave, 1 = ridge
                uv = black if (i + j) % 2 else white
                q = []
                for s_, f_ in ((s0, f0), (s1, f0), (s1, f1), (s0, f1)):
                    x, n = P(s_, eave_t * (1 - f_))
                    q.append(o.vert(x, eave_y + (WALL + RISE - eave_y) * f_, n, nx, ny, nn, *uv))
                o.quad(*q)
    return o


def build_twin_bridge(lat, lon, bearing):
    """Twin Bridges marker (AIP: bridge painted black and white): striped parapets on the
    old bridge beside the Namanga Rd bridge, as seen in the user's street view."""
    Ctx.set(lon, lat)
    o = Obj()
    (ax, an), (cx_, cn_) = axes(bearing)
    L, HALF, T, SEG = 32.0, 3.8, 0.4, 2.0
    for side in (-1, 1):
        for i in range(int(L / SEG)):
            s0 = -L / 2 + i * SEG
            box = []
            for s_, t_ in ((s0, side * HALF - T / 2), (s0 + SEG, side * HALF - T / 2),
                           (s0 + SEG, side * HALF + T / 2), (s0, side * HALF + T / 2)):
                box.append((ax * s_ + cx_ * t_, an * s_ + cn_ * t_))
            if area2(box) < 0:
                box.reverse()
            solid_prism(o, box, -3.0, 1.2, Mat(BLACK) if i % 2 else Mat(WHITE))
    return o


NDULA = (-1.0324459, 37.2477668)                    # user's Google pin "NDULA MARKER"
o = build_ndula(*NDULA)
o.write(f"{OUT}/objects/marker_ndula.obj", TEX_NAME, LIT_NAME)
dsf_objs.append(("objects/marker_ndula.obj", NDULA[1], NDULA[0], 0.0))
d = 20.0 / M_LAT
dsf_excl.append(((NDULA[1] - d, NDULA[0] - d, NDULA[1] + d, NDULA[0] + d), ("obj", "fac")))
report.append("Ndula Marker: checkered gabled roof 26 x 13 m (tile -02+037)")

# street-view camera on the Namanga Rd bridge looking 310 deg at the old bridge; the road
# runs ~020 deg (imagery), the old bridge is ~22 m west of it
TWINB_CAM, ROAD = (-1.5738636, 36.929118), 20.0
la_, lo_ = offset_ll(*TWINB_CAM, 22.0, ROAD - 90)
la_, lo_ = offset_ll(la_, lo_, 8.0, ROAD)
TWINB = (la_, lo_)
o = build_twin_bridge(la_, lo_, ROAD)
o.write(f"{OUT}/objects/marker_twin_bridges.obj", TEX_NAME, LIT_NAME)
dsf_objs.append(("objects/marker_twin_bridges.obj", lo_, la_, 0.0))
report.append("Twin Bridges marker: black/white striped bridge parapets 32 m")

def build_water_tower(lat, lon):
    """Generic elevated water tower (no OSM/imagery detail available): four steel legs,
    white cylindrical tank with a cone roof, red obstruction light on top."""
    Ctx.set(lon, lat)
    o = Obj()
    steel, white = Mat(STEEL), Mat(WHITE)
    LEG_TOP, TANK_TOP, R = 22.0, 28.5, 4.6
    for sx, sn in ((-3, -3), (3, -3), (3, 3), (-3, 3)):
        leg = [(sx - 0.35, sn - 0.35), (sx + 0.35, sn - 0.35), (sx + 0.35, sn + 0.35), (sx - 0.35, sn + 0.35)]
        solid_prism(o, leg, -SINK, LEG_TOP, steel)
    for y in (8.0, 15.0):                                 # horizontal bracing rings
        brace = [(-3.4, -3.4), (3.4, -3.4), (3.4, 3.4), (-3.4, 3.4)]
        inner = [(-3.0, -3.0), (-3.0, 3.0), (3.0, 3.0), (3.0, -3.0)]
        solid_walls(o, brace, y, y + 0.5, steel)
        solid_walls(o, inner, y, y + 0.5, steel)
    tank = [(R * math.cos(t), R * math.sin(t)) for t in [2 * math.pi * k / 20 for k in range(20)]]
    solid_walls(o, tank, LEG_TOP, TANK_TOP, white)
    flat_cap(o, tank, LEG_TOP, white, up=False)
    apex_roof(o, tank, TANK_TOP, TANK_TOP + 2.0, white)
    o.obs(0, TANK_TOP + 2.3, 0)
    return o


# AIP HKNW AD 2.22 VFR route point LORESHO (water towers): exact towers unknown, so a generic
# tower at each published position (north arrival, State House departure)
for tag, (lat, lon) in (("arr", (-(1 + 13 / 60 + 43.211 / 3600), 36 + 42 / 60 + 8.997 / 3600)),
                        ("dep", (-(1 + 14 / 60 + 3 / 3600), 36 + 42 / 60 + 46 / 3600))):
    o = build_water_tower(lat, lon)
    o.write(f"{OUT}/objects/marker_loresho_{tag}.obj", TEX_NAME, LIT_NAME)
    dsf_objs.append((f"objects/marker_loresho_{tag}.obj", lon, lat, 0.0))
    d = 8.0 / M_LAT
    dsf_excl.append(((lon - d, lat - d, lon + d, lat + d), ("obj", "fac", "for")))
report.append("LORESHO water towers (AIP positions, generic model): 2 x 30 m")

TURBINE = "FlyAgi_Wind_Turbines/Onshore/Wind_turbine_onshore_0050_white.obj"
for lo, la in turbines:
    dsf_objs.append((TURBINE, lo, la, 90.0))
report.append(f"Ngong Hills wind farm: {len(turbines)} turbines (OpenSceneryX)")

# ---------------------------------------------------------------- DSF text (one per tile)
def tile_of(lon, lat):
    return math.floor(lat), math.floor(lon)


tiles = sorted({tile_of(lo, la) for _, lo, la, _ in dsf_objs})
for ts, tw in tiles:
    name = f"{ts:+03d}{tw:+04d}"
    objs = [o_ for o_ in dsf_objs if tile_of(o_[1], o_[2]) == (ts, tw)]
    excl = [e for e in dsf_excl if tile_of(e[0][0], e[0][1]) == (ts, tw)]
    defs = sorted({p for p, *_ in objs})
    with open(f"{OUT}/{name}.txt", "w") as f:
        f.write("I\n800\nDSF2TEXT\n\n")
        f.write("PROPERTY sim/planet earth\nPROPERTY sim/overlay 1\nPROPERTY sim/creation_agent HKNA_VFR_Landmarks\n")
        # without this X-Plane 11 only draws the objects at high "number of world objects";
        # 1/0 = every object (index >= 0) shows from the lowest object setting up (as WED's "Default")
        f.write("PROPERTY sim/require_object 1/0\n")
        for (w, s_, e, n), kinds in excl:
            box = f"{w - 0.00003:.7f}/{s_ - 0.00003:.7f}/{e + 0.00003:.7f}/{n + 0.00003:.7f}"
            for kind in kinds:
                f.write(f"PROPERTY sim/exclude_{kind} {box}\n")
        f.write(f"PROPERTY sim/west {tw}\nPROPERTY sim/east {tw + 1}\nPROPERTY sim/north {ts + 1}\nPROPERTY sim/south {ts}\n\n")
        for d_ in defs:
            f.write(f"OBJECT_DEF {d_}\n")
        f.write("\n")
        for p, lo, la, hdg in objs:
            f.write(f"OBJECT {defs.index(p)} {lo:.8f} {la:.8f} {hdg:.1f}\n")
    print(f"tile {name}: {len(objs)} objects, {len(excl)} exclusion boxes")


# ---------------------------------------------------------------- landmark coordinates table
def ll_centroid(pts):
    lo, la = centroid(pts)
    return la, lo


rows = {}   # section -> {name: (lat, lon, note, height_m)}


def add(section, name, lat, lon, note="", size=0.0):
    rows.setdefault(section, {})
    old = rows[section].get(name)
    if old is None or size > old[3]:
        rows[section][name] = (lat, lon, note, size)


AIP = "AIP visual references (HKNW AD 2.22)"
for f in features:
    k = f["kind"]
    la, lo = ll_centroid(f["pts"])
    if k == "britam":
        add("Towers", "Britam Tower", la, lo, "200 m", 200.0)
    elif k in ("part", "bldg") and f.get("name") and f["h"] >= 55:
        add("Towers", f["name"], la, lo, f"{f['h']:.0f} m", f["h"])
    elif k == "stadium":
        add("Stadiums", f["name"], la, lo, f"{f['h']:.0f} m stands", f["h"])
    elif k == "silo":
        add(AIP, "NCPB silos (Silos Marker, NE access lane)", la, lo, "42 m bins, 54 m tower", 54.0)
    elif k == "mast":
        add(AIP, f"KBC Ngong mast {f['h']:.0f} m (WHISKY 1)", la, lo, f"{f['h']:.0f} m", f["h"])
    elif k == "beacon":
        add(AIP, "Visual Marker beacon, Africa Nazarene Univ. (SE access lane)", la, lo, "12 m, 100 ft circle", 12.0)
    elif f.get("core"):
        add("Landmarks", f.get("rel_name") or f["name"], la, lo, f"{f['h']:.0f} m", f["h"])
    elif str(f["id"]).startswith("sem"):
        add(AIP, "St. Thomas Aquinas Seminary (MONASTERY FINAL, 3 NM RWY 07)", la, lo, "", f["h"])
for name, rings in site_bounds.items():
    la, lo = ll_centroid([p for r in rings for p in r])
    members = [f for f in features if f.get("site") == name]
    note = {"Langata Barracks": "RWY 07 final ~0.9 NM", "Kenya Defence Forces Memorial Hospital":
            "RWY 14 approach, cross >= 5900 ft"}.get(name, "")
    add(AIP, name, la, lo, f"{len(members)} buildings" + (f"; {note}" if note else ""),
        max((f["h"] for f in members), default=0.0))
add(AIP, "Ndula Marker (checkered roof, NE access lane)", *NDULA, "tile -02+037", 7.4)
add(AIP, "Twin Bridges marker (SE access lane)", *TWINB, "striped parapets", 1.2)
add(AIP, "LORESHO water tower (north arrival)", -(1 + 13 / 60 + 43.211 / 3600), 36 + 42 / 60 + 8.997 / 3600,
    "generic, 30 m", 30.5)
add(AIP, "LORESHO water tower (State House departure)", -(1 + 14 / 60 + 3 / 3600), 36 + 42 / 60 + 46 / 3600,
    "generic, 30 m", 30.5)
if turbines:
    add("Other", f"Ngong Hills wind farm ({len(turbines)} turbines, centre)",
        sum(t[1] for t in turbines) / len(turbines), sum(t[0] for t in turbines) / len(turbines), "50 m hubs", 50.0)
osm_by_id = {e["id"]: e for e in raw + parts if e["type"] == "way"}
for name, wid, h in (("KICC", 123414928, 105.0), ("Times Tower", 1436349700, 140.0), ("Hilton", 239055333, 80.0)):
    if wid in osm_by_id:
        if SIMHEAVEN_VFR:
            add("Other", f"{name} (simHeaven X-Africa's hand-made model)",
                *ll_centroid(ring(osm_by_id[wid]["geometry"])), "not modelled here", h)
        else:
            add("Towers", name, *ll_centroid(ring(osm_by_id[wid]["geometry"])), f"{h:.0f} m", h)

SECTIONS = ("Towers", "Landmarks", "Stadiums", AIP, "Other")
with open(f"{OUT}/landmarks.md", "w") as f:
    for section in SECTIONS:
        items = rows.get(section, {})
        if not items:
            continue
        f.write(f"\n### {section}\n\n| Landmark | Lat | Lon | Notes |\n|---|---|---|---|\n")
        for name, (la, lo, note, size) in sorted(items.items(), key=lambda kv: (-kv[1][3], kv[0])):
            f.write(f"| {name} | {la:.5f} | {lo:.5f} | {note} |\n")

# every landmark as plain text, tallest first: "lat lon height name [section] (notes)"
short = {"Towers": "tower", "Landmarks": "landmark", "Stadiums": "stadium", AIP: "AIP", "Other": "other"}
everything = [(size, name, la, lo, note, short[sec]) for sec in SECTIONS
              for name, (la, lo, note, size) in rows.get(sec, {}).items()]
with open(f"{OUT}/landmarks.txt", "w") as f:
    f.write("# HKNA VFR Landmarks, tallest first: lat lon height name [type] (notes)\n")
    for size, name, la, lo, note, tag in sorted(everything, key=lambda r: (-r[0], r[1])):
        extra = note if note and note != f"{size:.0f} m" else ""
        f.write(f"{la:.5f} {lo:.5f} {size:4.0f}m  {name} [{tag}]" + (f" ({extra})" if extra else "") + "\n")
print(f"objects: {len(dsf_objs)} placements, {len(dsf_excl)} exclusion boxes")
json.dump(feature_index, open(f"{OUT}/features.json", "w"))

# colour decisions, for checking against the imagery
with open(f"{OUT}/colours.json", "w") as f:
    json.dump([dict(id=str(b["id"]), name=b.get("name", ""), h=b["h"], pts=b["pts"], shift=b.get("shift"), roof_img="roof_img" in b, wall=b["wall"], wall_raw=b.get("wall_raw"), glass=b["glass"],
                    strip=b["strip"], strip_rgb=[float(c) for c in (PUNCH[b["strip"]][1] if b["strip"] < N_PUNCH else
                                                  GLASS_C[b["strip"] - N_PUNCH] if b["strip"] < BINS else b["wall"])])
               for b in bld], f)
