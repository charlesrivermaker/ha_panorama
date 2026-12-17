"""Flask app: serves the Ingress calibration UI and the REST API.

All browser-facing URLs in the template are RELATIVE so they resolve correctly
behind the HA Ingress path prefix.
"""
from __future__ import annotations

import logging
import os

from flask import Flask, Response, jsonify, render_template, request

log = logging.getLogger("panorama.web")

SAFE_KEYS = (
    "camera_host", "preset", "columns", "rows", "undistort", "stitcher", "stitch_scale",
    "pan_burst", "tilt_burst", "settle", "preset_settle_timeout", "verify_moves",
    "crop_border", "overlap_map", "schedule", "run_on_startup", "keep_history",
    "preview_max_px", "media_subdir",
)


def _safe_config(cfg: dict) -> dict:
    return {k: cfg.get(k) for k in SAFE_KEYS}


def create_app(capture, cfg_module) -> Flask:
    app = Flask(__name__)

    def _jpeg(data: bytes) -> Response:
        return Response(data, mimetype="image/jpeg")

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/status")
    def status():
        return jsonify({"state": capture.get_state(),
                        "config": _safe_config(cfg_module.load())})

    @app.post("/api/capture")
    def do_capture():
        # Optional {"overlap_map": true} forces the overlap diagnostic on for
        # just this run (a quick settings check), without changing saved config.
        body = request.get_json(silent=True) or {}
        extra = {"overlap_map": True} if body.get("overlap_map") else None
        started = capture.capture_async("rest", extra_cfg=extra)
        code = 202 if started else 409
        return jsonify({"started": started,
                        "reason": None if started else "a capture is already running"}), code

    @app.get("/api/latest.jpg")
    def latest():
        cfg = cfg_module.load()
        path = os.path.join("/media", cfg.get("media_subdir", "panorama"), "latest.jpg")
        if not os.path.exists(path):
            return jsonify({"error": "no panorama yet"}), 404
        with open(path, "rb") as fh:
            return _jpeg(fh.read())

    @app.get("/api/latest_overlap.png")
    def latest_overlap():
        cfg = cfg_module.load()
        path = os.path.join("/media", cfg.get("media_subdir", "panorama"),
                            "latest_overlap.png")
        if not os.path.exists(path):
            return jsonify({"error": "no overlap map yet"}), 404
        with open(path, "rb") as fh:
            return Response(fh.read(), mimetype="image/png")

    @app.post("/api/grab")
    def grab():
        use_preset = bool((request.get_json(silent=True) or {}).get("use_preset", False))
        try:
            return _jpeg(capture.grab_single(use_preset=use_preset))
        except Exception as exc:                 # noqa: BLE001
            log.warning("grab failed: %s", exc)
            return jsonify({"error": str(exc)}), 502

    @app.post("/api/calibrate")
    def calibrate():
        body = request.get_json(silent=True) or {}
        ks = body.get("ks") or [0.0, -0.05, -0.08, -0.11, -0.14, -0.17]
        try:
            ks = [float(k) for k in ks]
        except (TypeError, ValueError):
            return jsonify({"error": "ks must be numbers"}), 400
        use_preset = bool(body.get("use_preset", True))
        try:
            return _jpeg(capture.calibrate(ks, use_preset=use_preset))
        except Exception as exc:                 # noqa: BLE001
            log.warning("calibrate failed: %s", exc)
            return jsonify({"error": str(exc)}), 502

    @app.get("/api/presets")
    def presets():
        try:
            return jsonify({"presets": capture.list_presets()})
        except Exception as exc:                 # noqa: BLE001
            return jsonify({"error": str(exc)}), 502

    @app.get("/api/settings")
    def get_settings():
        return jsonify(_safe_config(cfg_module.load()))

    def _parse_settings(body):
        """Coerce a settings body to the allowed, typed subset. Returns
        (allowed, error_response_or_None)."""
        allowed = {}
        for key in ("columns", "rows", "stitcher", "preset", "undistort",
                    "stitch_scale", "pan_burst", "tilt_burst", "crop_border"):
            if key not in body:
                continue
            try:
                if key in ("columns", "rows"):
                    allowed[key] = int(body[key])
                elif key in ("undistort", "stitch_scale", "pan_burst", "tilt_burst"):
                    allowed[key] = float(body[key])
                elif key == "crop_border":
                    allowed[key] = bool(body[key])
                else:
                    allowed[key] = str(body[key])
            except (TypeError, ValueError):
                return None, (jsonify({"error": f"bad value for {key}"}), 400)
        return allowed, None

    @app.post("/api/settings")
    def set_settings():
        allowed, err = _parse_settings(request.get_json(silent=True) or {})
        if err:
            return err
        new_cfg = cfg_module.save_overrides(allowed)
        log.info("Overrides saved: %s", allowed)
        return jsonify({"saved": allowed, "config": _safe_config(new_cfg)})

    @app.post("/api/settings/reset")
    def reset_settings():
        new_cfg = cfg_module.clear_overrides()
        log.info("Overrides cleared; using add-on Options")
        return jsonify({"config": _safe_config(new_cfg)})

    @app.post("/api/settings/persist")
    def persist_settings():
        """Write the current UI tuning values into the add-on's own Options so
        they're permanent (and clear the live overrides)."""
        allowed, err = _parse_settings(request.get_json(silent=True) or {})
        if err:
            return err
        try:
            new_cfg = cfg_module.write_options(allowed)
        except RuntimeError as exc:
            log.warning("Persist to add-on config failed: %s", exc)
            return jsonify({"error": str(exc)}), 502
        log.info("Settings written to add-on Options: %s", allowed)
        return jsonify({"saved": allowed, "config": _safe_config(new_cfg)})

    @app.get("/api/health")
    def health():
        return jsonify({"ok": True})

    return app
