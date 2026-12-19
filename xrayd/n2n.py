"""Learned denoiser (Noise2Noise) for xrayd.

Trained only on pairs of independent noisy frames of the same scene, so it learns what the
noise looks like and cannot invent structure. It works in the same variance-stabilised
domain as the classic denoiser: z = sqrt(frames) * 2*sqrt(S/alpha + c) has unit noise
whatever the averaging, so one model covers 1..16-frame images."""
import os, numpy as np

READ_NOISE = 11.5
_model = None

def vst(S, alpha, frames):
    c = (READ_NOISE / alpha) ** 2 + 0.375
    return np.sqrt(frames) * 2.0 * np.sqrt(np.clip(S, 0, None) / alpha + c)

def ivst(z, alpha, frames):
    c = (READ_NOISE / alpha) ** 2 + 0.375
    y = z / np.sqrt(frames)
    return alpha * np.clip((y / 2.0) ** 2 - c, 0, None)

def build(ch=32):
    import torch.nn as nn, torch
    def block(i, o):
        return nn.Sequential(nn.Conv2d(i, o, 3, padding=1), nn.ReLU(inplace=True),
                             nn.Conv2d(o, o, 3, padding=1), nn.ReLU(inplace=True))
    class UNet(nn.Module):
        def __init__(s):
            super().__init__()
            s.e1, s.e2, s.b = block(1, ch), block(ch, 2 * ch), block(2 * ch, 4 * ch)
            s.u2, s.d2 = nn.ConvTranspose2d(4 * ch, 2 * ch, 2, 2), block(4 * ch, 2 * ch)
            s.u1, s.d1 = nn.ConvTranspose2d(2 * ch, ch, 2, 2), block(2 * ch, ch)
            s.out = nn.Conv2d(ch, 1, 1)
            s.pool = nn.MaxPool2d(2)
        def forward(s, x):
            e1 = s.e1(x); e2 = s.e2(s.pool(e1)); b = s.b(s.pool(e2))
            d2 = s.d2(torch.cat([s.u2(b), e2], 1)); d1 = s.d1(torch.cat([s.u1(d2), e1], 1))
            return x + s.out(d1)                                   # residual: predicts the clean image
    return UNet()

INPUT_SCALE = 10.0             # network sees (z - local mean) / 10, i.e. noise sigma 0.1

def load(path):
    global _model
    import torch
    if _model is None or _model[0] != path:
        m = build(); m.load_state_dict(torch.load(path, map_location='cpu')); m.eval()
        _model = (path, m)
    return _model[1]

def run(model, z, tile=512, overlap=32):
    """Apply the network to a full image in overlapping tiles (bounded memory)."""
    import torch
    torch.set_num_threads(os.cpu_count() or 4)
    H, W = z.shape; out = np.zeros_like(z); wsum = np.zeros_like(z)
    ramp = np.minimum(np.arange(tile) + 1, overlap); ramp = np.minimum(ramp, ramp[::-1]).astype(np.float32)
    win = np.outer(ramp, ramp)
    ys = list(range(0, max(H - tile, 0) + 1, tile - 2 * overlap)); xs = list(range(0, max(W - tile, 0) + 1, tile - 2 * overlap))
    if ys[-1] + tile < H: ys.append(H - tile)
    if xs[-1] + tile < W: xs.append(W - tile)
    with torch.no_grad():
        for y in ys:
            for x in xs:
                p = z[y:y + tile, x:x + tile]; m = float(p.mean())
                t = torch.from_numpy(((p - m) / INPUT_SCALE)[None, None].astype(np.float32))
                r = model(t)[0, 0].numpy() * INPUT_SCALE + m
                out[y:y + tile, x:x + tile] += r * win; wsum[y:y + tile, x:x + tile] += win
    return out / np.maximum(wsum, 1e-6)

def denoise(T, open_net, frames, alpha, path, strength=1.0):
    """T: transmission. Returns denoised T; strength 0..1 blends toward the network output."""
    S = np.clip(T, 1e-5, None).astype(np.float32) * open_net
    z = vst(S, alpha, frames).astype(np.float32)
    zd = run(load(path), z)
    Td = np.clip(ivst(zd, alpha, frames) / open_net, 1e-5, None).astype(np.float32)
    s = float(min(max(strength, 0.0), 1.0))
    return T + s * (Td - T) if s < 1 else Td
