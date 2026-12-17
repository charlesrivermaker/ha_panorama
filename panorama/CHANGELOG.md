# Changelog

## 1.0.16

- Fix the border crop over-cropping a degenerate/odd-shaped stitch down to a
  narrow sliver (it could cut into real content). The crop now has a safety
  floor: the aggressive margin trim is used only if it keeps at least half the
  content envelope in both dimensions; otherwise it falls back to the content
  bounding box, which never cuts into content. Verified on a real 8x4 panorama
  (sensible landscape crop) and a degenerate shape (falls back to bbox, no
  sliver).

## 1.0.15

- Crop the black border off the panorama again (new `crop_border` option, on by
  default; toggle in the web UI settings). After 1.0.13 disabled the `stitching`
  package's crasher-cropper (`crop=False`), panoramas kept their black frame.
  This adds our own robust **margin trim**: it strips the big black frame while
  keeping the content and its wavy edges — no dependency on the package's Cropper
  (which raised "Invalid Contour"). Note: a curved/ballooned panorama has no
  black-free rectangle, so some black remains at curved edges; a flatter stitch
  (fewer rows / better light) is the real fix for that. Engine flags: `--no-crop`
  and `--crop-keep`.

## 1.0.14

- Web UI status now shows **Stitcher used** — which engine actually produced the
  panorama (package / neighbors / OpenCV Stitcher / phase), parsed from the
  engine log. Useful with `stitcher: auto`, which falls through package → opencv
  → phase; shows "(after fallback)" when an earlier engine failed first.

## 1.0.13

- Fix the high-quality `stitching` ("package"/"neighbors") stitchers aborting on
  some wide multi-row panoramas: its auto-cropper raised "Invalid Contour" and
  the whole stitch fell back to the far inferior basic OpenCV Stitcher (which
  wraps everything onto a sphere and leaves big black borders / a detached row).
  Both now run with `crop=False`, so the detail stitcher completes and includes
  all frames. The output may carry a black border (expected for a spherical
  projection); that's cosmetic and far better than the fallback.

## 1.0.12

- Web UI: new **Make permanent** button writes the current Grid & dewarp settings
  into the add-on's own Options via the Supervisor API, so they show up on the
  Configuration page and survive a "Reset to add-on Options" (unlike "Save
  settings", which only stores live overrides on the box). The full options set
  is sent so other fields aren't disturbed, and real passwords are preserved.

## 1.0.11

- Web UI: **Pan time** and **Tilt time** are now tunable in the Grid & dewarp
  settings (live overrides, same as the other fields) — adjust them and use
  "Test capture + overlap" to check the overlap without touching the add-on
  config.
- Engine: **pipelined dewarping** — each frame is dewarped (and optionally
  downscaled) in a background thread as soon as it's captured, overlapping the
  CPU-bound dewarp with the next (I/O-/motion-bound) grab instead of doing them
  all at the end. Cuts total time and lowers peak memory (each raw frame is
  released as soon as it's processed). Output is unchanged.

## 1.0.10

- Web UI: new **Test capture + overlap** button runs a full capture with the
  current settings and also builds the overlap map (without enabling it in the
  config), then shows both the panorama and the overlap map inline — a quick way
  to check framing/overlap.
- Web UI: live **progress bar** during a capture — "Capturing image X / Y" while
  shooting, then the processing stage (dewarping / stitching / saving). Status
  now polls every 2 s.
- Renamed the **Pan time** / **Tilt time** options on the Configuration page (via
  a new `translations/en.yaml` that also gives every option a friendlier name and
  description). The underlying config keys stay `pan_burst` / `tilt_burst`, so
  existing installs keep their tuned values.

## 1.0.9

- Add an optional `overlap_map` diagnostic. When enabled, each capture also
  writes `latest_overlap.png` (and `panorama_<ts>_overlap.png`) next to the
  panorama: a coverage heatmap that measures the real step between adjacent
  frames and colours every pixel by how many frames cover it — red gaps, blue
  single coverage, green healthy 2× overlap, amber/red heavy overlap — with the
  measured horizontal/vertical overlap % in a legend. A tuning aid for
  `pan_burst` / `tilt_burst`. The overlap is measured by a positive-advance
  correlation search (no phase-correlation half-width ambiguity), so sub-50%
  overlaps read correctly, and unmatchable neighbours are flagged as
  "unmeasurable" rather than reported as a bogus 0%.

## 1.0.8

- Remove the `pan_speed` / `tilt_speed` options and fix the move velocity at full
  speed. This camera's firmware ignores the ContinuousMove velocity magnitude
  (it always moves at a fixed speed), so those knobs did nothing — distance per
  step is controlled by `pan_burst` / `tilt_burst` instead. Simplifies the
  Configuration page.

## 1.0.7

- Stream the engine's progress to the log live instead of dumping it all when
  the capture finishes. The capture now runs via a streaming subprocess (merged
  stdout/stderr, read line-by-line) with `PYTHONUNBUFFERED=1`, so you see each
  `[cap] row/col` line as it happens. The 30-minute timeout is enforced by a
  watchdog and reported distinctly from an OOM kill.

## 1.0.6

- Fix settings not sticking / not syncing between the Configuration page and the
  Web UI:
  - The Web UI no longer re-fills the settings form on its periodic status poll,
    which was overwriting your edits before you could save them.
  - Configuration-page changes now apply **without an add-on restart** (options
    are read live from the Supervisor API, falling back to the on-disk file).
  - New **"Reset to add-on Options"** button clears the Web UI's saved overrides
    so the Configuration-page values apply again. (Saving in the Web UI stores a
    live override that otherwise masks the Configuration page for those fields.)

## 1.0.5

- Change the default schedule from hourly (`0 * * * *`) to **10:00 AM daily**
  (`0 10 * * *`), in the HA timezone. Existing installs keep their saved value —
  update the Schedule field in the add-on Options to change it.

## 1.0.4

- Quiet the log. Werkzeug's per-request access log (one line every few seconds
  from the Web UI polling `/api/status`) is now suppressed unless `log_level` is
  `debug`/`trace`. Its real warnings/errors still show.

## 1.0.3

- Add a `stitch_scale` option (0.1–1.0): downscales every frame before stitching
  so you can keep a wide grid on a low-RAM host by stitching at, say, 60% scale.
  Cuts both stitch memory and output size; `1.0` keeps full resolution. Tunable
  live from the Web UI's *Grid & dewarp settings*.

## 1.0.2

- Report out-of-memory kills clearly. If the engine is killed by a signal
  (typically the OOM killer during dewarp/stitch of a large panorama), the error
  now says so and suggests reducing columns/rows or using a host with more RAM,
  instead of the opaque "engine returned non-zero". The last lines of engine
  output are included.
- Lower peak memory: dewarp frames in place instead of briefly holding both the
  original and dewarped frame lists (~halves the frame-list footprint).

  Tip: a 15x5 (75-frame) 4K panorama needs several GB of RAM. On a small HA box,
  start with a smaller grid (e.g. 10x4) and increase as memory allows.

## 1.0.1

- Fail fast with an actionable message when `/media` is unavailable, instead of
  running the full capture and dying with an opaque error at the save step.
  - Output directory is now checked for existence and writability **before** any
    camera motion.
  - Distinct messages for "`/media` not mounted", "couldn't create the folder",
    and "exists but not writable".
  - A startup warning is logged if `/media` isn't mounted yet.
  - The message surfaces in the add-on log, the MQTT status sensor's `error`
    attribute, and the Web UI status panel.

  Note: Home Assistant only mounts `/media` once a media folder exists on the
  box. Install the **Samba share** (or **SSH & Web Terminal**) add-on to create
  it, then restart this add-on.

## 1.0.0

- Initial release.
- Grid capture across configurable columns (x) and tilt rows (y).
- Preset recall as the start corner + zoom, with settle detection.
- Zoom-dependent barrel dewarp (`k1`), tunable from the Ingress web UI via a
  side-by-side montage.
- Dropped-move verification (re-shoots a swallowed pan step).
- Scheduled (cron) and on-demand captures.
- MQTT discovery: capture button, latest-image entity, status + running sensors.
- REST API for `rest_command` triggering.
- Results stored under `/media` with history pruning; optional `/share` copy.
