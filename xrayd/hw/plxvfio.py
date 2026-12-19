"""User-space driver for the Bioptics PLX 9056 camera card over VFIO."""
import os, fcntl, mmap, struct, ctypes, time

def _IO(nr): return (ord(';') << 8) | (100 + nr)
VFIO_GET_API_VERSION, VFIO_CHECK_EXTENSION, VFIO_SET_IOMMU = _IO(0), _IO(1), _IO(2)
VFIO_GROUP_GET_STATUS, VFIO_GROUP_SET_CONTAINER = _IO(3), _IO(4)
VFIO_GROUP_GET_DEVICE_FD, VFIO_DEVICE_GET_INFO, VFIO_DEVICE_GET_REGION_INFO = _IO(6), _IO(7), _IO(8)
VFIO_IOMMU_MAP_DMA, VFIO_IOMMU_UNMAP_DMA = _IO(13), _IO(14)
VFIO_TYPE1v2_IOMMU = 3
CONFIG_INDEX = 7

# PLX 9056 local configuration registers (BAR0 offsets)
LAS0RR, LAS0BA, LBRD0, INTCSR, CNTRL = 0x00, 0x04, 0x18, 0x68, 0x6C
PCIHIDR = 0x70
DMAMODE0, DMAPADR0, DMALADR0, DMASIZ0, DMADPR0, DMACSR0, DMADAC0 = 0x80, 0x84, 0x88, 0x8C, 0x90, 0xA8, 0xB4

class Log:
    def __init__(self, path):
        self.f = open(path, 'a', buffering=1)
    def __call__(self, *a):
        line = f"{time.time():.4f} " + ' '.join(str(x) for x in a)
        print(line, flush=True); self.f.write(line + '\n'); self.f.flush(); os.fsync(self.f.fileno())

class PlxCard:
    def __init__(self, bdf='0000:03:04.0', log=None):
        self.log = log or (lambda *a: None)
        grp = os.path.basename(os.readlink(f'/sys/bus/pci/devices/{bdf}/iommu_group'))
        self.container = os.open('/dev/vfio/vfio', os.O_RDWR)
        assert fcntl.ioctl(self.container, VFIO_GET_API_VERSION) == 0
        assert fcntl.ioctl(self.container, VFIO_CHECK_EXTENSION, VFIO_TYPE1v2_IOMMU)
        self.group = os.open(f'/dev/vfio/{grp}', os.O_RDWR)
        st = bytearray(struct.pack('II', 8, 0)); fcntl.ioctl(self.group, VFIO_GROUP_GET_STATUS, st)
        assert struct.unpack('II', st)[1] & 1, 'IOMMU group not viable'
        fcntl.ioctl(self.group, VFIO_GROUP_SET_CONTAINER, struct.pack('i', self.container))
        fcntl.ioctl(self.container, VFIO_SET_IOMMU, VFIO_TYPE1v2_IOMMU)
        libc = ctypes.CDLL(None, use_errno=True)
        self.dev = libc.ioctl(self.group, VFIO_GROUP_GET_DEVICE_FD, ctypes.c_char_p(bdf.encode()))
        assert self.dev >= 0, f'GET_DEVICE_FD failed errno {ctypes.get_errno()}'
        self.regions = {i: self._region(i) for i in (0, 2, CONFIG_INDEX)}
        cmd = self.cfg_read16(0x04)
        self.cfg_write16(0x04, cmd | 0x0006)          # memory space + bus master
        self.log('pci command', hex(cmd), '->', hex(self.cfg_read16(0x04)))
        self.bar0 = mmap.mmap(self.dev, self.regions[0][0], offset=self.regions[0][1])
        self.bar2 = mmap.mmap(self.dev, self.regions[2][0], offset=self.regions[2][1])
        self.b0 = ctypes.addressof(ctypes.c_char.from_buffer(self.bar0))
        self.b2 = ctypes.addressof(ctypes.c_char.from_buffer(self.bar2))
        self.dma = None
        self.local_base = None

    def close(self):
        for m in (self.dma, self.bar0, self.bar2):
            try:
                if m is not None: m.close()
            except BufferError: pass
        for fd in (self.dev, self.group, self.container):
            try: os.close(fd)
            except OSError: pass

    def _region(self, idx):
        buf = bytearray(struct.pack('IIIIQQ', 32, 0, idx, 0, 0, 0))
        fcntl.ioctl(self.dev, VFIO_DEVICE_GET_REGION_INFO, buf)
        _, flags, _, _, size, off = struct.unpack('IIIIQQ', buf)
        return size, off

    # PCI config space
    def cfg_read16(self, o): return struct.unpack('<H', os.pread(self.dev, 2, self.regions[CONFIG_INDEX][1] + o))[0]
    def cfg_write16(self, o, v): os.pwrite(self.dev, struct.pack('<H', v), self.regions[CONFIG_INDEX][1] + o)

    # PLX registers (BAR0), 32-bit and 8-bit
    def r32(self, o): return ctypes.c_uint32.from_address(self.b0 + o).value
    def w32(self, o, v): ctypes.c_uint32.from_address(self.b0 + o).value = v & 0xFFFFFFFF
    def r8(self, o): return ctypes.c_uint8.from_address(self.b0 + o).value
    def w8(self, o, v): ctypes.c_uint8.from_address(self.b0 + o).value = v & 0xFF

    # Camera local-bus registers through BAR2, 16-bit, addressed by local address
    def setup_local(self):
        self.local_base = self.r32(LAS0BA) & 0xFFFFFFF0
    def lr16(self, addr): return ctypes.c_uint16.from_address(self.b2 + addr - self.local_base).value
    def lw16(self, addr, v): ctypes.c_uint16.from_address(self.b2 + addr - self.local_base).value = v & 0xFFFF

    def soft_reset(self):
        """PLX software reset (what PlxPci_DeviceReset does on a 9056), then reload EEPROM."""
        c = self.r32(CNTRL)
        self.w32(CNTRL, c | (1 << 30)); time.sleep(0.1)
        self.w32(CNTRL, c & ~(1 << 30)); time.sleep(0.05)
        self.w32(CNTRL, c | (1 << 29)); time.sleep(0.01)
        self.w32(CNTRL, c & ~(1 << 29)); time.sleep(0.05)

    # DMA buffer
    FRAME_BYTES = 0xC00000      # 2048 x 3072 x 2
    DESC_OFFSET = 0xC00000      # scatter-gather descriptors live in the page after the frame

    def alloc_dma(self, size=0xC01000, iova=0x10000000):
        self.dma = mmap.mmap(-1, size, flags=mmap.MAP_SHARED | mmap.MAP_ANONYMOUS)
        va = ctypes.addressof(ctypes.c_char.from_buffer(self.dma))
        fcntl.ioctl(self.container, VFIO_IOMMU_MAP_DMA, struct.pack('IIQQQ', 32, 3, va, iova, size))
        self.iova, self.dma_size = iova, size
        self.log('dma buffer mapped iova', hex(iova), 'size', hex(size))

    def dma_block(self, pci_addr, local_addr, count, mode=0x188C1, timeout=5.0):
        """One block-mode DMA on channel 0, local bus -> host, constant local address.
        Completion = DMASIZ0 reaches 0 and the done bit is set."""
        self.w8(DMACSR0, 0x00); self.w8(DMACSR0, 0x08)
        self.w32(INTCSR, self.r32(INTCSR))   # clear sticky status bits
        self.w32(DMAMODE0, mode); self.w32(DMAPADR0, pci_addr); self.w32(DMADAC0, 0)
        self.w32(DMALADR0, local_addr); self.w32(DMASIZ0, count); self.w32(DMADPR0, 0x8)
        self.w8(DMACSR0, 0x01); self.w8(DMACSR0, 0x03)
        t0 = time.time()
        # DMASIZ0 does not count down on this card; the done bit (set again after start) marks completion
        while not (self.r8(DMACSR0) & 0x10):
            if time.time() - t0 > timeout:
                self.w8(DMACSR0, 0x04)
                raise TimeoutError(f'DMA did not finish in {timeout}s')
            time.sleep(0.0005)
        self.w8(DMACSR0, 0x08)
        return time.time() - t0

    def dma_chain(self, blocks, local_addr=0x14, mode=0x188C1, timeout=5.0):
        """Scatter-gather DMA: all blocks run back to back in hardware, so no software gap
        between them can drop camera data. blocks = [(buffer_offset, byte_count), ...]."""
        descs = b''
        base = self.iova + self.DESC_OFFSET
        for i, (off, count) in enumerate(blocks):
            last = i == len(blocks) - 1
            nxt = (base + 16 * (i + 1)) if not last else 0
            flags = 0x1 | 0x8 | (0x2 if last else 0)          # descriptor in PCI space, local->PCI, end of chain
            descs += struct.pack('<IIII', self.iova + off, local_addr, count, nxt | flags)
        self.dma[self.DESC_OFFSET:self.DESC_OFFSET + len(descs)] = descs
        self.w8(DMACSR0, 0x00); self.w8(DMACSR0, 0x08)
        self.w32(INTCSR, self.r32(INTCSR))
        self.w32(DMAMODE0, mode | (1 << 9))                    # scatter/gather mode
        self.w32(DMADAC0, 0)
        self.w32(DMADPR0, base | 0x1)                         # first descriptor, in PCI space
        self.w8(DMACSR0, 0x01); self.w8(DMACSR0, 0x03)
        t0 = time.time()
        while not (self.r8(DMACSR0) & 0x10):
            if time.time() - t0 > timeout:
                self.w8(DMACSR0, 0x04)
                raise TimeoutError(f'DMA chain did not finish in {timeout}s')
            time.sleep(0.001)
        self.w8(DMACSR0, 0x08)
        return time.time() - t0
