# Open control software for the Faxitron / Bioptics BioVision X-ray cabinet

Independent, open-source software to run a **BioVision** specimen X-ray cabinet headless on Linux. It's aimed at electronics inspection (BGA, PCB, components), not medical use.

- **`xrayd`:** a service that drives the generator and the PiXarray 4400 detector directly, and serves a REST + WebSocket API on your LAN.
- **Web viewer:** capture, gallery, and live colour grading on the GPU, with 16 colour maps, HDR tone mapping and dual-energy material colour.
- **Imaging:** multi-frame averaging, matched darks, its own flat-field calibration, and photon-aware denoising.
- **Requirements:** no Windows and no vendor software.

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
| `xrayd/` | The service: `controller.py` (exposure state machine and safety rules), `api.py` (FastAPI), `imaging.py` (calibration), `grading.py` (denoise, tone mapping), `pipeline.py` (dark, gain, defects, geometry), `store.py` |
| `xrayd/hw/` | Hardware layer: `plxvfio.py` (user-space PLX 9056 driver over VFIO), `camera.py` (init, arm, readout), `decode.py` (frame format), `generator.py` (serial protocol) |
| `xrayd/web/index.html` | The web viewer: a single file, WebGL2, no build step |
| `deploy/` | systemd unit, example config, and `system/` (modprobe, modules-load, udev) |
| `tools/` | `xrayctl.py` (command-line API client), `grab_dark.py` (bring-up dark grab, no X-rays), `train_n2n.py` (train the learned denoiser) |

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

For dense parts such as CPU packages, use 35–40 kV and average 8 frames. The viewer's *Equalize* (HDR) control then shows the package interior and the thin board together. *Deblur* undoes the detector blur measured during flat calibration.

**Optional learned denoiser.** Capture 16 frames of any board with `keep_frames` (for example two 8-frame shots), then run `python3 tools/train_n2n.py <shot dirs...> /var/lib/xrayd/models/n2n.pt` (needs `pip install torch`; trains on the CPU in about 25 min). It learns only your detector's noise from pairs of frames (Noise2Noise), so it cannot invent detail.

## License

GPL-3.0, see `LICENSE`.
