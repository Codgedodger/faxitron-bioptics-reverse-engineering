"""Turn the raw DMA stream from the PiXarray 4400 into a 2048 x 3072 sensor frame.
Stream = 12 modules interleaved word by word (top row of modules 0-5, then bottom row 6-11);
each module is 1024 x 512 in raster order. Each word: bit 15 always set, value in bits 14..1."""
import numpy as np
def decode(stream):
    s = np.asarray(stream, dtype=np.uint16).reshape(-1, 12)
    v = (s & 0x7FFF) >> 1
    m = v.T.reshape(2, 6, 1024, 512)
    return m.transpose(0, 2, 1, 3).reshape(2048, 3072)
