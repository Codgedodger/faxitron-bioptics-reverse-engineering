#!/usr/bin/env python3
"""Standalone dark-frame grab, for bring-up and debugging. Stop the service first:
    sudo systemctl stop xrayd && sudo python3 linux/grab.py 3000
No X-rays. Exposures go through xrayd (see tools/xrayctl.py)."""
import os, sys, time, logging
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
import tifffile
from xrayd.hw.camera import Detector

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
ms = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
d = Detector()
t = time.time(); img = d.dark(ms)
print(f'dark {ms} ms: mean {img.mean():.1f} std {img.std():.1f} min {img.min()} max {img.max()} ({time.time() - t:.1f}s)')
out = f'dark_{ms}ms.tif'; tifffile.imwrite(out, img); print('saved', out)
