"""Configuration: Supervisor add-on options + live overrides saved from the UI.

Supervisor writes the add-on Options to /data/options.json. The Ingress UI can
save a small set of tuning overrides (columns, rows, preset, undistort) to
/data/runtime.json so you can dial them in without round-tripping through the
add-on Options dialog. Effective config = options.json then runtime.json on top.
"""
from __future__ import annotations

import json
import os
import threading
import time

OPTIONS_PATH = "/data/options.json"
RUNTIME_PATH = "/data/runtime.json"

# Keys the Ingress UI is allowed to override live.
OVERRIDABLE = {"columns", "rows", "preset", "undistort", "stitcher", "stitch_scale",
               "pan_burst", "tilt_burst", "crop_border"}

DEFAULTS = {
    "camera_host": "192.168.1.50",
    "onvif_user": "rtspuser",
    "onvif_password": "",
    "snapshot_user": "root",
    "snapshot_password": "",
    "preset": "2",
    "columns": 15,
    "rows": 5,
    "undistort": -0.08,
    "stitch_scale": 1.0,
    "pan_burst": 0.5,
    "tilt_burst": 0.5,
    "settle": 0.6,
    "preset_settle_timeout": 25.0,
    "stitcher": "auto",
    "verify_moves": True,
    "crop_border": True,
    "overlap_map": False,
    "schedule": "0 10 * * *",
    "run_on_startup": False,
    "keep_history": 24,
    "preview_max_px": 1920,
    "media_subdir": "panorama",
    "also_save_to_share": False,
    "log_level": "info",
}

_lock = threading.Lock()


def _read_json(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


_sup_cache = {"t": 0.0, "data": None}


def _supervisor_options() -> dict | None:
    """Current add-on Options from the Supervisor API. This reflects edits saved
    on the Configuration page immediately, without an add-on restart (the
    on-disk /data/options.json only refreshes at start). Cached briefly; returns
    None if the API isn't reachable so we can fall back to the file."""
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        return None
    now = time.time()
    if now - _sup_cache["t"] < 2.0:
        return _sup_cache["data"]
    data = None
    try:
        import requests
        r = requests.get("http://supervisor/addons/self/info",
                         headers={"Authorization": f"Bearer {token}"}, timeout=5)
        if r.status_code == 200:
            opts = r.json().get("data", {}).get("options")
            if isinstance(opts, dict) and opts:
                data = opts
    except Exception:       # noqa: BLE001 -- any failure -> fall back to file
        data = None
    _sup_cache.update(t=now, data=data)
    return data


def load() -> dict:
    """Return the effective, merged configuration:
    DEFAULTS < add-on Options (live from Supervisor, else /data/options.json)
            < UI overrides (/data/runtime.json)."""
    cfg = dict(DEFAULTS)
    cfg.update(_supervisor_options() or _read_json(OPTIONS_PATH))
    overrides = {k: v for k, v in _read_json(RUNTIME_PATH).items() if k in OVERRIDABLE}
    cfg.update(overrides)
    return cfg


def save_overrides(new_values: dict) -> dict:
    """Persist UI tuning overrides; returns the new effective config."""
    with _lock:
        current = _read_json(RUNTIME_PATH)
        for key, val in new_values.items():
            if key in OVERRIDABLE:
                current[key] = val
        os.makedirs(os.path.dirname(RUNTIME_PATH), exist_ok=True)
        tmp = RUNTIME_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(current, fh, indent=2)
        os.replace(tmp, RUNTIME_PATH)
    return load()


def clear_overrides() -> dict:
    """Remove all UI overrides so the add-on Options apply again."""
    with _lock:
        try:
            os.remove(RUNTIME_PATH)
        except FileNotFoundError:
            pass
    return load()


SUPERVISOR_OPTIONS_URL = "http://supervisor/addons/self/options"


def write_options(updates: dict) -> dict:
    """Persist the given OVERRIDABLE values into the add-on's own Options via the
    Supervisor API, making them permanent (they survive a UI 'Reset' and show up
    on the Configuration page). Clears the now-redundant UI overrides on success.
    Returns the new effective config; raises RuntimeError on failure.

    The Supervisor options endpoint *replaces* the stored options, so we must
    send the COMPLETE set or omitted optional keys would revert to their schema
    defaults. We build it from the on-disk options (which holds the real values,
    including passwords), overlay any live non-secret edits, then apply updates.
    """
    token = os.environ.get("SUPERVISOR_TOKEN")
    if not token:
        raise RuntimeError(
            "Supervisor API unavailable (no SUPERVISOR_TOKEN). Writing the add-on "
            "config only works when running as a Home Assistant add-on."
        )
    base = dict(DEFAULTS)
    base.update(_read_json(OPTIONS_PATH))          # real values, incl. passwords
    for key, val in (_supervisor_options() or {}).items():
        # Pick up live Configuration-page edits, but never let a possibly-masked
        # live password overwrite the real secret from options.json.
        if "password" not in key:
            base[key] = val
    for key, val in updates.items():
        if key in OVERRIDABLE:
            base[key] = val

    import requests
    try:
        r = requests.post(SUPERVISOR_OPTIONS_URL,
                          headers={"Authorization": f"Bearer {token}"},
                          json={"options": base}, timeout=15)
    except Exception as exc:        # noqa: BLE001
        raise RuntimeError(f"Could not reach the Supervisor API: {exc}") from exc
    if r.status_code != 200:
        raise RuntimeError(
            f"Supervisor rejected the options write (HTTP {r.status_code}): "
            f"{r.text[:300]}"
        )
    _sup_cache.update(t=0.0, data=None)            # force a refetch on next load()
    with _lock:                                    # overrides now redundant
        try:
            os.remove(RUNTIME_PATH)
        except FileNotFoundError:
            pass
    return load()


def mqtt_settings() -> dict | None:
    """MQTT broker details from run.sh (Supervisor service), or None."""
    host = os.environ.get("MQTT_HOST")
    if not host:
        return None
    ssl_raw = os.environ.get("MQTT_SSL", "false").lower()
    return {
        "host": host,
        "port": int(os.environ.get("MQTT_PORT") or 1883),
        "username": os.environ.get("MQTT_USER") or None,
        "password": os.environ.get("MQTT_PASSWORD") or None,
        "ssl": ssl_raw in ("true", "1", "yes"),
    }
