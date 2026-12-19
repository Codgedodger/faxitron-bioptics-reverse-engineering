"""Detector blur (MTF) measured from noise, and Wiener deconvolution.

X-ray quanta are white noise before the scintillator spreads their light, so the noise
power spectrum (NPS) of the difference of two open-field frames has the shape
    NPS(f) = (1 - w) * MTF(f)^2 + w
where w is the white part (read noise, aliasing). No test target is needed.
MTF model: exp(-(f/f0)^p), f in cycles/pixel."""
import numpy as np

DEFAULT = {'f0': 0.33, 'p': 1.1, 'w': 0.06, 'source': 'default'}

def nps_radial(diff, defects, n=256):
    """Radially averaged, normalised NPS of a difference image, from defect-free blocks."""
    win = np.hanning(n)[:, None] * np.hanning(n)[None, :]
    acc, k = np.zeros((n, n)), 0
    H, W = diff.shape
    for r0 in range(128, H - n - 64, n):
        for c0 in range(128, W - n - 64, 512):                    # one block per 512-px module column
            dm = defects[r0:r0 + n, c0:c0 + n]
            if dm.mean() > 0.05: continue
            b = diff[r0:r0 + n, c0:c0 + n].astype(np.float64).copy()
            med = np.median(b[~dm]); b[dm] = med
            b[np.abs(b - med) > 6 * b.std()] = med
            b -= b.mean(); b = b - b.mean(0, keepdims=True) - b.mean(1, keepdims=True)
            acc += np.abs(np.fft.fft2(b * win)) ** 2; k += 1
    if k < 4:
        raise ValueError('not enough clean blocks for an NPS')
    nps = np.fft.fftshift(acc / k); f = np.fft.fftshift(np.fft.fftfreq(n))
    fy, fx = np.meshgrid(f, f, indexing='ij'); fr = np.hypot(fx, fy)
    ok = (np.abs(fx) > 1.5 / n) & (np.abs(fy) > 1.5 / n)        # row/column-mean removal hits the axes
    bins = np.linspace(0, 0.5, 26); idx = np.digitize(fr, bins)
    rad = np.array([nps[(idx == i) & ok].mean() for i in range(1, 26)])
    fc = 0.5 * (bins[:-1] + bins[1:])
    return fc, rad / rad[1:3].mean()

def fit(fc, nps):
    """Least-squares fit of (1-w)*exp(-2(f/f0)^p) + w by grid search (robust, no scipy)."""
    best = None
    for f0 in np.arange(0.15, 0.80, 0.005):
        for p in np.arange(0.6, 2.4, 0.02):
            m2 = np.exp(-2 * (fc / f0) ** p)
            # w by linear least squares for this shape
            A = np.vstack([m2, np.ones_like(m2)]).T
            (a, w), *_ = np.linalg.lstsq(A, nps, rcond=None)
            if not (0 <= w < 0.3 and 0.6 < a < 1.4): continue
            err = float(np.sum((a * m2 + w - nps) ** 2))
            if best is None or err < best[0]:
                best = (err, f0, p, w / (a + w))
    _, f0, p, w = best
    return {'f0': round(float(f0), 4), 'p': round(float(p), 3), 'w': round(float(w), 4), 'source': 'nps'}

def measure(a, b, defects):
    """MTF parameters from two open-field frames (net signal, gain-corrected, sensor coords)."""
    fc, nps = nps_radial(a - b, defects)
    m = fit(fc, nps)
    m['mtf50'] = round(float(m['f0'] * np.log(2) ** (1 / m['p'])), 4)
    m['nps'] = [round(float(v), 4) for v in nps]
    return m

def mtf_curve(shape, m):
    H, W = shape
    fy = np.fft.fftfreq(H)[:, None]; fx = np.fft.rfftfreq(W)[None, :]
    fr = np.sqrt(fx * fx + fy * fy).astype(np.float32)
    return np.exp(-(fr / m['f0']) ** m['p']).astype(np.float32)

def wiener(img, m, strength, max_gain=4.0):
    """Wiener deconvolution of a linear image. strength 0..3; 0 = off.
    G = M(1+k)/(M^2+k): unity at DC, more restoration as k falls."""
    if strength <= 0:
        return img
    k = 0.3 * 10 ** (-(strength - 1) / 2)                       # 1 -> 0.3, 2 -> 0.095, 3 -> 0.03
    pad = 64
    x = np.pad(img.astype(np.float32), pad, mode='reflect')
    M = mtf_curve(x.shape, m)
    G = np.minimum(M * (1 + k) / (M * M + k), max_gain).astype(np.float32)
    y = np.fft.irfft2(np.fft.rfft2(x) * G, s=x.shape)
    return y[pad:-pad, pad:-pad].astype(np.float32)
