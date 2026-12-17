"""Capture manager: runs the panorama engine, stores results, and builds the
live dewarp-calibration montage. Thread-safe; only one capture runs at a time.
"""
from __future__ import annotations

import collections
import datetime as dt
import glob
import io
import logging
import os
import shutil
import subprocess
import threading
import time

from PIL import Image, ImageDraw

import onvif_panorama as engine

log = logging.getLogger("panorama.capture")

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINE = os.path.join(APP_DIR, "onvif_panorama.py")
WORKDIR = "/data/work"
MEDIA_ROOT = "/media"
SHARE_ROOT = "/share"


def _describe_failure(returncode: int, output: str, cfg) -> str:
    """Turn a failed engine run into an actionable message. A negative return
    code means the process was killed by a signal -- on a low-RAM host that is
    almost always the OOM killer during the dewarp/stitch of a large panorama."""
    rc = returncode
    tail = "\n".join((output or "").splitlines()[-6:]).strip()
    if rc < 0:
        import signal
        try:
            name = signal.Signals(-rc).name
        except ValueError:
            name = f"signal {-rc}"
        n = int(cfg.get("columns", 0) or 0) * int(cfg.get("rows", 0) or 0)
        msg = (f"engine killed by {name}. This almost always means the Home "
               f"Assistant host ran out of memory while dewarping/stitching a "
               f"large panorama ({cfg.get('columns')}x{cfg.get('rows')} = {n} "
               f"full-resolution frames). Reduce columns/rows, or run on a host "
               f"with more RAM/swap.")
    else:
        msg = f"engine exited with code {rc}."
    if tail:
        msg += f"\nlast engine output:\n{tail}"
    return msg


class CaptureManager:
    def __init__(self, config_loader):
        self._load = config_loader
        self._lock = threading.Lock()         # serialize captures
        self._state_lock = threading.Lock()
        self._running = False
        self.on_result = None                 # callback(path, preview_bytes)
        self.state = {
            "running": False,
            "last_status": "idle",
            "last_run": None,
            "last_duration_s": None,
            "last_file": None,
            "last_error": None,
            "last_size": None,
        }

    # ----- helpers ----------------------------------------------------
    def _set_state(self, **kw):
        with self._state_lock:
            self.state.update(kw)

    def get_state(self) -> dict:
        with self._state_lock:
            return dict(self.state)

    def _media_dir(self, cfg) -> str:
        """Return (and create) the output dir. Raises RuntimeError with an
        actionable message if /media is missing or not writable."""
        if not os.path.isdir(MEDIA_ROOT):
            raise RuntimeError(
                f"Media directory '{MEDIA_ROOT}' is not present in the add-on. "
                "Home Assistant only mounts it once a media folder exists: create "
                "a 'media' folder on your HA box (e.g. via the Samba/SSH add-on, "
                "or Settings > System > Storage), then restart this add-on. "
                "The add-on already requests the 'media' mapping -- nothing to "
                "change in its config."
            )
        d = os.path.join(MEDIA_ROOT, cfg.get("media_subdir", "panorama"))
        try:
            os.makedirs(d, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(
                f"Could not create output directory '{d}': {exc}. Check that the "
                "add-on has write access to /media on your HA box."
            ) from exc
        if not os.access(d, os.W_OK):
            raise RuntimeError(
                f"Output directory '{d}' exists but is not writable by the "
                "add-on. Check the /media mount permissions on your HA box."
            )
        return d

    def _make_onvif(self, cfg):
        cam = engine.Onvif(
            cfg["camera_host"], cfg["onvif_user"], cfg["onvif_password"],
            snap_user=cfg.get("snapshot_user") or cfg["onvif_user"],
            snap_pass=cfg.get("snapshot_password") or None,
        )
        cam.sync_time()
        cam.discover()
        cam.profile()
        cam.snapshot_uri()
        return cam

    @staticmethod
    def _preview_bytes(path: str, max_px: int) -> bytes:
        img = Image.open(path).convert("RGB")
        w, h = img.size
        scale = min(1.0, max_px / float(max(w, h)))
        if scale < 1.0:
            img = img.resize((int(w * scale), int(h * scale)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        return buf.getvalue()

    # ----- the capture ------------------------------------------------
    def _build_args(self, cfg) -> list[str]:
        out = os.path.join(WORKDIR, "panorama.jpg")
        frames = os.path.join(WORKDIR, "frames")
        args = [
            "/opt/venv/bin/python3", ENGINE, str(cfg["camera_host"]),
            "--user", str(cfg["onvif_user"]),
            "--http-user", str(cfg.get("snapshot_user") or "root"),
            "--steps", str(int(cfg["columns"])),
            "--tilt-rows", str(int(cfg["rows"])),
            # This firmware ignores the ContinuousMove velocity magnitude (it
            # moves at a fixed speed), so distance per step is set by the burst
            # duration, not the velocity. Fixed at full speed.
            "--vx", "1.0",
            "--vy", "1.0",
            "--burst", str(cfg["pan_burst"]),
            "--tilt-burst", str(cfg["tilt_burst"]),
            "--settle", str(cfg["settle"]),
            "--undistort", str(cfg["undistort"]),
            "--stitch-scale", str(cfg.get("stitch_scale", 1.0)),
            "--stitcher", str(cfg.get("stitcher", "auto")),
            "--out", out,
            "--frames-dir", frames,
        ]
        preset = str(cfg.get("preset") or "").strip()
        if preset:
            args += ["--preset", preset,
                     "--preset-secs", str(cfg["preset_settle_timeout"])]
        else:
            # No preset -> fall back to the mechanical references.
            args += ["--home", "--zoom-out"]
        if not cfg.get("verify_moves", True):
            args.append("--no-verify-moves")
        if cfg.get("overlap_map"):
            args += ["--overlap-map", os.path.join(WORKDIR, "overlap.png")]
        return args

    def capture(self, trigger: str = "manual") -> bool:
        """Run one capture. Returns True on success. Non-blocking-safe: if a
        capture is already running, this returns False immediately."""
        if not self._lock.acquire(blocking=False):
            log.warning("Capture requested (%s) but one is already running", trigger)
            return False
        try:
            cfg = self._load()
            os.makedirs(WORKDIR, exist_ok=True)
            # Fail fast (before the multi-minute capture) if output can't be stored.
            try:
                mdir = self._media_dir(cfg)
            except RuntimeError as exc:
                log.error("%s", exc)
                self._set_state(running=False, last_status="error", last_error=str(exc),
                                last_run=dt.datetime.now().isoformat(timespec="seconds"))
                self._safe_cb_state()
                return False
            self._set_state(running=True, last_status="running", last_error=None)
            if self.on_result:
                self._safe_cb_state()
            t0 = time.time()
            log.info("Capture start (%s): %sx%s preset=%r k1=%s",
                     trigger, cfg["columns"], cfg["rows"],
                     cfg.get("preset"), cfg["undistort"])

            env = dict(os.environ)
            env["ONVIF_PASS"] = str(cfg.get("onvif_password") or "")
            env["SNAP_PASS"] = str(cfg.get("snapshot_password") or "")
            env["PYTHONUNBUFFERED"] = "1"   # so the engine's prints stream out live
            args = self._build_args(cfg)

            # Stream the engine's output line-by-line (merged stdout+stderr) so the
            # add-on log ticks along with the capture instead of dumping at the end.
            tail = collections.deque(maxlen=50)
            timed_out = {"v": False}
            proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)

            def _kill_on_timeout():
                timed_out["v"] = True
                proc.kill()
            watchdog = threading.Timer(1800, _kill_on_timeout)
            watchdog.start()
            try:
                for line in proc.stdout:
                    line = line.rstrip("\n")
                    log.info("[engine] %s", line)
                    tail.append(line)
                proc.wait()
            finally:
                watchdog.cancel()

            if proc.returncode != 0:
                if timed_out["v"]:
                    err = "timed out (30 min)"
                else:
                    err = _describe_failure(proc.returncode, "\n".join(tail), cfg)
                log.error("Capture failed: %s", err)
                self._set_state(running=False, last_status="error", last_error=err,
                                last_run=dt.datetime.now().isoformat(timespec="seconds"))
                self._safe_cb_state()
                return False

            src = os.path.join(WORKDIR, "panorama.jpg")
            if not os.path.exists(src):
                self._set_state(running=False, last_status="error",
                                last_error="no output file produced")
                self._safe_cb_state()
                return False

            ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
            dest = os.path.join(mdir, f"panorama_{ts}.jpg")
            shutil.copy2(src, dest)
            shutil.copy2(src, os.path.join(mdir, "latest.jpg"))
            # Overlap diagnostic (optional) rides alongside the panorama.
            ov_src = os.path.join(WORKDIR, "overlap.png")
            if cfg.get("overlap_map") and os.path.exists(ov_src):
                shutil.copy2(ov_src, os.path.join(mdir, f"panorama_{ts}_overlap.png"))
                shutil.copy2(ov_src, os.path.join(mdir, "latest_overlap.png"))
            if cfg.get("also_save_to_share"):
                try:
                    sdir = os.path.join(SHARE_ROOT, cfg.get("media_subdir", "panorama"))
                    os.makedirs(sdir, exist_ok=True)
                    shutil.copy2(src, os.path.join(sdir, "latest.jpg"))
                    shutil.copy2(src, os.path.join(sdir, f"panorama_{ts}.jpg"))
                    if cfg.get("overlap_map") and os.path.exists(ov_src):
                        shutil.copy2(ov_src, os.path.join(sdir, "latest_overlap.png"))
                except OSError as exc:
                    log.warning("share copy failed: %s", exc)

            self._prune(mdir, int(cfg.get("keep_history", 24)))
            size = Image.open(dest).size
            dur = round(time.time() - t0, 1)
            log.info("Capture done in %ss -> %s %s", dur, dest, size)

            preview = self._preview_bytes(dest, int(cfg.get("preview_max_px", 1920)))
            self._set_state(running=False, last_status="ok", last_error=None,
                            last_run=dt.datetime.now().isoformat(timespec="seconds"),
                            last_duration_s=dur, last_file=dest,
                            last_size=f"{size[0]}x{size[1]}")
            if self.on_result:
                try:
                    self.on_result(dest, preview)
                except Exception as exc:        # noqa: BLE001
                    log.warning("on_result callback error: %s", exc)
            self._safe_cb_state()
            return True
        except Exception as exc:                # noqa: BLE001
            log.exception("Capture crashed")
            self._set_state(running=False, last_status="error", last_error=str(exc))
            self._safe_cb_state()
            return False
        finally:
            self._lock.release()

    def capture_async(self, trigger: str = "manual") -> bool:
        if self._lock.locked():
            return False
        threading.Thread(target=self.capture, args=(trigger,), daemon=True).start()
        return True

    def _safe_cb_state(self):
        cb = getattr(self, "on_state", None)
        if cb:
            try:
                cb(self.get_state())
            except Exception as exc:            # noqa: BLE001
                log.debug("on_state cb error: %s", exc)

    @staticmethod
    def _prune(mdir: str, keep: int):
        if keep <= 0:
            return
        for pattern in ("panorama_*.jpg", "panorama_*_overlap.png"):
            files = sorted(glob.glob(os.path.join(mdir, pattern)))
            for old in files[:-keep]:
                try:
                    os.remove(old)
                except OSError:
                    pass

    # ----- calibration ------------------------------------------------
    def calibrate(self, k_values: list[float], use_preset: bool = True) -> bytes:
        """Grab one frame (optionally at the preset) and return a labeled montage
        JPEG of the frame dewarped at each k1 in k_values, so the user can pick."""
        cfg = self._load()
        with self._lock:                        # don't fight an active capture
            cam = self._make_onvif(cfg)
            preset = str(cfg.get("preset") or "").strip()
            if use_preset and preset:
                cam.goto_preset(preset)
                engine.wait_settled(cam, max_wait=float(cfg["preset_settle_timeout"]))
            src = cam.grab()

        cols = 2 if len(k_values) <= 4 else 3
        rows = (len(k_values) + cols - 1) // cols
        tw, th = 640, 360
        pad = 6
        sheet = Image.new("RGB", (cols * tw + (cols + 1) * pad,
                                  rows * th + (rows + 1) * pad), (20, 20, 20))
        draw = ImageDraw.Draw(sheet)
        for i, k in enumerate(k_values):
            img = src if abs(k) < 1e-6 else engine.undistort_fisheye(src, float(k), 0.0)
            thumb = img.resize((tw, th))
            x = pad + (i % cols) * (tw + pad)
            y = pad + (i // cols) * (th + pad)
            sheet.paste(thumb, (x, y))
            label = "k1=0 (raw)" if abs(k) < 1e-6 else f"k1={k:+.2f}"
            draw.rectangle([x, y, x + 150, y + 22], fill=(0, 0, 0))
            draw.text((x + 6, y + 6), label, fill=(255, 220, 0))
        buf = io.BytesIO()
        sheet.save(buf, "JPEG", quality=88)
        return buf.getvalue()

    def grab_single(self, use_preset: bool = False) -> bytes:
        cfg = self._load()
        with self._lock:
            cam = self._make_onvif(cfg)
            preset = str(cfg.get("preset") or "").strip()
            if use_preset and preset:
                cam.goto_preset(preset)
                engine.wait_settled(cam, max_wait=float(cfg["preset_settle_timeout"]))
            img = cam.grab()
        buf = io.BytesIO()
        img.resize((1280, 720)).save(buf, "JPEG", quality=85)
        return buf.getvalue()

    def list_presets(self) -> list[dict]:
        cfg = self._load()
        with self._lock:
            cam = self._make_onvif(cfg)
            presets = cam.list_presets()
        return [{"token": t, "name": n} for t, n in presets]
