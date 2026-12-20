"""BioVision image pipeline (platform independent, numpy only + optional OpenCV).

Raw frame from the PiXarray 4400 (BIOP_512X1024, 12 modules, 2 banks):
    uint16, 2048 x 3072, little endian, 14-bit (0..16383).

Steps (sensor geometry from the machine's own factory Bioptics.cfg; verified by registering our
corrected frames against the original system's output for the same board):
    1. dark subtraction (dark frame at the same integration time)
    2. gain (flat-field) normalisation
    3. geometry: bank 2 (rows 1024..2047) is read out mirrored vertically,
       then each 512x1024 module is shifted by ModuleRowShifts/ModuleColumnShifts
    4. defect repair: rows/cols listed in [Camera Stich Map] (output coords),
       module gaps left by the shifts, plus automatically detected bad pixels
    5. optional: per-module gain balancing at the seams
Output is linear float32 transmission (1.0 = open beam).  Display/LUT/colour is
a separate, non-destructive step (see render()).
"""
from __future__ import annotations
import configparser, re
from dataclasses import dataclass, field
import numpy as np

H, W = 2048, 3072
MOD_H, MOD_W = 1024, 512
ROWS, COLS = 2, 6
DETECTOR_MAX = 16319                 # largest decoded value: (0x7F7F & 0x7FFF) >> 1


# ----------------------------------------------------------------- config
@dataclass
class SensorGeometry:
    row_shifts: list = field(default_factory=lambda: [-1] * 6 + [1, 0, 0, 0, 0, 0])
    col_shifts: list = field(default_factory=lambda: [-5, -3, -1, 1, 3, 5] * 2)
    bank2_vflip: bool = True
    stitch: list = field(default_factory=list)   # (kind, x0, x1, y0, y1)

    @classmethod
    def from_cfg(cls, path: str) -> "SensorGeometry":
        txt = open(path, errors="replace").read()
        g = cls()
        m = re.search(r"^ModuleRowShifts\s*=\s*(.+)$", txt, re.M)
        if m: g.row_shifts = [int(v) for v in m.group(1).split()]
        m = re.search(r"^ModuleColumnShifts\s*=\s*(.+)$", txt, re.M)
        if m: g.col_shifts = [int(v) for v in m.group(1).split()]
        sec = txt.split("[Camera Stich Map]", 1)[-1].split("\n[", 1)[0]
        for line in sec.splitlines():
            line = line.strip()
            mm = re.match(r"^(ROW|COL|RPW)\d+\s*=\s*([\d\s]+)$", line)   # 'RPW88' is a typo in the factory file
            if mm:
                v = [int(x) for x in mm.group(2).split()]
                if len(v) >= 4:
                    kind = "COL" if mm.group(1) == "COL" else "ROW"
                    g.stitch.append((kind, v[0], v[1], v[2], v[3]))
        return g


# ----------------------------------------------------------------- geometry
def to_output_geometry(img: np.ndarray, geo: SensorGeometry, fill=np.nan) -> tuple[np.ndarray, np.ndarray]:
    """Mirror bank 2, place each module with its shift. Returns (image, valid_mask)."""
    src = img.astype(np.float32, copy=True)
    if geo.bank2_vflip:
        src[MOD_H:] = src[MOD_H:][::-1]
    out = np.full((H, W), fill, np.float32)
    valid = np.zeros((H, W), bool)
    for r in range(ROWS):
        for c in range(COLS):
            k = r * COLS + c
            dy, dx = geo.row_shifts[k], geo.col_shifts[k]
            ys, xs = r * MOD_H, c * MOD_W
            y0, y1 = max(0, ys + dy), min(H, ys + MOD_H + dy)
            x0, x1 = max(0, xs + dx), min(W, xs + MOD_W + dx)
            # keep modules inside their own bank (don't bleed across the bank seam)
            y0 = max(y0, r * MOD_H); y1 = min(y1, (r + 1) * MOD_H)
            out[y0:y1, x0:x1] = src[y0 - dy:y1 - dy, x0 - dx:x1 - dx]
            valid[y0:y1, x0:x1] = True
    return out, valid


def stitch_mask(geo: SensorGeometry) -> np.ndarray:
    """Stitch-map entries are in RAW sensor coordinates (before bank-2 flip and module shifts)."""
    m = np.zeros((H, W), bool)
    for kind, x0, x1, y0, y1 in geo.stitch:
        m[max(0, y0):min(H, y1 + 1), max(0, x0):min(W, x1 + 1)] = True
    return m


# ----------------------------------------------------------------- defects
def detect_defects(dark: np.ndarray | None, gain: np.ndarray | None, k: float = 6.0) -> np.ndarray:
    """Bad pixels from calibration frames (raw sensor coords)."""
    bad = np.zeros((H, W), bool)
    try:
        import cv2
        med = lambda a: cv2.medianBlur(a.astype(np.float32), 5)
    except ImportError:  # slow fallback
        from scipy.ndimage import median_filter
        med = lambda a: median_filter(a, 5)
    if gain is not None:
        g = gain.astype(np.float32)
        rel = g / np.maximum(med(g), 1e-6)
        bad |= (rel < 0.6) | (rel > 1.6) | (g <= 0)
    if dark is not None:
        d = dark.astype(np.float32)
        r = d - med(d)
        s = 1.4826 * np.median(np.abs(r - np.median(r)))
        bad |= np.abs(r) > max(k * s, 200)
        bad |= d >= DETECTOR_MAX
    return bad


def inpaint_lines(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Fill masked pixels: separable linear interpolation, rows then columns,
    weighted by distance (good for thin row/column defects and module gaps)."""
    out = img.copy()
    bad = mask | ~np.isfinite(out)
    if not bad.any():
        return out
    def interp_1d(a, b):
        res = a.copy(); w = np.zeros_like(a)
        for i in range(a.shape[0]):
            m = b[i]
            if not m.any() or m.all():
                continue
            x = np.arange(a.shape[1])
            res[i, m] = np.interp(x[m], x[~m], a[i, ~m]); w[i, m] = 1
        return res, w
    # horizontal interpolation (fixes column defects / vertical gaps)
    h, wh = interp_1d(np.where(bad, 0, out), bad)
    # vertical interpolation (fixes row defects / horizontal gaps)
    vt, wv = interp_1d(np.where(bad, 0, out).T, bad.T); vt, wv = vt.T, wv.T
    # choose per pixel: distance to nearest good pixel along each axis -> prefer shorter span
    def span(b):
        # run length of bad pixels containing each pixel, along axis 1
        L = np.zeros(b.shape, np.int32)
        for i in range(b.shape[0]):
            row = b[i]
            if not row.any(): continue
            idx = np.flatnonzero(np.diff(np.r_[0, row.view(np.int8), 0]))
            for s, e in zip(idx[::2], idx[1::2]): L[i, s:e] = e - s
        return L
    sh = span(bad); sv = span(bad.T).T
    use_h = (sh <= sv) & (wh > 0) | (wv == 0)
    out[bad] = np.where(use_h, h, vt)[bad]
    return out


# ----------------------------------------------------------------- calibration
@dataclass
class Calibration:
    dark: np.ndarray            # raw coords, float32, dark at the flat's integration time
    flat: np.ndarray            # raw coords, float32, mean of flat frames (dark NOT subtracted)
    defects: np.ndarray         # raw coords, bool
    gain: np.ndarray = None     # derived

    def __post_init__(self):
        g = self.flat.astype(np.float32) - self.dark.astype(np.float32)
        good = ~self.defects & (g > 50)
        self.gain = np.where(good, g / np.median(g[good]), 1.0).astype(np.float32)

    @classmethod
    def from_frames(cls, darks, flats):
        dark = np.mean([d.astype(np.float32) for d in darks], axis=0)
        flat = np.mean([f.astype(np.float32) for f in flats], axis=0)
        defects = detect_defects(dark, flat - dark)
        return cls(dark, flat, defects)


def scale_dark(dark_a: np.ndarray, t_a: float, offset: np.ndarray, t_off: float, t: float) -> np.ndarray:
    """Linear dark model: dark(t) = offset + (dark_a - offset) * (t - t_off)/(t_a - t_off)."""
    return offset + (dark_a - offset) * ((t - t_off) / (t_a - t_off))


# ----------------------------------------------------------------- main process
def saturation_level(raw: np.ndarray, dark: np.ndarray, cal) -> float | None:
    """Gain-corrected signal at which pixels clip, or None if nothing saturated."""
    sat = (raw >= DETECTOR_MAX) & ~cal.defects
    if sat.sum() < 50:
        return None
    return float(np.median(((DETECTOR_MAX - dark.astype(np.float32)) / cal.gain)[sat]))


def process(raw: np.ndarray, dark: np.ndarray, cal: Calibration, geo: SensorGeometry,
            balance_modules: bool = True, despeckle_k: float = 5.0) -> np.ndarray:
    """Return linear transmission image (float32, ~1.0 = open beam), output geometry."""
    x = raw.astype(np.float32) - dark.astype(np.float32)
    x = x / cal.gain
    c = saturation_level(raw, dark, cal)
    if c is not None:                                   # saturated pixels saw at least the open beam:
        x = np.minimum(x, c)                            # clamp to one level, don't inpaint (inpainting
                                                        # large clipped areas paints streaks across the image)
    x = np.where(cal.defects | stitch_mask(geo), np.nan, x)
    img, valid = to_output_geometry(x, geo)
    bad = ~valid | ~np.isfinite(img)
    img = inpaint_lines(img, bad)
    if despeckle_k:
        img = despeckle(img, despeckle_k)
    if balance_modules:
        img = balance_seams(img, geo)
    # normalise so open beam ~ 1.0
    ref = np.nanpercentile(img, 99.5)
    return (img / ref).astype(np.float32)


def despeckle(img: np.ndarray, k: float = 5.0) -> np.ndarray:
    """Replace isolated outliers (hot/cold single pixels, X-ray hits) by the 3x3 median."""
    import cv2
    med = cv2.medianBlur(img.astype(np.float32), 3)
    r = img - med
    # robust local noise estimate from the median filtered image (Poisson-ish: sigma ~ sqrt(signal))
    s = 1.4826 * np.median(np.abs(r))
    out = img.copy()
    m = np.abs(r) > k * max(s, 1e-6) * np.sqrt(np.clip(med / max(np.median(med), 1e-6), 0.05, None))
    out[m] = med[m]
    return out


def balance_seams(img: np.ndarray, geo: SensorGeometry, band: int = 6) -> np.ndarray:
    """Per-module multiplicative correction so neighbouring modules agree at their seams."""
    out = img.copy()
    factors = np.ones((ROWS, COLS))
    for r in range(ROWS):
        y0, y1 = r * MOD_H + 20, (r + 1) * MOD_H - 20
        for c in range(1, COLS):
            xb = c * MOD_W + (geo.col_shifts[r * COLS + c - 1] + geo.col_shifts[r * COLS + c]) // 2
            L = out[y0:y1, xb - 2 - band:xb - 2]
            R = out[y0:y1, xb + 2:xb + 2 + band]
            ok = np.isfinite(L).all(1) & np.isfinite(R).all(1) & (L.mean(1) > 0.05) & (R.mean(1) > 0.05)
            if ok.sum() > 50:
                f = np.median(L.mean(1)[ok] / R.mean(1)[ok])
                if 0.8 < f < 1.25:
                    factors[r, c] = factors[r, c - 1] * f
            else:
                factors[r, c] = factors[r, c - 1]
    for r in range(ROWS):
        factors[r] /= factors[r].mean()
        for c in range(COLS):
            x0 = max(0, c * MOD_W + geo.col_shifts[r * COLS + c]) if c else 0
            x1 = min(W, (c + 1) * MOD_W + geo.col_shifts[r * COLS + c]) if c < COLS - 1 else W
            out[r * MOD_H:(r + 1) * MOD_H, x0:x1] *= factors[r, c]
    return out


# ----------------------------------------------------------------- display (non-destructive)
def attenuation(trans: np.ndarray) -> np.ndarray:
    return -np.log(np.clip(trans, 1e-4, None))


def render(trans: np.ndarray, mode: str = "log", lo: float | None = None, hi: float | None = None,
           clahe: bool = True, invert: bool = False, colormap: str | None = None) -> np.ndarray:
    """8-bit (or BGR if colormap) display image. Never modifies the data."""
    import cv2
    a = attenuation(trans) if mode == "log" else 1.0 - trans
    obj = a > np.percentile(a, 2) + 0.05
    if lo is None or hi is None:
        src = a[obj] if obj.sum() > 1000 else a
        lo_, hi_ = np.percentile(src, [0.5, 99.8])
        lo = lo if lo is not None else lo_
        hi = hi if hi is not None else hi_
    v = np.clip((a - lo) / max(hi - lo, 1e-6), 0, 1)
    u8 = (v * 255).astype(np.uint8)
    if invert:
        u8 = 255 - u8
    if clahe:
        u8 = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(16, 16)).apply(u8)
    if colormap:
        cm = {"inferno": cv2.COLORMAP_INFERNO, "jet": cv2.COLORMAP_JET, "turbo": cv2.COLORMAP_TURBO,
              "viridis": cv2.COLORMAP_VIRIDIS, "hot": cv2.COLORMAP_HOT, "bone": cv2.COLORMAP_BONE}[colormap]
        return cv2.applyColorMap(u8, cm)
    return u8
