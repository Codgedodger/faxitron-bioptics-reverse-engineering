"""Calibration sources and image processing for xrayd."""
import os, types, logging
import numpy as np
from . import pipeline as xp
from . import mtf as mtf_mod

log = logging.getLogger('xrayd.imaging')
FLAT_MIN, FLAT_MAX = 1500, 12000          # usable median net signal for a flat (14-bit detector)

class Imaging:
    def __init__(self, store):
        self.store = store
        cfg = os.path.join(store.root, 'Bioptics.cfg')
        if not os.path.exists(cfg):
            raise SystemExit(f'missing {cfg}: copy the factory Bioptics.cfg there (sensor geometry)')
        self.geo = xp.SensorGeometry.from_cfg(cfg)
        self.reload()

    def reload(self):
        c = self.store.load_calibration()
        if c:
            gain, defects, meta = c
            self.info = {'source': 'xrayd', **{k: v for k, v in meta.items() if k != 'beams'}}
        else:
            gain, defects = np.ones((2048, 3072), np.float32), np.zeros((2048, 3072), bool)
            self.info = {'source': 'none: run a flat calibration (POST /calibration/flat)'}
        self.cal = types.SimpleNamespace(gain=gain, defects=defects)
        log.info('calibration: %s', self.info)

    def process(self, raw, dark):
        """Returns (transmission image, net ADU of the open beam it is normalised to)."""
        T = xp.process(raw, dark, self.cal, self.geo)
        x = (raw.astype(np.float32) - dark) / self.cal.gain
        open_net = float(np.percentile(x[~self.cal.defects], 99.5))
        return T, open_net

    @property
    def n2n_model(self):
        p = os.path.join(self.store.root, 'models', 'n2n.pt')
        return p if os.path.exists(p) else None

    @property
    def mtf(self):
        return self.info.get('mtf') or mtf_mod.DEFAULT

    @property
    def alpha(self):
        """Detector gain in the noise model var(S) = alpha*S + read^2, from the flat calibration."""
        i = self.info
        if i.get('relative_noise_per_frame') and i.get('median_net'):
            sd = i['relative_noise_per_frame'] * i['median_net']
            return max(0.05, (sd * sd - 11.5 ** 2) / i['median_net'])
        return 0.38

    @staticmethod
    def build_flat(darks, flats):
        """Gain and defect maps from open-field frames and their matched darks."""
        net = np.mean([f.astype(np.float32) - d.astype(np.float32) for f, d in zip(flats, darks)], axis=0)
        med = float(np.median(net))
        if not (FLAT_MIN <= med <= FLAT_MAX):
            raise ValueError(f'flat median net signal {med:.0f} is outside {FLAT_MIN}-{FLAT_MAX}: '
                             'empty the chamber and adjust kV/mA/time')
        dark = np.mean([d.astype(np.float32) for d in darks], axis=0)
        defects = xp.detect_defects(dark, net)
        good = ~defects & (net > 50)
        gain = np.where(good, net / np.median(net[good]), 1.0).astype(np.float32)
        # residual check: frame-to-frame noise between the flats
        noise = None
        if len(flats) > 1:
            a = flats[0].astype(np.float32) - darks[0]; b = flats[1].astype(np.float32) - darks[1]
            noise = float(np.std((a - b)[good]) / np.sqrt(2) / med)
        stats = {'median_net': med, 'defects': int(defects.sum()), 'frames': len(flats), 'relative_noise_per_frame': noise}
        if len(flats) > 1:
            try:
                stats['mtf'] = mtf_mod.measure(((flats[0].astype(np.float32) - darks[0]) / gain).astype(np.float64),
                                               ((flats[1].astype(np.float32) - darks[1]) / gain).astype(np.float64), defects)
            except Exception as e:
                stats['mtf_error'] = str(e)
        return gain, defects, stats

def render(trans, mode='log', clahe=True, invert=False, lut=None, width=None):
    import cv2
    u8 = xp.render(trans, mode=mode, clahe=clahe, invert=invert, colormap=lut)
    if width and width < u8.shape[1]:
        h = round(u8.shape[0] * width / u8.shape[1])
        u8 = cv2.resize(u8, (width, h), interpolation=cv2.INTER_AREA)
    return u8
