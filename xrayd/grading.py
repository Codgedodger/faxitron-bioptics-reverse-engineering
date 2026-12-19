"""Grading data for the viewer: log attenuation with photon-aware noise reduction and
local tone mapping, encoded as uint16 so the browser can window/colour it on the GPU.

Noise: variance of net signal S (ADU) is (alpha*S + read^2)/frames, measured from the flat
calibration. A generalised Anscombe transform makes it ~1/sqrt(frames) everywhere, so one
non-local-means strength suits thin traces and dense CPU packages alike.

Tone: attenuation A is split with an edge-preserving guided filter into a large-scale base
(object thickness), a mid layer (components, balls, vias) and fine detail (edges, traces).
'equalize' compresses the base so thin and dense regions both land mid-range without halos;
'detail' and 'fine' boost the other two layers."""
import numpy as np, cv2
from .mtf import wiener

A_MAX = 8.0                    # attenuation range encoded (T down to 3.4e-4)
SCALE = A_MAX / 65535.0        # attenuation per code
READ_NOISE = 11.5              # ADU, measured dark temporal noise per frame

def holes_fill(T):
    """Pixels the geometry repair left empty (NaN or exactly 0) -> inpaint from neighbours."""
    bad = ~np.isfinite(T) | (T <= 0)
    if not bad.any():
        return T
    T = T.copy(); T[bad] = 0
    lo, hi = float(np.percentile(T[~bad], 0.01)), float(T[~bad].max())
    u = np.clip((T - lo) / (hi - lo) * 65535, 0, 65535).astype(np.uint16)
    u = cv2.inpaint(u, bad.astype(np.uint8), 3, cv2.INPAINT_TELEA)
    T[bad] = u[bad].astype(np.float32) / 65535 * (hi - lo) + lo
    return np.clip(T, 1e-5, None)

def guided(I, r, eps):
    """Self-guided filter (He et al.): edge-preserving smoothing, O(N) with box filters."""
    k = (2 * r + 1, 2 * r + 1)
    m = cv2.boxFilter(I, -1, k); mm = cv2.boxFilter(I * I, -1, k)
    a = (mm - m * m) / (mm - m * m + eps); b = m - a * m
    return cv2.boxFilter(a, -1, k) * I + cv2.boxFilter(b, -1, k)

def denoise_photon(T, open_net, frames, alpha, strength):
    """frames: scalar, or a per-pixel map of effective frames (HDR fusion)."""
    S = np.clip(T * open_net, 0, None)
    c = (READ_NOISE / alpha) ** 2 + 0.375
    y = 2.0 * np.sqrt(S / alpha + c)                               # noise ~ 1/sqrt(frames)
    sf = np.sqrt(np.maximum(frames, 1.0)).astype(np.float32)
    y = y * sf                                                     # unit noise everywhere
    k = 65535.0 / (float(y.max()) + 1.0)
    h = float(strength * 1.15 * k)
    u = cv2.fastNlMeansDenoising((y * k).astype(np.uint16), h=[h], templateWindowSize=5,
                                 searchWindowSize=13, normType=cv2.NORM_L1)
    y = u.astype(np.float32) / k / sf
    S = alpha * np.clip((y / 2.0) ** 2 - c, 0, None)
    return np.clip(S / open_net, 1e-5, None)

def grade(T, open_net, frames=1, alpha=0.38, denoise=1.0, detail=1.0, fine=0.5, equalize=2.0, deblur=0.0, mtf=None):
    """T: transmission (1.0 = open beam). open_net: net ADU of the open beam (per averaged frame).
    frames: frames averaged, or a per-pixel effective-frames map (HDR) of T's shape.
    All strengths 0..3. Returns uint16 codes, attenuation = code * SCALE."""
    T = holes_fill(T.astype(np.float32))
    if denoise > 0:
        T = denoise_photon(T, open_net, frames, alpha, denoise)
    if deblur > 0 and mtf:                                         # undo the measured detector blur
        T = np.clip(wiener(T, mtf, deblur), 1e-5, None)
    A = -np.log(np.clip(T, 1e-5, None)).astype(np.float32)
    if equalize > 0 or detail > 0:
        base = guided(A, 48, 0.25 ** 2)                            # object thickness, edges kept
        mid = guided(A, 4, 0.05 ** 2)                              # components, balls, vias
        obj = base > 0.05
        ref = float(np.median(base[obj])) if obj.sum() > 1000 else float(np.median(base))
        comp = min(0.9, 0.3 * equalize)                            # equalize 1 -> base range x0.7, 3 -> x0.1
        w = np.clip((cv2.GaussianBlur(mid, (0, 0), 2.0) - 0.05) / 0.2, 0, 1); w = w * w * (3 - 2 * w)   # object mask from the sharp layer: no glow into open beam
        base2 = base + w * ((ref + (base - ref) * (1 - comp)) - base)      # open beam left alone
        A = base2 + (mid - base) * (1 + 0.6 * detail) + (A - mid) * (1 + 0.4 * fine)
    elif fine > 0:
        A = A + 0.4 * fine * (A - cv2.GaussianBlur(A, (0, 0), 1.2))
    A[:4] = 0; A[-4:] = 0; A[:, :4] = 0; A[:, -4:] = 0          # sensor border rows are repair artefacts
    return np.clip(A / SCALE, 0, 65535).astype(np.uint16)
