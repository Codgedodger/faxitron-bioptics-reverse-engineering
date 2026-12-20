# xrayd API (v1)

`xrayd` owns the detector and the generator, and front ends talk only to it. Base URL: `http://<host>:8740/api/v1`. Interactive docs are at `/api/v1/docs`.

**Auth:** every request carries `Authorization: Bearer <token>`. The token is `server.token` in `/etc/xrayd/config.toml`. The WebSocket takes it as its first message, `{"token": "<token>"}`. Tokens are never accepted in URLs, so they don't end up in logs or browser history. Keep the service on the LAN.

## Exposures take two steps

1. `POST /arm` with `{kv, ma, ms}` or `{preset}`. This sets the exposure on the generator, checks its readback and returns an `arm_id` that is valid for 30 s.
2. `POST /shots` with `{arm_id, tag}` fires once. Progress streams on the WebSocket.

A request without a fresh `arm_id` cannot fire the tube. Limits come from the config file, and the API cannot raise them. `POST /abort` turns the beam off immediately in any state.

## Endpoints

| Method | Path | Body / query | Returns |
| --- | --- | --- | --- |
| GET | `/status` | | state (`idle`, `armed`, `exposing`, `reading`, `processing`, `error`), the current arm, last shot, last error, generator version, detector health, calibration, limits, `detector_geometry` (`pixel_mm`, `sdd_mm`) |
| GET | `/presets` | | `{name: {kv, ma, ms, note}}` |
| PUT | `/presets/{name}` | `{kv, ma, ms, note}` | the preset (checked against limits) |
| DELETE | `/presets/{name}` | | |
| POST | `/arm` | `{kv, ma, ms}` or `{preset}` | `{arm_id, expires_in, readback}` |
| POST | `/disarm` | | status |
| POST | `/shots` | `{arm_id, tag, frames, keep_frames, hdr}` | `202 {shot_id}`. `frames` 1–16 exposures are averaged (noise falls as √frames), followed by up to 4 matched darks. `hdr` 2–8 adds exposure fusion (below); 0 is off |
| POST | `/abort` | | status |
| GET | `/shots` | `?limit=50&before=<id>` | shot metadata list, newest first |
| GET | `/shots/{id}` | | metadata: kV, mA, ms, beam time, integration time, raw mean, saturation, calibration used, processed flag |
| GET | `/shots/{id}/raw.tif` | | raw sensor frame, uint16 2048 × 3072 |
| GET | `/shots/{id}/dark.tif` | | matched dark taken right after the shot |
| GET | `/shots/{id}/image.tif` | | corrected transmission image, float32, sensor geometry applied (1.0 = open beam) |
| GET | `/shots/{id}/view.png` | `?mode=log\|linear&clahe=true&invert=false&lut=inferno\|jet\|turbo\|viridis\|hot\|bone&width=1536` | 8-bit display image, cached per setting |
| GET | `/shots/{id}/data.bin` | `?denoise=1&deblur=1.5&equalize=2&detail=1&fine=0.5` (each 0–3) | gzip little-endian uint16 log attenuation for the viewer; attenuation = code × `X-Scale`, size in `X-Width`/`X-Height`. Cached per setting |
| GET | `/shots/{id}/thumb.png` | | 360 px thumbnail |
| POST | `/shots/{id}/reprocess` | | corrects the raw frames again with the current code and flat, clears cached views; returns the metadata |
| PATCH | `/shots/{id}` | `{magnification, note}` | metadata. Geometric magnification (1–100) scales every mm measurement of the shot |
| GET / PUT | `/shots/{id}/annotations` | list of `{type: ruler\|box\|text, a: [x, y], b: [x, y], text}` in image pixels | viewer notes, saved with the shot |
| POST | `/shots/{id}/bga` | `{roi: [x0, y0, x1, y1], opts: {void_limit_pct, size_tol_pct, min_roundness, void_depth}}` | BGA inspection of one package (below), also saved as `bga.json` |
| GET | `/shots/{id}/bga`, `/shots/{id}/bga.csv` | | the last BGA result, as JSON or one row per ball |
| GET | `/grades` | | saved viewer looks `{name: {lut, lo, hi, gamma, bands, denoise, deblur, equalize, detail, fine, invert, auto}}` |
| PUT / DELETE | `/grades/{name}` | the look | |
| DELETE | `/shots/{id}` | | deletes the shot and its files |
| GET | `/calibration` | | current calibration source and stats |
| POST | `/calibration/flat` | `{arm_id, n}` | `202`. Takes *n* (2–16) open-field exposures with matched darks and makes a new gain and defect map. **Empty the chamber first** |
| POST | `/calibration/dark` | `{ms, n}` | `202`. Dark-noise check, no X-rays |
| WS | `/events` | first message `{"token": "<token>"}` | JSON events (below); closes with code 4401 on a bad token |

Errors: `400` for bad input or limits, `401` for a bad token, `404` for an unknown shot, `409` when busy or the shot isn't processed yet.

## Events (WebSocket)

Every event has `type` and `time`. The first message is `hello`, carrying the full status.

| type | fields |
| --- | --- |
| `state` | `state`, plus context (`shot_id`, `kv`/`ma`/`ms`, `calibration`, `frame`/`frames`, `part`: `short`/`long`/`darks`/`merge` for HDR) |
| `beam_on` | |
| `beam_off` | `beam_s` |
| `readout` | `readout_s` |
| `shot_done` | `shot_id` (processed image ready) |
| `calibration_progress` | `frame`, `frames` |
| `calibration_done` | flat: `version`, `median_net`, `defects`, `relative_noise_per_frame`; dark: `ms`, `mean`, `temporal_noise` |
| `abort` | |
| `error` | `error`, optional `shot_id` |

## HDR exposure fusion

With `hdr` = *k*, a shot takes `frames` exposures at the armed time *t*, then `frames/2` (at least 1) at *k*·*t* (capped at the time limit), each set with its own matched darks. The long frames are merged into the short ones in short-exposure units, by inverse variance: S = (F_s·S_s + w·F_l·S_l) / (F_s + w·F_l·r), where *r* is the measured long/short signal ratio and *w* falls from 1 to 0 as the long frame approaches saturation (raw 13000–14500, saturated pixels dilated by 2). Pixels the long exposure saturates (open beam, thin board) keep the short frames alone; dense parts get the long ones and roughly *r*·F_l/F_s times the effective frames. The per-pixel effective frame count is saved as `weights.tif` and the denoiser uses it, so the noise reduction stays matched to the real noise everywhere. Metadata `hdr` records the factor, long time, ratio and how much of the image used the long frames.

On the test board (40 kV, 1 mA, 2 s × 8 plus 8 s × 4), the long frames were used for 49% of the image, and noise in the CPU package area fell by 1.7×.

## BGA inspection

`POST /shots/{id}/bga` runs on the denoised, deblurred attenuation (no tone mapping):

1. Candidate blobs from a white top-hat sized from the balls themselves.
2. Only blobs with at least two neighbours at the array pitch count as balls, so vias, passives and die features inside the box are ignored (`ignored_features`).
3. The median ball, aligned to sub-pixel accuracy, is the template. Each ball's diameter comes from its half-height outline, voids are dips below the fitted template (edge blur is not counted).
4. Flags: `size` (diameter off the median by more than `size_tol_pct`), `shape` (roundness below `min_roundness`), `void` (void area over `void_limit_pct`), `bridge` (merged, elongated blob). `missing` lists lattice spots with balls on all four sides and on the same line, but no ball.

Flags mark balls to look at, not a pass/fail verdict. At 1× magnification a 0.45 mm ball is only about 9 pixels across, so small voids are not resolved; geometric magnification (set it per shot) makes everything more reliable.

## Image processing behind `data.bin`

1. **Photon-aware denoise.** The noise model var(S) = (α·S + read²)/frames is measured from the flat calibration. A generalised Anscombe transform makes noise uniform across the image, then a 16-bit non-local-means filter is applied. Dense areas such as CPU packages get cleaned without blurring thin traces.
2. **Deblur.** This undoes the detector's measured blur. The MTF is measured from the noise power spectrum of flat-calibration frames (no test target needed) and inverted with a Wiener filter that backs off where noise would dominate.
3. **Equalize (local tone mapping).** A guided filter (edge-preserving, so no halos) splits attenuation into a large-scale base, a mid layer and fine detail. The base is compressed toward the object's median, so thin board areas and dense packages both land mid-range.
4. **Local contrast and sharpen** boost the mid layer (components, balls, vias) and the fine layer (edges, traces).

Window, gamma, density bands, colour maps, inversion, rotation and dual-energy material colouring all run in the browser on the GPU, so the sliders respond instantly.

## Web viewer

Open `http://<host>:8740/` and paste the token. It offers:

- header menus: Capture (presets, frames, HDR, arm, fire), Shots (filterable list) and Calibration (current flat's stats, arm and start a new flat), so the image gets the full width
- zoom and pan with a live readout of position (px and mm), attenuation and transmission; real pixels (no interpolation) above 200% zoom
- tools: ruler (mm, using pixel pitch ÷ magnification), box, note, and BGA (drag a box around a package). Notes are saved with the shot; right-click deletes one, Ctrl+Z undoes
- swipe compare against another shot with the same look
- 16 colour maps, tone controls, server processing sliders, saved looks
- dual-energy material colour
- full-resolution PNG export, optionally with notes and BGA marks

## Example

```bash
T=$(sudo awk -F'"' '/^token/{print $2}' /etc/xrayd/config.toml)
U=http://<xray-host>:8740/api/v1
ARM=$(curl -s -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d '{"preset":"bga-35kv"}' $U/arm | jq -r .arm_id)
curl -s -H "Authorization: Bearer $T" -H 'Content-Type: application/json' -d "{\"arm_id\":\"$ARM\",\"tag\":\"board1\"}" $U/shots
```

Or use `tools/xrayctl.py`, for example `xrayctl.py get /status` or `xrayctl.py watch 60`.

## Timing of one shot (28 kV, 1 mA, 3 s)

| Step | Time |
| --- | --- |
| Camera init and arm | 1.1 s |
| Beam on after arm | 0.39 s |
| Beam | 3.006 s |
| Beam off to readout | 0.19 s |
| Readout (hardware scatter-gather DMA) | 1.106 s |
| Matched dark (same integration time) | about 4.7 s |
| Processing | about 0.9 s, in the background |
