"""Shot and calibration storage under data_dir. No patient fields exist anywhere."""
import json, os, time, threading
import numpy as np, tifffile, cv2

class Store:
    def __init__(self, data_dir):
        self.root = data_dir
        self.shots = os.path.join(data_dir, 'shots')
        self.cal = os.path.join(data_dir, 'calibration')
        for d in (self.shots, self.cal):
            os.makedirs(d, exist_ok=True)
        self._lock = threading.Lock()

    # ---- shots
    def new_shot_id(self, tag=''):
        base = time.strftime('%Y%m%d-%H%M%S')
        safe = ''.join(ch for ch in tag if ch.isalnum() or ch in '-_')[:40]
        sid = f'{base}-{safe}' if safe else base
        n, out = 1, sid
        while os.path.exists(os.path.join(self.shots, out)):
            n += 1; out = f'{sid}-{n}'
        os.makedirs(os.path.join(self.shots, out))
        return out

    def shot_dir(self, sid):
        p = os.path.realpath(os.path.join(self.shots, sid))
        if not p.startswith(os.path.realpath(self.shots) + os.sep) or not os.path.isdir(p):
            raise KeyError(sid)
        return p

    def save_array(self, sid, name, arr):
        path = os.path.join(self.shot_dir(sid), name)
        with open(path, 'wb') as fh:
            tifffile.imwrite(fh, arr); fh.flush(); os.fsync(fh.fileno())
        return path

    def load_array(self, sid, name):
        return tifffile.imread(os.path.join(self.shot_dir(sid), name))

    def write_meta(self, sid, meta):
        path = os.path.join(self.shot_dir(sid), 'meta.json')
        with self._lock:
            tmp = path + '.tmp'
            json.dump(meta, open(tmp, 'w'), indent=1); os.replace(tmp, path)

    def read_meta(self, sid):
        return json.load(open(os.path.join(self.shot_dir(sid), 'meta.json')))

    def list_shots(self, limit=50, before=None):
        ids = sorted((d for d in os.listdir(self.shots) if os.path.isfile(os.path.join(self.shots, d, 'meta.json'))), reverse=True)
        if before:
            ids = [i for i in ids if i < before]
        return [self.read_meta(i) for i in ids[:limit]]

    def view_png(self, sid, key, render_fn):
        """Rendered view, cached per settings key."""
        d = self.shot_dir(sid)
        path = os.path.join(d, f'view-{key}.png')
        if not os.path.exists(path):
            u8 = render_fn(self.load_array(sid, 'image.tif'))
            cv2.imwrite(path + '.tmp.png', u8); os.replace(path + '.tmp.png', path)
        return path

    # ---- calibration
    def save_calibration(self, gain, defects, meta):
        ver = time.strftime('%Y%m%d-%H%M%S')
        d = os.path.join(self.cal, ver); os.makedirs(d)
        np.save(os.path.join(d, 'gain.npy'), gain.astype(np.float32))
        np.save(os.path.join(d, 'defects.npy'), defects.astype(bool))
        json.dump(dict(meta, version=ver), open(os.path.join(d, 'meta.json'), 'w'), indent=1)
        cur = os.path.join(self.cal, 'current')
        tmp = cur + '.tmp'
        if os.path.lexists(tmp): os.remove(tmp)
        os.symlink(ver, tmp); os.replace(tmp, cur)
        return ver

    def load_calibration(self):
        d = os.path.join(self.cal, 'current')
        if not os.path.isdir(d):
            return None
        return (np.load(os.path.join(d, 'gain.npy')), np.load(os.path.join(d, 'defects.npy')),
                json.load(open(os.path.join(d, 'meta.json'))))
