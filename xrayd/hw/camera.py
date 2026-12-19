"""PiXarray 4400 detector: init, arm, readout."""
import time, logging
import numpy as np
from .plxvfio import PlxCard
from .decode import decode

log = logging.getLogger('xrayd.camera')
BLOCKS = [(0, 0x7FFFFB), (0x7FFFFC, 0x400004)]   # two blocks: the 9056 DMA size register is 23 bits

# Camera-head init: command bursts on 0x4C (a word, then strobes ~16 ms apart). Darks come out the
# same without them, but the sensor only records X-rays after them. The word value does not matter.
INIT_BURSTS, INIT_STROBES, INIT_WORD = 3, 13, 0x0000

class DetectorError(RuntimeError):
    pass

class Detector:
    """Owns the PLX card for the life of the process. Not thread-safe: callers hold a lock."""
    def __init__(self, bdf='0000:03:04.0', use_sgl=True):
        self.card = PlxCard(bdf, log=lambda *a: log.info(' '.join(map(str, a))))
        self.card.alloc_dma()
        self.use_sgl = use_sgl
        self.healthy = True

    def arm(self):
        """Wake the camera interface, reset twice, strobe the command port, then arm
        (two writes to 0x48 start integration). Returns the arm time.
        Every reset must be followed by a write of 0 to 0x00, or the camera does not answer."""
        c = self.card
        c.setup_local(); c.lw16(0x00, 0)
        c.soft_reset(); c.setup_local(); c.lw16(0x00, 0)
        for _ in range(INIT_BURSTS):                    # command bursts: word, then strobes ~16 ms apart
            c.lw16(0x4C, 0x0000); c.lw16(0x4C, INIT_WORD)
            for _ in range(INIT_STROBES):
                time.sleep(0.016); c.lr16(0x20); c.lr16(0x28); c.lw16(0x4C, 0x0001)
        c.soft_reset(); c.setup_local(); c.lw16(0x00, 0)
        c.lw16(0x4C, 0x0000); c.lw16(0x4C, 0x0001)
        c.lr16(0x20); c.lr16(0x28)                      # status reads; values are not needed
        c.lw16(0x48, 0x0000); time.sleep(0.016); c.lr16(0x28); c.lw16(0x48, 0x0000)
        return time.time()

    def readout(self):
        """Read the frame. After a stall the local bus is never touched again (that hangs PCI)."""
        c = self.card
        c.dma[0:4] = b'\xA5\xA5\xA5\xA5'; c.dma[c.FRAME_BYTES - 4:c.FRAME_BYTES] = b'\xA5\xA5\xA5\xA5'
        try:
            if self.use_sgl:
                dt = c.dma_chain(BLOCKS)
            else:
                dt = sum(c.dma_block(c.iova + off, 0x14, n) for off, n in BLOCKS)
        except TimeoutError as e:
            c.soft_reset(); self.healthy = False
            raise DetectorError(f'readout stalled ({e}); card reset') from None
        status = c.lr16(0x28); c.lr16(0x28); c.lw16(0x4C, 0x0001)
        px = np.frombuffer(c.dma, dtype='<u2', count=c.FRAME_BYTES // 2).copy()
        if px[-2] == 0xA5A5 and px[-1] == 0xA5A5:
            raise DetectorError('readout incomplete: end of buffer never written')
        if status != 0x1400:
            log.warning('post-readout status %#06x (expected 0x1400)', status)
        log.info('readout %.3fs', dt)
        return decode(px), dt

    def close(self):
        self.card.close()

    def dark(self, ms):
        t_arm = self.arm()
        time.sleep(max(0.0, ms / 1000 - (time.time() - t_arm)))
        img, _ = self.readout()
        return img
