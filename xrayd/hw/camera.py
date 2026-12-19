"""PiXarray 4400 detector: init, arm, readout."""
import time, logging
import numpy as np
from .plxvfio import PlxCard
from .decode import decode

log = logging.getLogger('xrayd.camera')
BLOCKS = [(0, 0x7FFFFB), (0x7FFFFC, 0x400004)]   # two blocks: the 9056 DMA size register is 23 bits

# Camera-head init: command words on 0x4C, each followed by strobes ~16 ms apart and an acknowledge
# read of 0x1C. Darks come out the same without them, but the sensor only records X-rays reliably
# after them. Word values do not matter; xrayd never repeats one.
INIT_STROBES = 13

class DetectorError(RuntimeError):
    pass

class Detector:
    """Owns the PLX card for the life of the process. Not thread-safe: callers hold a lock."""
    def __init__(self, bdf='0000:03:04.0', use_sgl=True):
        self.card = PlxCard(bdf, log=lambda *a: log.info(' '.join(map(str, a))))
        self.card.alloc_dma()
        self.use_sgl = use_sgl
        self._word = int(time.time() * 1000) & 0xFFFF or 1
        self.healthy = True

    def _word_next(self):
        self._word = (self._word * 1103 + 12345) & 0xFFFF or 1
        return self._word

    def _strobes(self, n):
        """n command strobes on 0x4C, ~16 ms apart, polling status between them."""
        c = self.card
        for _ in range(n):
            time.sleep(0.016); c.lr16(0x20); c.lr16(0x28); c.lw16(0x4C, 0x0001)

    def _command(self, word):
        """Send a command word, then read 0x1C (acknowledge)."""
        c = self.card
        c.lw16(0x4C, word); time.sleep(0.016); c.lr16(0x20); c.lr16(0x1C); c.lr16(0x28)

    def arm(self):
        """Camera-head init, then arm (two writes to 0x48 start integration). Returns the arm time.
        Every reset must be followed by a write of 0 to 0x00, or the camera does not answer.
        The command words' values do not matter, but each must be acknowledged (read 0x1C)."""
        c = self.card
        c.setup_local(); c.lw16(0x00, 0); c.lr16(0x00); c.lr16(0x28)
        c.soft_reset(); c.setup_local(); c.lw16(0x00, 0)
        c.lw16(0x4C, 0x0000); c.lr16(0x28); c.lw16(0x4C, self._word_next())
        self._strobes(INIT_STROBES)
        self._command(self._word_next())
        c.lw16(0x4C, 0x0000)
        self._strobes(INIT_STROBES)
        self._command(self._word_next())
        c.lw16(0x4C, 0x0001); time.sleep(0.015); c.lr16(0x28)
        c.lw16(0x4C, self._word_next())
        c.soft_reset(); c.setup_local(); c.lw16(0x00, 0)
        c.lw16(0x4C, 0x0000); c.lr16(0x28); c.lr16(0x28); c.lw16(0x4C, 0x0001)
        for _ in range(3): c.lr16(0x20)
        c.lr16(0x28); c.lr16(0x0C); c.lr16(0x20); c.lr16(0x28)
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
