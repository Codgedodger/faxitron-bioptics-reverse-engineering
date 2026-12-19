# xrayd API (v1)

`xrayd` owns the detector and the generator, and front ends talk only to it. Base URL: `http://<host>:8740/api/v1`. Interactive docs are at `/api/v1/docs`.

**Auth:** every request carries `Authorization: Bearer <token>`. The token is `server.token` in `/etc/xrayd/config.toml`. Image URLs and the WebSocket also accept `?token=<token>`, for `<img>` tags and browsers. Keep the service on the LAN.

## Exposures take two steps

1. `POST /arm` with `{kv, ma, ms}` or `{preset}`. This sets the exposure on the generator, checks its readback and returns an `arm_id` that is valid for 30 s.
2. `POST /shots` with `{arm_id, tag}` fires once. Progress streams on the WebSocket.

A request without a fresh `arm_id` cannot fire the tube. Limits come from the config file, and the API cannot raise them. `POST /abort` turns the beam off immediately in any state.

## Endpoints

| Method | Path | Body / query | Returns |
| --- | --- | --- | --- |
| GET | `/status` | | state (`idle`, `armed`, `exposing`, `reading`, `processing`, `error`), the current arm, last shot, last error, generator version, detector health, calibration, limits |
| GET | `/presets` | | `{name: {kv, ma, ms, note}}` |
| PUT | `/presets/{name}` | `{kv, ma, ms, note}` | the preset (checked against limits) |
| DELETE | `/presets/{name}` | | |
| POST | `/arm` | `{kv, ma, ms}` or `{preset}` | `{arm_id, expires_in, readback}` |
| POST | `/disarm` | | status |
| POST | `/shots` | `{arm_id, tag, frames, keep_frames}` | `202 {shot_id}`. `frames` 1–16 exposures are averaged (noise falls as √frames), followed by up to 4 matched darks |
| POST | `/abort` | | status |
| GET | `/shots` | `?limit=50&before=<id>` | shot metadata list, newest first |
| GET | `/shots/{id}` | | metadata: kV, mA, ms, beam time, integration time, raw mean, saturation, calibration used, processed flag |
| GET | `/shots/{id}/raw.tif` | | raw sensor frame, uint16 2048 × 3072 |
| GET | `/shots/{id}/dark.tif` | | matched dark taken right after the shot |
| GET | `/shots/{id}/image.tif` | | corrected transmission image, float32, sensor geometry applied (1.0 = open beam) |
| GET | `/shots/{id}/view.png` | `?mode=log\|linear&clahe=true&invert=false&lut=inferno\|jet\|turbo\|viridis\|hot\|bone&width=1536` | 8-bit display image, cached per setting |
| GET | `/shots/{id}/data.bin` | `?denoise=1&deblur=1.5&equalize=2&detail=1&fine=0.5` (each 0–3), `&denoiser=classic\|learned` | gzip little-endian uint16 log attenuation for the viewer; attenuation = code × `X-Scale`, size in `X-Width`/`X-Height`. Cached per setting |
| GET | `/shots/{id}/thumb.png` | | 360 px thumbnail |
| DELETE | `/shots/{id}` | | deletes the shot and its files |
| GET | `/calibration` | | current calibration source and stats |
| POST | `/calibration/flat` | `{arm_id, n}` | `202`. Takes *n* (2–16) open-field exposures with matched darks and makes a new gain and defect map. **Empty the chamber first** |
| POST | `/calibration/dark` | `{ms, n}` | `202`. Dark-noise check, no X-rays |
| WS | `/events?token=` | | JSON events (below) |

Errors: `400` for bad input or limits, `401` for a bad token, `404` for an unknown shot, `409` when busy or the shot isn't processed yet.

## Events (WebSocket)

Every event has `type` and `time`. The first message is `hello`, carrying the full status.

| type | fields |
| --- | --- |
| `state` | `state`, plus context (`shot_id`, `kv`/`ma`/`ms`, `calibration`, `frame`/`frames`) |
| `beam_on` | |
| `beam_off` | `beam_s` |
| `readout` | `readout_s` |
| `shot_done` | `shot_id` (processed image ready) |
| `calibration_progress` | `frame`, `frames` |
| `calibration_done` | flat: `version`, `median_net`, `defects`, `relative_noise_per_frame`; dark: `ms`, `mean`, `temporal_noise` |
| `abort` | |
| `error` | `error`, optional `shot_id` |

## Image processing behind `data.bin`

1. **Photon-aware denoise.** The noise model var(S) = (α·S + read²)/frames is measured from the flat calibration. A generalised Anscombe transform makes noise uniform across the image, then a 16-bit non-local-means filter is applied. Dense areas such as CPU packages get cleaned without blurring thin traces.
2. **Deblur.** This undoes the detector's measured blur. The MTF is measured from the noise power spectrum of flat-calibration frames (no test target needed) and inverted with a Wiener filter that backs off where noise would dominate.
3. **Learned denoiser (optional).** A small U-Net trained with Noise2Noise on your own frame stacks (`keep_frames`), in the same noise-normalised domain. It only ever learns the noise, so it cannot invent structure. Train it with `tools/train_n2n.py`.
4. **Equalize (local tone mapping).** A guided filter (edge-preserving, so no halos) splits attenuation into a large-scale base, a mid layer and fine detail. The base is compressed toward the object's median, so thin board areas and dense packages both land mid-range.
5. **Local contrast and sharpen** boost the mid layer (components, balls, vias) and the fine layer (edges, traces).

Window, gamma, density bands, colour maps, inversion, rotation and dual-energy material colouring all run in the browser on the GPU, so the sliders respond instantly.

## Web viewer

Open `http://<host>:8740/` and paste the token. It offers capture (presets, frames, arm, fire, abort), a gallery, zoom and pan with a live attenuation/transmission readout, 16 colour maps, tone controls, server processing sliders, dual-energy material colour, and full-resolution PNG export.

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
