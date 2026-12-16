# Camera Panorama — Home Assistant add-on

A Supervisor add-on that pans a PTZ ONVIF camera across a grid, dewarps each
frame, and stitches a panorama — on a schedule or on demand — storing results in
`/media` and exposing them to Home Assistant over **MQTT** and **REST**, with an
**Ingress** web UI for dewarp calibration.

Built around the validated `onvif_panorama.py` engine (preset anchoring,
dropped-move verification, zoom-dependent barrel correction, OpenCV stitching).

## Install

**As a custom repository (recommended):** Settings → Add-ons → Add-on Store →
⋮ → Repositories → add this repo's URL, then install **Camera Panorama**.

**As a local add-on:** copy the `panorama/` folder into your Home Assistant
`/addons` share (via Samba/SSH) and it appears under *Local add-ons*.

See [`panorama/DOCS.md`](panorama/DOCS.md) for configuration, the calibration
workflow, MQTT entities, and automation examples.

## Features

- Grid capture with configurable **columns (x)** and **rows (y)**
- **Preset** recall as the start corner + zoom (waits for the move to settle)
- Zoom-dependent **dewarp** (`k1`), tunable from the web UI with a side-by-side montage
- **Dropped-move verification** (re-shoots a swallowed pan step)
- **Scheduled** (cron) and **on-demand** captures (MQTT button, REST, or UI)
- Results to `/media` (browsable) with history pruning; optional `/share` copy
- MQTT discovery: capture button, latest-image entity, status + running sensors

## Repository layout

```
ha-panorama/
├── repository.yaml          # add-on repository manifest
├── README.md
└── panorama/                # the add-on
    ├── config.yaml          # manifest + Options schema
    ├── build.yaml           # per-arch base images
    ├── Dockerfile
    ├── run.sh               # bashio entrypoint (pulls MQTT service creds)
    ├── requirements.txt
    ├── DOCS.md
    ├── onvif_panorama.py    # vendored capture/stitch/dewarp engine
    └── app/                 # add-on service
        ├── main.py          # wiring: config, MQTT, scheduler, web servers
        ├── config.py        # Options + live UI overrides
        ├── capture.py       # capture manager + calibration
        ├── mqtt_bridge.py   # MQTT discovery
        ├── webserver.py     # Flask: Ingress UI + REST API
        └── templates/index.html
```

> Add `panorama/icon.png` (square) and `panorama/logo.png` for nicer store art.
