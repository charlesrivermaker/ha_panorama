"""Entry point: wire config -> capture -> (MQTT, scheduler, web) and run."""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

# Make the vendored engine importable (/app/onvif_panorama.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from werkzeug.serving import make_server

from app import config
from app.capture import CaptureManager
from app.webserver import create_app

INGRESS_PORT = 8099
REST_PORT = 8098


def setup_logging():
    level = os.environ.get("LOG_LEVEL", "info").upper()
    level = {"TRACE": "DEBUG"}.get(level, level)
    lvl = getattr(logging, level, logging.INFO)
    logging.basicConfig(
        level=lvl,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    # "werkzeug" (German for "tool") is Flask's WSGI library; its per-request
    # access log floods at INFO because the Web UI polls /api/status every few
    # seconds. Keep it quiet unless we're actually debugging.
    if lvl > logging.DEBUG:
        logging.getLogger("werkzeug").setLevel(logging.WARNING)


def main():
    setup_logging()
    log = logging.getLogger("panorama.main")
    cfg = config.load()
    log.info("Camera Panorama starting (camera=%s, %sx%s, preset=%r, k1=%s)",
             cfg["camera_host"], cfg["columns"], cfg["rows"],
             cfg.get("preset"), cfg["undistort"])
    if not os.path.isdir("/media"):
        log.warning("/media is not mounted yet -- captures will fail until a "
                    "media folder exists on the HA box (create one via the "
                    "Samba/SSH add-on, then restart). Calibration and grab still "
                    "work without it.")

    capture = CaptureManager(config.load)

    # --- MQTT (optional) ---------------------------------------------
    bridge = None
    mqtt_cfg = config.mqtt_settings()
    if mqtt_cfg:
        from app.mqtt_bridge import MqttBridge
        bridge = MqttBridge(mqtt_cfg, on_command=lambda: capture.capture_async("mqtt"))
        capture.on_state = bridge.publish_state
        capture.on_result = lambda path, preview: bridge.publish_image(preview)
        bridge.start()
    else:
        log.info("MQTT disabled (no broker configured).")

    # --- scheduler ----------------------------------------------------
    scheduler = BackgroundScheduler(timezone=os.environ.get("TZ", "UTC"))
    sched_expr = str(cfg.get("schedule") or "").strip()
    if sched_expr:
        try:
            scheduler.add_job(lambda: capture.capture_async("schedule"),
                              CronTrigger.from_crontab(sched_expr),
                              id="periodic", max_instances=1, coalesce=True)
            log.info("Scheduled captures: cron %r", sched_expr)
        except ValueError as exc:
            log.error("Invalid schedule %r (%s); periodic capture disabled.",
                      sched_expr, exc)
    else:
        log.info("No schedule set; periodic capture disabled.")
    scheduler.start()

    if cfg.get("run_on_startup"):
        log.info("run_on_startup: capturing shortly after boot.")
        threading.Timer(15.0, lambda: capture.capture_async("startup")).start()

    # --- web servers --------------------------------------------------
    app = create_app(capture, config)
    rest = make_server("0.0.0.0", REST_PORT, app, threaded=True)
    threading.Thread(target=rest.serve_forever, daemon=True,
                     name="rest-server").start()
    log.info("REST API on :%s, Ingress UI on :%s", REST_PORT, INGRESS_PORT)
    ingress = make_server("0.0.0.0", INGRESS_PORT, app, threaded=True)
    try:
        ingress.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        scheduler.shutdown(wait=False)
        if bridge:
            bridge.stop()


if __name__ == "__main__":
    main()
