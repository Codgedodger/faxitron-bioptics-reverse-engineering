# Open control software for the Faxitron / Bioptics BioVision X-ray cabinet

Independent, open-source software to run a **BioVision** specimen X-ray cabinet headless on Linux. It's aimed at electronics inspection (BGA, PCB, components), not medical use.

- **`xrayd`:** a service that drives the generator and the PiXarray 4400 detector directly, and serves a REST + WebSocket API on your LAN.
- **Web viewer:** capture, gallery, and live colour grading on the GPU, with 16 colour maps, HDR tone mapping and dual-energy material colour.
- **Imaging:** multi-frame averaging, HDR exposure fusion, matched darks, its own flat-field calibration, photon-aware denoising and measured-blur deblurring.
- **Inspection:** automatic BGA ball check, mm rulers and notes saved with each shot, swipe compare between shots.
- **Requirements:** no Windows and no vendor software.

![A laptop motherboard, 40 kV, 8 × 2 s plus HDR, Gold colour map](docs/images/board-gold.jpg)

## Pictures

All images below are from one laptop motherboard in the cabinet's standard tray, taken and processed with this software. The detector pixel is 49 µm, and these shots are at about 1× magnification.

**What the detector gives, and what xrayd makes of it.** The PiXarray 4400 reads out as 12 modules with their own gains, the lower bank mirrored. xrayd removes the dark signal, flattens the gain with its own flat-field calibration, repairs defective pixels, and stitches the modules using the machine's factory geometry.

![Raw detector frame next to the corrected image](docs/images/raw-vs-corrected.jpg)

**Enhancement, step by step**, on the CPU package (40 kV, 8 × 2 s plus 4 × 8 s HDR):
1. Calibrated and stitched only.
2. Photon-aware denoise: the noise model is measured from the flat calibration, so the filter strength matches the real noise in thin and dense areas alike.
3. Deblur: inverts the detector blur, measured from flat frames (no test target needed).
4. Equalize and local contrast: edge-preserving tone mapping, so the dense package and the thin board both land mid-range without halos.

![The same CPU crop after each processing step](docs/images/enhancement-stages.jpg)

**HDR exposure fusion.** Long exposures are merged in wherever they don't saturate. Same board, same settings, left without and right with HDR: noise in the dense CPU area falls by about 1.7×.

![The same crop without and with HDR](docs/images/hdr-before-after.jpg)

**Colour maps.** Window, gamma and colour run on the GPU in the browser, so changes are instant. 16 maps are built in; six are shown here on the memory area.

![Six colour maps on the same crop](docs/images/colour-maps.jpg)

**Full resolution.** Solder balls at native pixels, about 0.45 mm across.

![Solder balls at pixel level](docs/images/ball-zoom.jpg)

**BGA inspection.** Drag a box around a package: xrayd finds the ball array, ignores vias and other parts, measures each ball and marks outliers. Green is normal, orange is an odd size or shape, red a void or bridge, magenta a lattice spot with no ball. Marks are for review, not a pass/fail verdict.

![BGA check on the CPU](docs/images/bga-inspection.jpg)

**The web viewer**, with a BGA check, a ruler and a note on a shot:

![The web viewer](docs/images/viewer.jpg)

**Dual-energy material colour.** Two shots of the same scene at 25 kV and 40 kV; the colour shows how each material's attenuation changes with energy, which separates materials that look alike in a single shot.

![Dual-energy material colour](docs/images/dual-energy.jpg)

## Independence, trademarks and intended use

- **No affiliation.** This is an independent hobby and engineering project. It is **not affiliated with, endorsed by, or supported by Faxitron Bioptics, LLC, Hologic, Inc., or any of their affiliates.** *Faxitron*, *Bioptics* and *BioVision* are trademarks of their respective owners. They appear here only to say which hardware this software works with.
- **Original code only.** This repository contains **no software, firmware, libraries, binaries, configuration files, calibration data or documentation from Faxitron Bioptics or any other vendor.** All code was written independently, from observation and testing of hardware the authors own, to make that hardware work with Linux. Nothing here needs, loads or links to vendor software.
- **Your machine's own geometry.** The one vendor-made input is your machine's own `Bioptics.cfg`, which holds its factory sensor geometry. xrayd reads it at run time; it is not distributed here.
- **Not a medical device.** This software is not a medical device and must not be used for diagnosis, patient imaging or any clinical purpose. Using it changes how the equipment operates. You are responsible for operating it safely and lawfully, including any registration your local radiation-equipment rules require.

## Safety notice

This software switches on an X-ray tube. It relies on the cabinet's **hardware** door interlock and never touches or bypasses any interlock.

- **Exposure limits** (10–40 kV, 0.1–1 mA, 0.1–15 s) live in a root-owned config file, and the API cannot raise them.
- **Firing takes two steps:** arm, then fire within 30 s. A stray request cannot fire on its own.
- **Abort works in every state**, and every path ends with a beam-off command.

Only use this on a cabinet whose shielding and interlocks you have verified. The software is provided under the GPL-3.0 **without any warranty**; use it at your own risk.

## Hardware

| Part | Detail |
| --- | --- |
| Detector | PiXarray 4400: 12 CMOS modules of 1024 × 512, 2048 × 3072 frame, 14-bit |
| Frame grabber | PCIe card: a PLX PCI 9056 (10b5:5406) behind a PLX PEX 8111 PCIe-to-PCI bridge |
| Generator | Controller firmware `BIO01.02` on an FTDI FT232 USB serial port (0403:6001) |
| Host | Any x86 PC with VT-d/IOMMU and a free PCIe slot. Tested on a Dell Precision 3420 (i7-7700) with Ubuntu 26.04 |

## Layout

| Path | What it is |
| --- | --- |
| `docs/protocol.md` | The hardware protocol: generator commands, camera registers, init, DMA, frame format |
| `docs/api.md` | The xrayd API: endpoints, events, the two-step exposure rule, image processing |
| `xrayd/` | The service: `controller.py` (exposure state machine and safety rules), `api.py` (FastAPI), `imaging.py` (calibration), `grading.py` (denoise, tone mapping), `bga.py` (BGA inspection), `mtf.py` (measured blur), `pipeline.py` (dark, gain, defects, geometry), `store.py` |
| `xrayd/hw/` | Hardware layer: `plxvfio.py` (user-space PLX 9056 driver over VFIO), `camera.py` (init, arm, readout), `decode.py` (frame format), `generator.py` (serial protocol) |
| `xrayd/web/index.html` | The web viewer: a single file, WebGL2, no build step |
| `deploy/` | systemd unit, example config, and `system/` (modprobe, modules-load, udev) |
| `tools/` | `xrayctl.py` (command-line API client), `grab_dark.py` (bring-up dark grab, no X-rays) |

## Install (Ubuntu 26.04)

```bash
# 0. a service user, and the code in /opt/xrayd
sudo useradd -r -m -G dialout xray
sudo git clone <this repo> /opt/xrayd

# 1. hardware access: camera card on vfio-pci, generator at /dev/xray-gen
sudo cp /opt/xrayd/deploy/system/modprobe.d-xray-vfio.conf /etc/modprobe.d/xray-vfio.conf
sudo cp /opt/xrayd/deploy/system/modules-load.d-xray-vfio.conf /etc/modules-load.d/xray-vfio.conf
sudo cp /opt/xrayd/deploy/system/9*.rules /etc/udev/rules.d/
sudo update-initramfs -u && sudo reboot              # needs VT-d enabled in the BIOS

# 2. software
sudo apt install python3-numpy python3-serial python3-tifffile python3-opencv \
                 python3-fastapi python3-uvicorn python3-websockets

# 3. config and data
sudo mkdir -p /etc/xrayd /var/lib/xrayd && sudo chown xray /var/lib/xrayd
sed "s/CHANGE-ME-generate-with-openssl-rand-hex-24/$(openssl rand -hex 24)/" /opt/xrayd/deploy/config.example.toml | sudo tee /etc/xrayd/config.toml
sudo chown root:xray /etc/xrayd/config.toml && sudo chmod 640 /etc/xrayd/config.toml   # then set server.host
sudo cp /path/to/your/machines/Bioptics.cfg /var/lib/xrayd/                            # factory sensor geometry

# 4. service
sudo cp /opt/xrayd/deploy/xrayd.service /etc/systemd/system/ && sudo systemctl enable --now xrayd
```

Open `http://<host>:8740/` and paste the token from `/etc/xrayd/config.toml`. Then, with an **empty chamber and the door closed**, run a flat calibration once at the kV you will use most: arm a preset, then call `POST /calibration/flat` with `n` = 4 (see `docs/api.md`).

## Image quality

| Empty-field check (28 kV, 1 mA, 3 s) | Before our flat | With our flat |
| --- | --- | --- |
| Non-uniformity (std) | 4.8% | 1.1% |
| Step between sensor halves | 8.0% | 0.0% |
| Module seam steps | 1.0–1.6% | 0.5–0.6% |

For dense parts such as CPU packages, use 35–40 kV and average 8 frames, and turn on HDR capture (4×): long exposures are merged in wherever they don't saturate, which cut noise in a CPU package by 1.7× in our test. The viewer's *Equalize* control then shows the package interior and the thin board together, and *Deblur* undoes the detector blur measured during flat calibration. The BGA tool finds the balls of a package and flags size, shape, void, bridge and missing-ball outliers for review.

## License

GPL-3.0, see `LICENSE`.
