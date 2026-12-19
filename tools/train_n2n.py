#!/usr/bin/env python3
"""Train the Noise2Noise denoiser from a shot captured with keep_frames (e.g. 16 frames).
    python3 tools/train_n2n.py <shot dir> [<shot dir> ...] /var/lib/xrayd/models/n2n.pt
All shots must show the same scene at the same settings (their frames are pooled).
Pairs are means of two disjoint random subsets of k frames (k = 1, 2, 4, 8), so the model
sees every averaging level. The rightmost third of the image is held out for evaluation."""
import sys, os, glob, json, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import numpy as np, tifffile, torch, cv2
from xrayd import n2n, pipeline as xp
from xrayd.imaging import Imaging
from xrayd.store import Store
from xrayd.grading import denoise_photon

shots, out = sys.argv[1:-1], sys.argv[-1]; shot = shots[0]
ITERS = int(os.environ.get('ITERS', 3000)); BATCH, P = 16, 96
torch.set_num_threads(os.cpu_count() or 4); torch.manual_seed(0); rng = np.random.default_rng(0)

store = Store(os.path.dirname(os.path.dirname(shot.rstrip('/'))))
img = Imaging(store); alpha = img.alpha
Ts, opens = [], []
for sh in shots:
    dark = tifffile.imread(os.path.join(sh, 'dark.tif')).astype(np.float32)
    for p in sorted(glob.glob(os.path.join(sh, 'frame_*.tif'))):
        T, o = img.process(tifffile.imread(p).astype(np.float32), dark); Ts.append(T); opens.append(o)
F = len(Ts)
print(f'{F} frames from {len(shots)} shots, alpha {alpha:.3f}', flush=True)
open_net = float(np.median(opens))
S = np.stack([np.nan_to_num(T, nan=1.0) * open_net for T in Ts]).astype(np.float32)   # net signal per frame
H, W = S.shape[1:]; split = int(W * 2 / 3)
obj = (-np.log(np.clip(np.mean(S, 0) / open_net, 1e-5, None))) > 0.05

def pair(k, y, x, h=P, w=P):
    idx = rng.permutation(F)
    a = S[idx[:k], y:y + h, x:x + w].mean(0); b = S[idx[k:2 * k], y:y + h, x:x + w].mean(0)
    return n2n.vst(a, alpha, k), n2n.vst(b, alpha, k)

def batch():
    xs, ys = [], []
    for _ in range(BATCH):
        k = int(rng.choice([1, 2, 4, 8]))
        while True:
            y, x = rng.integers(8, H - P - 8), rng.integers(8, split - P)
            if obj[y + P // 2, x + P // 2] or rng.random() < 0.2: break
        a, b = pair(k, y, x)
        rot = rng.integers(4); a, b = np.rot90(a, rot), np.rot90(b, rot)
        if rng.random() < 0.5: a, b = a[:, ::-1], b[:, ::-1]
        m = a.mean(); xs.append((a - m) / n2n.INPUT_SCALE); ys.append((b - m) / n2n.INPUT_SCALE)
    return torch.from_numpy(np.stack(xs)[:, None].astype(np.float32)), torch.from_numpy(np.stack(ys)[:, None].astype(np.float32))

model = n2n.build(); opt = torch.optim.Adam(model.parameters(), 1e-3)
sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, ITERS)
t0 = time.time(); run = 0
for it in range(1, ITERS + 1):
    xb, yb = batch(); loss = torch.mean((model(xb) - yb) ** 2)
    opt.zero_grad(); loss.backward(); opt.step(); sched.step(); run = 0.98 * run + 0.02 * loss.item()
    if it % 250 == 0: print(f'iter {it}  loss {run:.5f}  {time.time() - t0:.0f}s', flush=True)
model.eval(); os.makedirs(os.path.dirname(out), exist_ok=True); torch.save(model.state_dict(), out)

# held-out evaluation: denoise a k-frame mean, compare with the mean of the other frames
ev = (slice(256, H - 256), slice(split + 32, W - 32))
def rmse(a, b, m): return float(np.sqrt(np.mean((a[m] - b[m]) ** 2)))
for k in (1, 4):
    sel = list(range(k)); rest = list(range(k, F))
    noisy = S[sel].mean(0) / open_net; truth = S[rest].mean(0) / open_net
    m = obj[ev] & np.isfinite(truth[ev])
    nlm = denoise_photon(noisy, open_net, k, alpha, 1.0)
    learned = n2n.denoise(noisy, open_net, k, alpha, out)
    # the reference itself is noisy (F-k frames); subtract its expected noise to compare fairly
    print(f'k={k}: RMSE vs {F - k}-frame mean (transmission x1000): noisy {1000 * rmse(noisy[ev], truth[ev], m):.2f}  '
          f'NL-means {1000 * rmse(nlm[ev], truth[ev], m):.2f}  learned {1000 * rmse(learned[ev], truth[ev], m):.2f}', flush=True)
    if k == 1:
        crop = (slice(300, 700), slice(split + 100, split + 700))
        def u8(T): A = -np.log(np.clip(T[crop], 1e-5, None)); lo, hi = np.percentile(A, [1, 99.5]); return (np.clip((A - lo) / (hi - lo), 0, 1) * 255).astype(np.uint8)
        tiles = [u8(noisy), u8(nlm), u8(learned), u8(truth)]
        for t, name in zip(tiles, ('1 frame', 'NL-means', 'learned', f'{F - 1}-frame mean')):
            cv2.putText(t, name, (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.7, 255, 2)
        cv2.imwrite('/tmp/n2n_compare.png', np.vstack([np.hstack(tiles[:2]), np.hstack(tiles[2:])]))
json.dump({'trained_on': [os.path.basename(s.rstrip('/')) for s in shots], 'frames': F, 'iters': ITERS, 'alpha': alpha},
          open(out + '.json', 'w'), indent=1)
print('saved', out)
