# Camera Panorama

Pan a PTZ ONVIF camera across a grid of shots and stitch them into one
dewarped panorama — on a schedule and/or on demand. Results are stored on the
Home Assistant box (in `/media`), exposed to HA via **MQTT** and **REST**, and
there's an **Ingress web UI** for tuning the dewarp strength.

## Install

1. **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, add this repo's URL
   (or drop the `panorama/` folder into your `/addons` share for a local add-on).
2. Install **Camera Panorama**, open the **Configuration** tab, fill in the camera
   details, then **Start**.
3. Open the **Web UI** (Ingress) to grab a test frame and dial in the dewarp.

> Requires Home Assistant OS or Supervised (Supervisor add-ons). For MQTT
> entities you need an MQTT broker (e.g. the **Mosquitto broker** add-on) and the
> MQTT integration set up — the add-on picks the broker up automatically.

## Configuration (Options)

| Option | Meaning |
| --- | --- |
| `camera_host` | Camera IP / hostname |
| `onvif_user` / `onvif_password` | ONVIF SOAP credentials |
| `snapshot_user` / `snapshot_password` | HTTP account for the JPEG snapshot (often `root`, blank password) |
| `preset` | Preset **token** to recall as the start corner + zoom (blank = use pan/tilt/zoom mechanical stops instead) |
| `columns` | Images across (x / pan) |
| `rows` | Tilt rows (y) |
| `undistort` | Barrel-correction `k1` (e.g. `-0.17` wide, `-0.08` zoomed). Use the UI to find it |
| `stitch_scale` | Downscale every frame by this factor (`0.1`–`1.0`) **before** stitching. Lower it (e.g. `0.6`) to cut stitch memory + output size on a low-RAM host while keeping the same coverage. `1.0` = full resolution |
| `pan_burst` / `tilt_burst` | Shown on the config page as **Pan time** / **Tilt time**. Seconds of motion between shots — this sets how far the head travels per step (this camera moves at a fixed speed), so smaller = more overlap between frames. (The config key is still `pan_burst`/`tilt_burst` for compatibility with existing installs.) |
| `settle` | Seconds to settle before each grab |
| `preset_settle_timeout` | Max seconds to wait for a preset recall to finish moving |
| `stitcher` | `auto` (recommended), `package`, `opencv`, `neighbors`, `phase` |
| `verify_moves` | Re-shoot a pan step if the camera dropped the move (recommended on) |
| `crop_border` | Trim the black border off the stitched panorama (on by default). Strips the big black frame while keeping content. A curved/ballooned pano can't be cropped to a perfectly clean rectangle (that would discard most of it), so some black may remain at curved edges — the fix for that is a flatter stitch (fewer rows / better light) |
| `overlap_map` | Also save a diagnostic image (`latest_overlap.png` + `panorama_<ts>_overlap.png`) next to each panorama, showing how much adjacent frames overlap: a coverage heatmap (red = gap, blue = no overlap, green = good 2×, amber/red = heavy) with the measured horizontal/vertical overlap %. Use it to tune `pan_burst` / `tilt_burst` — aim for green (~20–40% overlap) with no red gaps |
| `schedule` | **Cron** expression for periodic captures, in the HA timezone. Default `0 10 * * *` = 10:00 AM daily (`0 * * * *` = hourly, `0 */6 * * *` = every 6 h). Blank = off |
| `run_on_startup` | Capture once shortly after the add-on starts |
| `keep_history` | How many timestamped panoramas to keep in `/media` |
| `preview_max_px` | Max dimension of the preview pushed to the MQTT image entity |
| `media_subdir` | Subfolder under `/media` (default `panorama`) |
| `also_save_to_share` | Also copy results to `/share/<subdir>` |

The Ingress UI can override `columns`, `rows`, `preset`, `undistort`, `stitcher`,
`stitch_scale`, `pan_burst` (Pan time), `tilt_burst` (Tilt time) and
`crop_border` live (saved on the box) without re-opening this dialog.
Those UI-saved values **take precedence over** the Configuration page for those
fields; click **Reset to add-on Options** in the UI to clear them and fall back
to the Configuration page. Configuration-page changes apply without restarting
the add-on.

## Using the Web UI

- **Capture now** — run a capture immediately. A progress bar shows the live
  stage ("Capturing image 37 / 52", then dewarping / stitching / saving).
- **Test capture + overlap** — runs a full capture with the current settings and
  *also* builds the overlap map, then shows both the panorama and the overlap map
  below — a quick way to check framing/overlap without enabling `overlap_map` in
  the config.
- **Grid & dewarp settings** — adjust columns/rows/preset/k1/stitcher/stitch
  scale/pan time/tilt time. **Save settings** stores them as live overrides on
  the box (immediate, cleared by **Reset to add-on Options**). **Make permanent**
  writes them into the add-on's own Configuration (via the Supervisor API) so
  they appear on the Configuration page and survive a Reset.
- **Dewarp calibration** — *Grab & compare* takes one frame at the preset and shows
  it dewarped at several `k1` values side by side. Pick the one where straight
  lines (window bars, shelf edges) are straightest **without** the corners
  stretching, set it as **Undistort k1**, and Save. More zoom → smaller `|k1|`.

## Where results go

`/media/<media_subdir>/latest.jpg` plus timestamped `panorama_YYYYmmdd_HHMMSS.jpg`
(pruned to `keep_history`). Browse them under **Media** in HA, or point a
**Local File** camera at `latest.jpg`. When the overlap map is built, it lands
alongside as `latest_overlap.png` / `panorama_YYYYmmdd_HHMMSS_overlap.png`.

## Triggering from Home Assistant

**MQTT (recommended).** The add-on auto-creates, under a *Camera Panorama* device:
- `button.camera_panorama_capture_now` — press to capture
- `image.camera_panorama_latest_panorama` — latest result (preview)
- `sensor.camera_panorama_panorama_status` — `ok` / `running` / `error` (+ attributes)
- `binary_sensor.camera_panorama_panorama_capturing`

Automation example (nightly):

```yaml
automation:
  - alias: Nightly panorama
    trigger:
      - platform: time
        at: "03:00:00"
    action:
      - action: button.press
        target:
          entity_id: button.camera_panorama_capture_now
```

**REST.** With port `8098` mapped, call the API from a `rest_command`:

```yaml
rest_command:
  panorama_capture:
    url: "http://<your-ha-ip>:8098/api/capture"
    method: POST
```

### REST endpoints

| Method / path | Purpose |
| --- | --- |
| `POST /api/capture` | Start a capture (202, or 409 if one is running) |
| `GET /api/status` | JSON state + effective config |
| `GET /api/latest.jpg` | Latest panorama (full res) |
| `POST /api/grab` | Grab one current frame (JPEG) |
| `POST /api/calibrate` | `{ "ks":[...], "use_preset":true }` → dewarp montage JPEG |
| `GET /api/presets` | List camera presets |
| `GET`/`POST /api/settings` | Read / save live overrides |

## Notes

- Preset recall and zoom are open-loop on many cameras; the add-on waits for the
  recall to finish moving before shooting. Anything that **moves** during the
  capture (people, pets) will ghost — that's expected for a multi-shot panorama.
- A capture takes a couple of minutes depending on the grid size; only one runs
  at a time (extra triggers are ignored while busy).
