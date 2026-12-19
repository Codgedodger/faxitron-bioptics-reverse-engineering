"""Automatic BGA inspection on a corrected attenuation image.

1. Candidates: compact high-attenuation blobs above the local background (white top-hat sized
   from the balls themselves).
2. Lattice filter: only blobs with at least two neighbours at the array pitch count as balls, so
   vias, passives and die features inside the region are ignored.
3. Template fit: the median ball (sub-pixel aligned) is the reference. Each ball is fitted to it;
   diameter comes from its half-height area, voids are dips below the fitted template (so edge
   blur does not count as a void).
4. Array checks: size and shape outliers, bridges (merged, elongated balls), and missing balls
   (lattice positions with at least 3 of 4 neighbours present but no ball).
Coordinates are image pixels (output geometry, x right, y down)."""
import numpy as np, cv2

DEFAULTS = {'void_limit_pct': 25.0,       # flag balls whose void area exceeds this (check your own spec)
            'size_tol_pct': 20.0,         # flag diameters this far from the median (and at least 1.5 px)
            'min_roundness': 0.65,        # 4*pi*area/perimeter^2 of the half-height outline
            'void_depth': 0.35}           # void pixel: this fraction below the fitted template peak

def _tophat(A, d):
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d | 1, d | 1))
    return cv2.morphologyEx(A, cv2.MORPH_TOPHAT, k)

def _blobs(th, min_area=6):
    t = th[np.isfinite(th)]
    t8 = np.clip(th / max(float(np.percentile(t, 99.8)), 1e-6) * 255, 0, 255).astype(np.uint8)
    _, mask = cv2.threshold(t8, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    n, lab, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
    return [(cents[i], stats[i, cv2.CC_STAT_AREA], i) for i in range(1, n) if stats[i, cv2.CC_STAT_AREA] >= min_area], lab

def _neighbours(P, lo, hi):
    d = np.sqrt(((P[:, None, :] - P[None, :, :]) ** 2).sum(-1)); np.fill_diagonal(d, np.inf)
    return d, ((d > lo) & (d < hi)).sum(1)

def analyse(A, roi, pixel_mm=None, opts=None):
    """A: attenuation image (float32). roi: [x0, y0, x1, y1] in image pixels."""
    o = dict(DEFAULTS, **(opts or {}))
    H, W = A.shape
    x0, y0, x1, y1 = [int(round(v)) for v in roi]
    x0, x1 = sorted((max(0, x0), min(W, x1))); y0, y1 = sorted((max(0, y0), min(H, y1)))
    if x1 - x0 < 24 or y1 - y0 < 24:
        raise ValueError('region too small')
    pad = 32
    X0, Y0, X1, Y1 = max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)
    crop = np.nan_to_num(A[Y0:Y1, X0:X1].astype(np.float32))

    # candidates: rough size from a generous top-hat, then a top-hat sized to the balls
    c1, _ = _blobs(_tophat(crop, 41))
    if len(c1) < 4:
        raise ValueError('no ball array found in the region')
    d0 = float(np.median([2 * np.sqrt(a / np.pi) for _, a, _ in c1]))
    th = _tophat(crop, int(max(9, 2.2 * d0)))
    cands, lab = _blobs(th, min_area=max(4, int(0.15 * np.pi * (d0 / 2) ** 2)))
    if len(cands) < 4:
        raise ValueError('no ball array found in the region')
    P = np.array([c for c, _, _ in cands], float); areas = np.array([a for _, a, _ in cands], float)
    dia = 2 * np.sqrt(areas / np.pi); md = float(np.median(dia))

    # lattice filter: pitch from typical-size blobs, keep blobs with >= 2 neighbours at that pitch
    typ = (dia > 0.6 * md) & (dia < 1.6 * md)
    dt, _ = _neighbours(P[typ], 0, np.inf); pitch = float(np.median(dt.min(1)))
    dall, nb = _neighbours(P, 0.75 * pitch, 1.35 * pitch)
    elong_ok = areas < 3.2 * np.median(areas[typ])
    member = (nb >= 2) & (dia > 0.5 * md) & elong_ok
    P, areas, idx = P[member], areas[member], [cands[i][2] for i in np.nonzero(member)[0]]
    if len(P) < 4:
        raise ValueError('no regular ball lattice in the region')

    # template: median of sub-pixel-aligned patches of typical balls
    s = int(2 * np.ceil(0.55 * pitch) + 1)
    patches = np.array([cv2.getRectSubPix(th, (s, s), (float(x), float(y))) for x, y in P])
    dia_m = 2 * np.sqrt(areas / np.pi); typ = np.abs(dia_m - np.median(dia_m)) < 0.2 * np.median(dia_m)
    tmpl = np.median(patches[typ] if typ.sum() >= 4 else patches, axis=0)
    tpeak = float(tmpl.max()); core = tmpl > 0.5 * tpeak

    balls = []
    for (x, y), area, li, pt in zip(P, areas, idx, patches):
        if not (x0 <= x + X0 < x1 and y0 <= y + Y0 < y1):
            continue                                                   # centre outside the ROI
        a = float((pt[core] * tmpl[core]).sum() / max((tmpl[core] ** 2).sum(), 1e-9))
        half = (pt > 0.5 * max(a * tpeak, 1e-6)).astype(np.uint8)
        nlab, l2 = cv2.connectedComponents(half)
        cl = l2[s // 2, s // 2] if nlab > 1 else 0
        hm = (l2 == cl).astype(np.uint8) if cl else half
        harea = int(hm.sum()); cnts, _ = cv2.findContours(hm, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        per = max(cv2.arcLength(max(cnts, key=cv2.contourArea), True), 1.0) if cnts else 1.0
        roundness = float(min(1.0, 4 * np.pi * harea / per ** 2))
        m = (lab == li).astype(np.uint8); mu = cv2.moments(m, True)
        cov = np.array([[mu['mu20'], mu['mu11']], [mu['mu11'], mu['mu02']]]) / max(mu['m00'], 1)
        ev = np.sqrt(np.maximum(np.linalg.eigvalsh(cov), 1e-6)); elong = float(ev[1] / ev[0])
        resid = pt - a * tmpl
        void_px = int(np.sum(resid[core] < -o['void_depth'] * a * tpeak))
        balls.append({'x': round(float(x + X0), 2), 'y': round(float(y + Y0), 2),
                      'diameter_px': round(float(2 * np.sqrt(harea / np.pi)), 2),
                      'roundness': round(roundness, 3), 'elongation': round(elong, 2),
                      'density': round(a, 3), 'void_pct': round(100.0 * void_px / max(int(core.sum()), 1), 1),
                      'area_px': int(area), 'flags': []})
    if len(balls) < 4:
        raise ValueError('fewer than 4 balls inside the region')

    dia = np.array([b['diameter_px'] for b in balls]); med_d = float(np.median(dia))
    med_area = float(np.median([b['area_px'] for b in balls]))
    for b in balls:
        if b['area_px'] > 1.8 * med_area and b['elongation'] > 1.5:
            b['flags'].append('bridge')
        elif abs(b['diameter_px'] - med_d) > max(o['size_tol_pct'] / 100 * med_d, 1.5):
            b['flags'].append('size')
        if b['roundness'] < o['min_roundness'] and 'bridge' not in b['flags']:
            b['flags'].append('shape')
        if b['void_pct'] > o['void_limit_pct']:
            b['flags'].append('void')

    # missing balls: a straight line of balls with exactly one ball spacing empty (ball, ball, gap, ball)
    Q = np.array([[b['x'], b['y']] for b in balls]); Qc = Q - [X0, Y0]
    d, _ = _neighbours(Q, 0, np.inf)
    tol = 0.35 * pitch
    def near(q): return np.min(np.hypot(Q[:, 0] - q[0], Q[:, 1] - q[1])) < tol
    def empty(q):
        qx, qy = int(round(q[0] - X0)), int(round(q[1] - Y0))
        if not (2 <= qx < th.shape[1] - 2 and 2 <= qy < th.shape[0] - 2): return False
        return float(th[qy - 1:qy + 2, qx - 1:qx + 2].mean()) < 0.2 * tpeak
    missing = []
    for i, p in enumerate(Q):
        for j in np.nonzero((d[i] > 0.75 * pitch) & (d[i] < 1.35 * pitch))[0]:
            v = Q[j] - p; q = p - v                                     # opposite side of p from its neighbour
            if near(q) or not near(q - v): continue
            if not (x0 <= q[0] < x1 and y0 <= q[1] < y1) or not empty(q): continue
            if np.sum(np.hypot(Q[:, 0] - q[0], Q[:, 1] - q[1]) < 1.35 * pitch) < 4: continue   # surrounded
            if any(np.hypot(mm[0] - q[0], mm[1] - q[1]) < tol for mm in missing): continue
            missing.append([round(float(q[0]), 1), round(float(q[1]), 1)])

    mm = (lambda px: round(px * pixel_mm, 4)) if pixel_mm else (lambda px: None)
    summary = {'balls': len(balls), 'flagged': sum(1 for b in balls if b['flags']), 'possible_missing': len(missing),
               'ignored_features': int(len(cands) - member.sum()),
               'pitch_px': round(pitch, 2), 'pitch_mm': mm(pitch),
               'diameter_median_px': round(med_d, 2), 'diameter_median_mm': mm(med_d),
               'diameter_cv_pct': round(float(np.std(dia) / med_d * 100), 1),
               'void_max_pct': max(b['void_pct'] for b in balls),
               'void_mean_pct': round(float(np.mean([b['void_pct'] for b in balls])), 1),
               'counts': {f: sum(1 for b in balls if f in b['flags']) for f in ('bridge', 'size', 'shape', 'void')},
               'options': o}
    if pixel_mm:
        for b in balls: b['diameter_mm'] = mm(b['diameter_px'])
    return {'roi': [x0, y0, x1, y1], 'summary': summary, 'balls': balls, 'missing': missing}

def to_csv(res):
    lines = ['x,y,diameter_px,diameter_mm,roundness,elongation,density,void_pct,flags']
    for b in res['balls']:
        lines.append(f"{b['x']},{b['y']},{b['diameter_px']},{b.get('diameter_mm', '')},{b['roundness']},"
                     f"{b['elongation']},{b['density']},{b['void_pct']},{' '.join(b['flags'])}")
    for m in res['missing']:
        lines.append(f"{m[0]},{m[1]},,,,,,,possible_missing")
    return '\n'.join(lines) + '\n'
