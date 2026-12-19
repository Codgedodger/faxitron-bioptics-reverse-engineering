# BioVision hardware protocol notes

This is how the cabinet's hardware is driven. It was worked out by observing the original system's hardware interfaces in normal operation (generator serial traffic, and PCI register and DMA activity on the frame-grabber card), then confirmed by experiment from Linux. Register values are 16-bit little-endian, as the CPU sees them.

## 1. Generator (FTDI FT232, 19200 8N1)

Each frame is `ESC` + ASCII + `CR`, and ACK is `ESC 0x06 CR`. The first byte after opening the port can be lost, so send a bare `CR` first.

| Command | Purpose | Reply |
| --- | --- | --- |
| `RVER` | Firmware version | `TVERBIO01.02` |
| `RMSS` | Status word | `TMSS0000000000` |
| `RB` | Read back the exposure set | ACK, then `TBA028.000001.0003000` |
| `CBA` + kV `%06.2f` + mA `%06.2f` + ms `%06d` | Set exposure, e.g. `CBA028.00001.003000` | ACK |
| `CX1` | Beam on | ACK, `TDTR1` when the beam is on, `TDTR0` when the timed exposure ends |
| `CX0` | Beam off / abort | ACK |
| `CMSS0024000000`, `CCAL0`, `CX0`, `CMSS0006400064`, `CMSS0001600000` | Mode setup sent before each exposure | |
| `CMSS0001600016`, `CMSS0001600000`, `CX0`, `CX0` | Safe state after an exposure | |
| *(unsolicited)* `TRTS1` | Front-panel Start pressed | ignored by xrayd |

The generator times the exposure itself, and `TDTR1`/`TDTR0` mark the real beam window. A 3000 ms request gives 3.0 s of beam, and beam-on comes about 0.4 s after `CX1`. The door interlock is in hardware.

## 2. Frame-grabber card (PLX PCI 9056)

The card is a PLX 9056 (10b5:5406, subsystem 10b5:9056) behind a PEX 8111 PCIe-to-PCI bridge.

| BAR | Size | Contents |
| --- | --- | --- |
| BAR0 | 512 B | PLX 9056 local configuration, runtime and DMA registers (see the PLX 9056 data book) |
| BAR2 | 16 MB | Local address space 0 (camera interface). `LAS0BA` = 0x1, so local address = BAR2 offset. The bus is 16-bit |

### Camera registers (local bus, 16-bit)

| Local address | Access | Values seen | Meaning |
| --- | --- | --- | --- |
| `0x00` | W | 0x0000 | Wake the camera interface. **Write after every reset**, or status reads 0xFFFF and DMA never starts |
| `0x0C` | R | 0x000C | Constant |
| `0x14` | DMA source | | Pixel FIFO (constant-address DMA) |
| `0x1C` | R | 0x72FF | Status |
| `0x20` | R | 0xF2xx | Status; the low byte varies and is not a usable flag |
| `0x28` | R | 0x0028 idle, 0x1400 after a complete readout | Status / FIFO state |
| `0x48` | W | 0x0000, written twice about 16 ms apart | **Arm**: starts integration |
| `0x4C` | W | 0x0000 / 0x0001 | Command port to the camera head; 0x0001 is a strobe |

### Initialisation and exposure (`xrayd/hw/camera.py`)

Before every exposure or dark frame:

1. Write `0x00` = 0. Do a PLX software reset (`CNTRL` bit 30, then EEPROM reload, bit 29), then write `0x00` = 0 again.
2. Command phase on `0x4C`:
   - Write 0, then a command word.
   - Send 13 strobes (0x0001) about 16 ms apart, reading `0x20`/`0x28` between them.
   - Write a second word and **acknowledge it by reading `0x1C`**.
   - Write 0 again, send another 13 strobes, write a third word and acknowledge it.
   - Send one strobe, then a fourth word.

   The word values don't matter, but a word must not repeat the previous one, and each must be acknowledged. Without the acknowledge reads, the camera intermittently ignores the arm: the sensor stays in reset and the frame records no X-rays. Darks look almost normal, so test with exposures.
3. Do another software reset, write `0x00` = 0, write `0x4C` = 0 then 0x0001, and read the status registers.
4. Arm: write `0x48` twice, about 16 ms apart, with a read of `0x28` between. Integration runs from here until the readout DMA starts.

xrayd also checks every exposed frame. If its brightest pixels are no brighter than a dark frame, it retries once and then reports an error.

The card never receives an exposure time. The host decides when to read out:

- **Dark frame:** arm, wait *t*, read out.
- **X-ray:** arm → `CX1` → wait for `TDTR0` → wait about 0.19 s → read out.

### Readout DMA (channel 0, local → PCI, constant local address)

| Register | Value |
| --- | --- |
| `DMAMODE0` (0x80) | `0x000188C1` (16-bit, READY# input, continuous burst, constant local address, fast terminate), plus bit 9 for scatter/gather |
| Local address | `0x14` |
| Direction | local → PCI (`DMADPR0` bit 3 / descriptor bit 3) |
| Blocks | 0x7FFFFB bytes at offset 0, then 0x400004 bytes at offset 0x7FFFFC (`DMASIZ` is 23 bits) |
| Total | 0xC00000 bytes = 2048 × 3072 × 2 |

The camera paces the transfer at about 11 MB/s, so a full frame takes 1.106 s. Pitfalls:

1. **No gap between the two blocks.** The camera keeps streaming. A software pause of about 10 ms loses about 120 KB, and the second block never completes. xrayd chains both blocks in hardware using scatter/gather descriptors.
2. **`DMASIZ0` does not count down** on this card. Use `DMACSR0` (0xA8) bit 4 (done) after start.
3. **Clear `INTCSR` (0x68) sticky status bits** (write back what you read) before starting a DMA.
4. **Never read the local bus while a DMA is stalled.** The read hangs the PCI bus and freezes the host. After a timeout, abort (`DMACSR0` = 0x04), do a PLX software reset, and touch nothing else.

## 3. Frame format

The DMA stream is 6,291,456 little-endian 16-bit words:

- **Interleave:** the 12 modules arrive word by word. Words 0–5 belong to modules 0–5 (top row, left to right), and words 6–11 to modules 6–11 (bottom row).
- **Module order:** each module's 1024 × 512 pixels are in plain raster order.
- **Pixel value:** `(word & 0x7FFF) >> 1`, 14 bits; the largest decoded value is 16319. Bit 15 is always set.

`xrayd/hw/decode.py` reassembles the 2048 × 3072 sensor frame.

## 4. Sensor geometry

The values come from the `Bioptics.cfg` factory file that ships on each machine; xrayd reads your machine's copy at run time.

- **Bank 2 flip:** raw rows 1024–2047 are read out upside down.
- **Module shifts:** each module is shifted by `ModuleColumnShifts` / `ModuleRowShifts`.
- **Stitch map:** `[Camera Stich Map]` entries are in raw sensor coordinates, as `col_start col_end row_start row_end type`.

`xrayd/pipeline.py` applies all of this.
