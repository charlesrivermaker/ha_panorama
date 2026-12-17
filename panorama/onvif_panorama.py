#!/usr/bin/env python3
"""
Pan an ONVIF camera across an arc and stitch the captured frames into a
panorama / composite image.

Self-contained: speaks ONVIF over raw SOAP (WS-Security UsernameToken digest),
grabs JPEG snapshots via the ONVIF snapshot URI, and stitches with numpy phase
correlation. Only needs: requests, numpy, Pillow.

Example:
    ONVIF_PASS='secret' ./onvif_panorama.py 192.168.86.118 \
        --user ui_login --steps 10 --burst 0.4 --vx 0.5 --out panorama.jpg

Credentials: pass the password via --password, --password-file, or the
ONVIF_PASS environment variable (preferred so it never lands in shell history).
"""
import argparse
import base64
import hashlib
import io
import os
import queue
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
import xml.etree.ElementTree as ET

import requests
from requests.auth import HTTPDigestAuth, HTTPBasicAuth
import numpy as np
from PIL import Image

SOAP_ENV = "http://www.w3.org/2003/05/soap-envelope"
WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
PWDIGEST = ("http://docs.oasis-open.org/wss/2004/01/"
            "oasis-200401-wss-username-token-profile-1.0#PasswordDigest")
B64BIN = ("http://docs.oasis-open.org/wss/2004/01/"
          "oasis-200401-wss-soap-message-security-1.0#Base64Binary")


def _local(tag):
    return tag.split('}')[-1]


def _find(root, name):
    for e in root.iter():
        if _local(e.tag) == name:
            return e
    return None


def _find_all(root, name):
    return [e for e in root.iter() if _local(e.tag) == name]


class Onvif:
    def __init__(self, host, user, password, port=80,
                 snap_user=None, snap_pass=None):
        self.base = f"http://{host}:{port}"
        self.dev_url = f"{self.base}/onvif/device_service"
        self.media_url = self.dev_url
        self.ptz_url = self.dev_url
        self.user = user
        self.password = password
        # Majestic serves the snapshot (/image.jpg) behind HTTP Basic auth with
        # the *system* account, which is distinct from the ONVIF SOAP account.
        self.snap_user = snap_user or user
        self.snap_pass = snap_pass if snap_pass is not None else password
        self.time_offset = timedelta(0)
        self.ptoken = None
        self.snap = f"{self.base}/image.jpg"
        self.s = requests.Session()

    # --- SOAP plumbing -------------------------------------------------
    def _created(self):
        return (datetime.now(timezone.utc) + self.time_offset).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z")

    def _security(self):
        nonce = secrets.token_bytes(16)
        created = self._created()
        digest = base64.b64encode(
            hashlib.sha1(nonce + created.encode() + self.password.encode()).digest()
        ).decode()
        return (
            f'<wsse:Security xmlns:wsse="{WSSE}" xmlns:wsu="{WSU}" '
            's:mustUnderstand="1"><wsse:UsernameToken>'
            f'<wsse:Username>{self.user}</wsse:Username>'
            f'<wsse:Password Type="{PWDIGEST}">{digest}</wsse:Password>'
            f'<wsse:Nonce EncodingType="{B64BIN}">'
            f'{base64.b64encode(nonce).decode()}</wsse:Nonce>'
            f'<wsu:Created>{created}</wsu:Created>'
            '</wsse:UsernameToken></wsse:Security>')

    def call(self, url, body, auth=True):
        header = f"<s:Header>{self._security()}</s:Header>" if auth else ""
        env = (f'<?xml version="1.0" encoding="UTF-8"?>'
               f'<s:Envelope xmlns:s="{SOAP_ENV}">{header}'
               f'<s:Body>{body}</s:Body></s:Envelope>')
        r = self.s.post(url, data=env.encode(),
                        headers={"Content-Type": "application/soap+xml; charset=utf-8"},
                        timeout=15)
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            raise RuntimeError(f"HTTP {r.status_code} from {url}: {r.text[:300]}")
        fault = _find(root, 'Fault')
        if fault is not None:
            reason = _find(fault, 'Text')
            raise RuntimeError(f"SOAP Fault: {reason.text if reason is not None else r.text[:300]}")
        return root

    # --- ONVIF operations ---------------------------------------------
    def sync_time(self):
        """Use the device clock for the WS-Security timestamp (digest auth is
        clock-sensitive). GetSystemDateAndTime needs no auth."""
        try:
            root = self.call(self.dev_url,
                             '<GetSystemDateAndTime '
                             'xmlns="http://www.onvif.org/ver10/device/wsdl"/>',
                             auth=False)
            utc = _find(root, 'UTCDateTime')
            if utc is not None:
                d, t = _find(utc, 'Date'), _find(utc, 'Time')
                dev = datetime(int(_find(d, 'Year').text), int(_find(d, 'Month').text),
                               int(_find(d, 'Day').text), int(_find(t, 'Hour').text),
                               int(_find(t, 'Minute').text), int(_find(t, 'Second').text),
                               tzinfo=timezone.utc)
                self.time_offset = dev - datetime.now(timezone.utc)
                print(f"[onvif] device clock offset {self.time_offset.total_seconds():+.0f}s")
        except Exception as e:
            print(f"[onvif] time sync skipped ({e})")

    def discover(self):
        root = self.call(self.dev_url,
                         '<GetServices xmlns="http://www.onvif.org/ver10/device/wsdl">'
                         '<IncludeCapability>false</IncludeCapability></GetServices>')
        for svc in _find_all(root, 'Service'):
            ns, xa = _find(svc, 'Namespace'), _find(svc, 'XAddr')
            if ns is None or xa is None:
                continue
            if '/media/wsdl' in ns.text:
                self.media_url = xa.text
            elif '/ptz/wsdl' in ns.text:
                self.ptz_url = xa.text
        print(f"[onvif] media={self.media_url}")
        print(f"[onvif] ptz  ={self.ptz_url}")

    def profile(self):
        root = self.call(self.media_url,
                         '<GetProfiles xmlns="http://www.onvif.org/ver10/media/wsdl"/>')
        profs = _find_all(root, 'Profiles')
        if not profs:
            raise RuntimeError("no media profiles returned")
        self.ptoken = profs[0].get('token')
        print(f"[onvif] profile token={self.ptoken}")

    def snapshot_uri(self):
        try:
            root = self.call(self.media_url,
                             '<GetSnapshotUri xmlns="http://www.onvif.org/ver10/media/wsdl">'
                             f'<ProfileToken>{self.ptoken}</ProfileToken></GetSnapshotUri>')
            u = _find(root, 'Uri')
            if u is not None and u.text:
                self.snap = u.text
        except Exception as e:
            print(f"[onvif] GetSnapshotUri failed ({e}); falling back to {self.snap}")
        print(f"[onvif] snapshot uri={self.snap}")

    def grab(self):
        last = None
        for auth in (HTTPBasicAuth(self.snap_user, self.snap_pass),
                     HTTPDigestAuth(self.snap_user, self.snap_pass),
                     HTTPBasicAuth(self.user, self.password), None):
            r = self.s.get(self.snap, auth=auth, timeout=15)
            last = r.status_code
            if r.status_code == 200 and r.content[:2] == b'\xff\xd8':
                return Image.open(io.BytesIO(r.content)).convert('RGB')
        raise RuntimeError(f"snapshot fetch failed (HTTP {last}); "
                           f"check --http-user/--http-pass (system login)")

    def move(self, vx, vy=0.0):
        self.call(self.ptz_url,
                  '<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                  f'<ProfileToken>{self.ptoken}</ProfileToken><Velocity>'
                  f'<PanTilt x="{vx}" y="{vy}" '
                  'xmlns="http://www.onvif.org/ver10/schema"/></Velocity></ContinuousMove>')

    def zoom(self, vz):
        """Continuous zoom; vz<0 = wide (out), vz>0 = tele (in), -1..1."""
        self.call(self.ptz_url,
                  '<ContinuousMove xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                  f'<ProfileToken>{self.ptoken}</ProfileToken><Velocity>'
                  f'<Zoom x="{vz}" xmlns="http://www.onvif.org/ver10/schema"/>'
                  '</Velocity></ContinuousMove>')

    def stop(self):
        self.call(self.ptz_url,
                  '<Stop xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                  f'<ProfileToken>{self.ptoken}</ProfileToken>'
                  '<PanTilt>true</PanTilt><Zoom>true</Zoom></Stop>')

    def goto_preset(self, token):
        """Recall a stored preset. Presets DO work on this camera (pan/tilt AND
        zoom are restored), unlike AbsoluteMove which is a silent no-op. The
        preset token is the ONVIF token string (e.g. '100'), listed by GetPresets."""
        self.call(self.ptz_url,
                  '<GotoPreset xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                  f'<ProfileToken>{self.ptoken}</ProfileToken>'
                  f'<PresetToken>{token}</PresetToken></GotoPreset>')

    def list_presets(self):
        root = self.call(self.ptz_url,
                         '<GetPresets xmlns="http://www.onvif.org/ver20/ptz/wsdl">'
                         f'<ProfileToken>{self.ptoken}</ProfileToken></GetPresets>')
        out = []
        for p in _find_all(root, 'Preset'):
            nm = _find(p, 'Name')
            out.append((p.get('token'), nm.text if nm is not None else ''))
        return out


def wait_settled(cam, max_wait=25.0, interval=1.3, thresh=1.5):
    """Grab frames until the view stops changing (i.e. the PTZ move finished),
    so a snapshot isn't taken mid-travel. Returns (settled: bool, secs: float).
    GotoPreset on this camera can take ~16s+ to complete from a far start."""
    prev = None
    stable = 0
    t0 = time.time()
    while time.time() - t0 < max_wait:
        a = np.asarray(cam.grab().convert('L').resize((160, 90)), dtype=np.float32)
        if prev is not None and np.abs(a - prev).mean() < thresh:
            stable += 1
            if stable >= 2:
                return True, time.time() - t0
        else:
            stable = 0
        prev = a
        time.sleep(interval)
    return False, time.time() - t0


# --- pan / tilt capture -----------------------------------------------
def _frame_diff(a, b):
    """Mean abs luma difference on a downscaled pair -- cheap 'did the view change'."""
    aa = np.asarray(a.convert('L').resize((320, 180)), dtype=np.float32)
    bb = np.asarray(b.convert('L').resize((320, 180)), dtype=np.float32)
    return float(np.abs(aa - bb).mean())


def pan_tilt_capture(cam, steps, burst, vx, settle, rows=1, tilt_burst=0.3, vy=0.5,
                     homed=False, verify=True, verify_thresh=10.0, verify_retries=2,
                     on_frame=None):
    """Capture a grid of frames. rows==1 is a single pan sweep; rows>1 adds tilt
    rows for a 2D mosaic, snaking (alternating pan direction) to avoid re-seeks.
    Seeks to one corner first, so the grid is centered on the start view. The
    OpenCV stitcher recovers the 2D layout from feature overlap, so rows must
    overlap vertically (keep tilt_burst small) as columns overlap horizontally.

    verify=True guards against the camera's occasional dropped ContinuousMove:
    after each pan step it checks the new frame actually changed vs the previous
    one, and re-issues the move (up to verify_retries) if it looks like a
    duplicate -- otherwise a swallowed move yields a duplicate frame + a gap that
    smears the stitch locally."""
    def pan_step():
        cam.move(pan_dir * vx, 0.0)
        time.sleep(burst)
        cam.stop()
        time.sleep(settle)

    frames = []
    if not homed:
        msg = f"[seek] pan to edge ({(steps - 1) * burst:.1f}s)"
        if rows > 1:
            msg += f", tilt up to top edge ({(rows - 1) * tilt_burst:.1f}s)"
        print(msg + " ...")
        cam.move(-vx, 0.0)
        time.sleep((steps - 1) * burst)
        cam.stop()
        time.sleep(settle)
        if rows > 1:
            cam.move(0.0, vy)
            time.sleep((rows - 1) * tilt_burst)
            cam.stop()
            time.sleep(settle)

    pan_dir = 1.0
    total = rows * steps
    n = 0
    for r in range(rows):
        prev = None                           # first column of a row: no pan step to verify
        for i in range(steps):
            if i == 0:
                img = cam.grab()
            else:
                pan_step()
                img = cam.grab()
                tries = 0
                while (verify and prev is not None
                       and _frame_diff(img, prev) < verify_thresh
                       and tries < verify_retries):
                    tries += 1
                    print(f"    [verify] pan step looked dropped "
                          f"(Δ<{verify_thresh:.0f}); retry {tries}/{verify_retries}")
                    pan_step()
                    img = cam.grab()
            if on_frame is not None:
                on_frame(img)         # hand off for pipelined dewarp; don't retain
            else:
                frames.append(img)
            prev = img
            n += 1
            print(f"[cap] row {r + 1}/{rows} col {i + 1}/{steps}  (total {n}/{total})")
        if r < rows - 1:                      # step down one tilt row, then snake back
            cam.move(0.0, -vy)
            time.sleep(tilt_burst)
            cam.stop()
            time.sleep(settle)
            pan_dir = -pan_dir
    return frames


# --- stitching (numpy phase correlation) ------------------------------
def _band(img, frac=0.6):
    a = np.asarray(img.convert('L'), dtype=np.float32)
    h = a.shape[0]
    y0, y1 = int(h * (1 - frac) / 2), int(h * (1 + frac) / 2)
    return a[y0:y1]


def _phase_shift(a, b):
    """Return (dx, dy) that aligns b onto a via phase correlation."""
    win = np.hanning(a.shape[0])[:, None] * np.hanning(a.shape[1])[None, :]
    A = np.fft.rfft2(a * win)
    B = np.fft.rfft2(b * win)
    R = A * np.conj(B)
    R /= np.abs(R) + 1e-9
    r = np.fft.irfft2(R, s=a.shape)
    dy, dx = np.unravel_index(int(np.argmax(r)), r.shape)
    if dy > a.shape[0] // 2:
        dy -= a.shape[0]
    if dx > a.shape[1] // 2:
        dx -= a.shape[1]
    return dx, dy


def stitch(frames, scale):
    small = [f.resize((int(f.width * scale), int(f.height * scale))) for f in frames]
    grays = [_band(f) for f in small]
    # inter-frame shifts
    deltas = [(0, 0)]
    for i in range(1, len(small)):
        deltas.append(_phase_shift(grays[i - 1], grays[i]))
    # reject outliers using the median horizontal step
    dxs = sorted(abs(d[0]) for d in deltas[1:] if d[0] != 0)
    med = dxs[len(dxs) // 2] if dxs else small[0].width // 4
    cx, cy, offs = 0, 0, [(0, 0)]
    for dx, dy in deltas[1:]:
        if abs(dx) > 3 * med + 5 or abs(dx) < 1:
            dx = int(np.sign(dx) * med) if dx else -med  # fall back to median step
        if abs(dy) > small[0].height // 4:
            dy = 0
        cx += dx
        cy += dy
        offs.append((cx, cy))
    xs = [o[0] for o in offs]
    ys = [o[1] for o in offs]
    W = max(x for x in xs) - min(xs) + small[0].width
    H = max(y for y in ys) - min(ys) + small[0].height
    canvas = Image.new('RGB', (W, H), (20, 20, 20))
    order = sorted(range(len(small)), key=lambda i: offs[i][0])  # left-to-right
    for i in order:
        x, y = offs[i]
        canvas.paste(small[i], (x - min(xs), y - min(ys)))
    return canvas


def stitch_opencv(frames):
    """Fully-automatic OpenCV panorama stitcher. Needs opencv-python."""
    import cv2  # noqa: imported lazily so the script runs without it
    imgs = [np.asarray(f)[:, :, ::-1].copy() for f in frames]  # RGB->BGR
    maker = (cv2.Stitcher_create if hasattr(cv2, "Stitcher_create")
             else cv2.createStitcher)
    st = maker(cv2.Stitcher_PANORAMA) if hasattr(cv2, "Stitcher_PANORAMA") else maker()
    status, pano = st.stitch(imgs)
    if status != cv2.Stitcher_OK:
        raise RuntimeError(f"OpenCV Stitcher status {status} "
                           "(1=need more imgs, 2=homography est fail, 3=camera adjust fail)")
    return Image.fromarray(pano[:, :, ::-1])  # BGR->RGB


def stitch_package(frame_paths):
    """Use the 'stitching' pip package (OpenCV detail pipeline). Best quality
    of the automatic options; needs `pip install stitching`. SIFT + a lenient
    confidence threshold hold up better on low-texture scenes (blank walls)."""
    from stitching import Stitcher  # noqa
    # crop=False: the package's auto-cropper (Cropper) raises "Invalid Contour"
    # on some wide multi-row panoramas and aborts the whole stitch (forcing a
    # fall back to the far inferior basic OpenCV Stitcher). We don't want it to
    # trim content anyway -- a black border around a spherical pano is fine.
    pano = Stitcher(detector="sift", confidence_threshold=0.3,
                    crop=False).stitch(list(frame_paths))
    return Image.fromarray(np.asarray(pano)[:, :, ::-1])


def undistort_fisheye(img, k1, k2=0.0, crop=0.045):
    """Radial (barrel) lens correction via a destination->source remap, pure
    numpy (no OpenCV needed). k1 < 0 flattens this camera's fisheye bow, found by
    a plumb-line check on the room's straight edges. ZOOM-DEPENDENT: ~-0.50 at the
    full-wide zoom stop, ~-0.30 a little zoomed-in, ~-0.17 full tele; recheck if
    you re-zoom. `crop` trims the border so no undefined edge enters. PIL in/out."""
    if not k1 and not k2:
        return img
    a = np.asarray(img)
    h, w = a.shape[:2]
    cx, cy = w / 2.0, h / 2.0
    rn = np.hypot(cx, cy)
    yi, xi = np.mgrid[0:h, 0:w]
    x = (xi - cx) / rn
    y = (yi - cy) / rn
    r2 = x * x + y * y
    zoom = 1.0 + k1 + k2                      # keep corners in-frame
    f = (1.0 + k1 * r2 + k2 * r2 * r2) / zoom
    sx = x * f * rn + cx
    sy = y * f * rn + cy
    x0 = np.floor(sx).astype(np.intp)
    y0 = np.floor(sy).astype(np.intp)
    wx = (sx - x0)[..., None]
    wy = (sy - y0)[..., None]
    x1 = np.clip(x0 + 1, 0, w - 1)
    y1 = np.clip(y0 + 1, 0, h - 1)
    x0 = np.clip(x0, 0, w - 1)
    y0 = np.clip(y0, 0, h - 1)
    out = (a[y0, x0] * (1 - wx) * (1 - wy) + a[y0, x1] * wx * (1 - wy) +
           a[y1, x0] * (1 - wx) * wy + a[y1, x1] * wx * wy).astype(a.dtype)
    m = int(min(h, w) * crop)
    if m:
        out = out[m:h - m, m:w - m]
    return Image.fromarray(out)


def _grid_positions(n, rows, cols):
    """(row, col) for each capture-order index of a snake-scanned rows x cols grid
    (odd rows reversed, matching pan_tilt_capture)."""
    pos = []
    for idx in range(n):
        r = idx // cols
        w = idx % cols
        c = w if (r % 2 == 0) else (cols - 1 - w)
        pos.append((r, c))
    return pos


def stitch_neighbors(frame_paths, rows, cols):
    """OpenCV detail stitch that matches only grid-NEIGHBOUR image pairs (from the
    known snake capture order) instead of all pairs. One global bundle-adjustment
    solve, but matching drops from ~O(n^2) to ~O(n). Needs the 'stitching' pkg."""
    import types
    from stitching import Stitcher  # noqa
    paths = list(frame_paths)
    n = len(paths)
    if rows * cols != n:
        raise RuntimeError(f"neighbors needs rows*cols==frames ({rows}x{cols}!={n})")
    pos = _grid_positions(n, rows, cols)
    mask = np.zeros((n, n), np.uint8)
    pairs = 0
    for i in range(n):
        ri, ci = pos[i]
        for j in range(i + 1, n):
            rj, cj = pos[j]
            if max(abs(ri - rj), abs(ci - cj)) == 1:   # 8-neighbourhood
                mask[i, j] = mask[j, i] = 1
                pairs += 1
    print(f"[neighbors] {rows}x{cols} grid -> matching {pairs} pairs "
          f"(vs {n * (n - 1) // 2} all-pairs)")
    st = Stitcher(detector="sift", confidence_threshold=0.3, crop=False)
    st.match_features = types.MethodType(
        lambda self, features: self.matcher.match_features(features, mask), st)
    pano = st.stitch(paths)
    return Image.fromarray(np.asarray(pano)[:, :, ::-1])


def _best_advance(a, b, axis=1, min_frac=0.03):
    """Measure how far frame b is advanced from frame a along `axis`
    (1 = horizontal/right neighbour, 0 = vertical/below neighbour) by scanning
    only POSITIVE shifts and scoring the overlap region with normalized
    cross-correlation. Unlike phase correlation this has no half-width
    wrap-around ambiguity, so it reads sub-50%-overlap steps correctly.
    Returns (advance_px, confidence -1..1)."""
    n = a.shape[axis]
    best_s, best_c = n, -2.0
    for s in range(max(1, int(n * min_frac)), n):
        if axis == 1:
            oa, ob = a[:, s:], b[:, :n - s]
        else:
            oa, ob = a[s:, :], b[:n - s, :]
        if oa.size < 64:
            break
        va = oa - oa.mean()
        vb = ob - ob.mean()
        d = float(np.sqrt((va * va).sum() * (vb * vb).sum()))
        if d <= 0:
            continue
        c = float((va * vb).sum() / d)
        if c > best_c:
            best_c, best_s = c, s
    return best_s, best_c


def overlap_map(frames, rows, cols, out_path, target_w=200):
    """Render a diagnostic image showing how much adjacent capture frames
    overlap -- a tuning aid for the --burst / --tilt-burst distances.

    It measures the typical horizontal step between side-by-side frames and the
    vertical step between stacked rows (phase correlation on downscaled frames),
    lays every frame out on a regular grid at those measured steps, and colours
    the canvas by how many frames cover each pixel:
        0 = GAP (nothing captured there -- the stitch will have a hole)
        1 = single coverage (no overlap margin -- fragile stitch)
        2 = good (a neighbour overlaps)
        3+ = heavy overlap (wasted travel; bursts could be larger)
    Each frame footprint is outlined and numbered in capture order, and the
    measured horizontal/vertical overlap fractions are printed in a legend.
    Returns out_path (or None if there was nothing to draw)."""
    from PIL import ImageDraw
    n = len(frames)
    if n < 1:
        return None
    rows = max(1, rows)
    cols = cols or n
    scale = min(1.0, target_w / float(frames[0].width))
    fw = max(1, int(round(frames[0].width * scale)))
    fh = max(1, int(round(frames[0].height * scale)))
    small = [f.resize((fw, fh)) for f in frames]
    grays = [np.asarray(f.convert('L'), dtype=np.float32) for f in small]
    pos = _grid_positions(n, rows, cols)
    idx_at = {rc: i for i, rc in enumerate(pos)}
    hmag, vmag = [], []
    h_total = h_bad = v_total = v_bad = 0
    for (r, c), i in idx_at.items():
        j = idx_at.get((r, c + 1))               # right neighbour (same row)
        if j is not None:
            h_total += 1
            s, conf = _best_advance(grays[i], grays[j], axis=1)
            if conf > 0.12:                      # ignore unmatchable pairs
                hmag.append(s)
            else:
                h_bad += 1                        # no measurable overlap / flat scene
        j = idx_at.get((r + 1, c))               # neighbour in the row below
        if j is not None:
            v_total += 1
            s, conf = _best_advance(grays[i], grays[j], axis=0)
            if conf > 0.12:
                vmag.append(s)
            else:
                v_bad += 1

    def _med(xs, fb):
        xs = sorted(xs)
        return xs[len(xs) // 2] if xs else fb

    # When a dimension has neighbours but none could be matched, the overlap is
    # unmeasurable (frames don't overlap, or the scene is too flat) -- fall back
    # to abutting for the layout but flag it rather than report a bogus 0%.
    h_measured = bool(hmag)
    v_measured = bool(vmag)
    hx = _med(hmag, fw)          # horizontal advance per column (small-scale px)
    vy = _med(vmag, fh)          # vertical advance per row
    ov_h = max(0.0, 1.0 - hx / float(fw))
    ov_v = max(0.0, 1.0 - vy / float(fh))
    unmeasurable = (h_total and not h_measured) or (v_total and not v_measured)

    margin = 8
    W = int(round((cols - 1) * hx)) + fw + 2 * margin
    H = int(round((rows - 1) * vy)) + fh + 2 * margin
    cov = np.zeros((H, W), dtype=np.int32)
    boxes = []
    for i, (r, c) in enumerate(pos):
        x0 = margin + int(round(c * hx))
        y0 = margin + int(round(r * vy))
        cov[y0:y0 + fh, x0:x0 + fw] += 1
        boxes.append((i, x0, y0))

    palette = {0: (110, 25, 25),    # gap        -> dark red
               1: (35, 85, 150),    # single     -> blue
               2: (45, 150, 65),    # good       -> green
               3: (215, 155, 45)}   # heavy      -> amber
    rgb = np.full((H, W, 3), 20, dtype=np.uint8)
    for k, col in palette.items():
        rgb[cov == k] = col
    rgb[cov >= 4] = (200, 60, 40)                # 4+ -> red

    foot = 58
    canvas = Image.new('RGB', (W, H + foot), (20, 20, 20))
    canvas.paste(Image.fromarray(rgb), (0, 0))
    draw = ImageDraw.Draw(canvas)
    for i, x0, y0 in boxes:
        draw.rectangle([x0, y0, x0 + fw - 1, y0 + fh - 1], outline=(255, 255, 255))
        draw.text((x0 + 3, y0 + 2), str(i), fill=(255, 255, 255))
    legend = [((110, 25, 25), "gap"), ((35, 85, 150), "1x"),
              ((45, 150, 65), "2x good"), ((215, 155, 45), "3x"),
              ((200, 60, 40), "4x+")]
    lx = margin
    for col, label in legend:
        draw.rectangle([lx, H + 8, lx + 14, H + 22], fill=col, outline=(200, 200, 200))
        draw.text((lx + 18, H + 10), label, fill=(230, 230, 230))
        lx += 18 + 7 * len(label) + 14
    # Only count as a gap an uncovered pixel INSIDE the frame-coverage region;
    # the cosmetic outer margin is always uncovered and isn't a real hole.
    xs0 = [b[1] for b in boxes]
    ys0 = [b[2] for b in boxes]
    gaps = bool((cov[min(ys0):max(ys0) + fh, min(xs0):max(xs0) + fw] == 0).any())

    def _dim(measured, ov, bad, total, single_lbl):
        if measured:
            txt = f"{ov:.0%}"
            if bad:
                txt += f" ({bad}/{total} unmatched)"
            return txt
        if total:
            return "UNMEASURABLE"
        return single_lbl

    h_txt = _dim(h_measured, ov_h, h_bad, h_total, "n/a")
    v_txt = _dim(v_measured, ov_v, v_bad, v_total, "single row")
    warn = gaps or unmeasurable
    note = "  GAPS PRESENT" if gaps else ("  OVERLAP UNMEASURABLE" if unmeasurable else "")
    draw.text((margin, H + 34),
              f"H overlap ~{h_txt}   V overlap ~{v_txt}   grid {rows}x{cols}{note}",
              fill=(255, 120, 120) if warn else (230, 230, 230))
    canvas.save(out_path)
    print(f"[overlap] map -> {out_path}  (H~{h_txt}, V~{v_txt}, "
          f"gaps={'YES' if gaps else ('UNMEASURABLE' if unmeasurable else 'none')})")
    return out_path


def autocrop_border(img, keep=0.5, thresh=6, work_w=600, min_keep_frac=0.5):
    """Trim the black border a warped/stitched panorama leaves behind.

    Removes outer rows/columns that are mostly black, keeping the content (and
    its gently wavy edges). `keep` is the minimum non-black fraction a kept edge
    row/col must have (so up to 1-keep black is tolerated at the trimmed edge).

    This is a MARGIN trim, not a clean rectangle: a curved/ballooned panorama has
    no large black-free rectangle -- cropping to zero black would throw away most
    of the picture -- so we just strip the big black frame and leave the small
    wavy black at the content edge. A no-op when there's nothing to trim. PIL
    in/out. We do NOT use the 'stitching' package's own Cropper because it raises
    'Invalid Contour' and aborts the whole stitch on exactly these panoramas."""
    W, H = img.size
    sc = min(1.0, work_w / float(W))
    sw, sh = max(1, int(W * sc)), max(1, int(H * sc))
    m = np.asarray(img.convert("L").resize((sw, sh))) > thresh
    if not m.any():
        return img
    # Content bounding box (rows/cols with ANY content) -- this never cuts into
    # content and is our safe floor.
    cr = np.where(m.any(axis=1))[0]
    cc = np.where(m.any(axis=0))[0]
    by0, by1, bx0, bx1 = cr[0], cr[-1], cc[0], cc[-1]
    # Aggressive trim: drop outer rows/cols that are mostly (> 1-keep) black.
    rows = np.where(m.mean(axis=1) >= keep)[0]
    cols = np.where(m.mean(axis=0) >= keep)[0]
    # Use the aggressive trim ONLY if it still keeps most of the content envelope
    # in BOTH dimensions; otherwise a degenerate/curved stitch would get cropped
    # down to a useless strip, so fall back to the safe bounding box.
    if (len(rows) >= 2 and len(cols) >= 2
            and (rows[-1] - rows[0] + 1) >= min_keep_frac * (by1 - by0 + 1)
            and (cols[-1] - cols[0] + 1) >= min_keep_frac * (bx1 - bx0 + 1)):
        t, b, l, r = rows[0], rows[-1], cols[0], cols[-1]
    else:
        t, b, l, r = by0, by1, bx0, bx1
    box = (int(l / sc), int(t / sc), int((r + 1) / sc), int((b + 1) / sc))
    if box[2] - box[0] < 10 or box[3] - box[1] < 10:
        return img
    return img.crop(box)


def make_composite(frames, frame_paths, mode, scale, rows=1, cols=0):
    chain = {"auto": ["package", "opencv", "phase"]}.get(mode, [mode])
    hint = {"opencv": "pip install opencv-python",
            "package": "pip install stitching",
            "neighbors": "pip install stitching"}
    last = None
    for m in chain:
        try:
            if m == "phase":
                print("[stitch] numpy phase-correlation")
                return stitch(frames, scale)
            if m == "opencv":
                print("[stitch] OpenCV Stitcher")
                return stitch_opencv(frames)
            if m == "package":
                print("[stitch] 'stitching' package (OpenCV detail)")
                return stitch_package(frame_paths)
            if m == "neighbors":
                print("[stitch] neighbor-masked (OpenCV detail, grid-aware)")
                return stitch_neighbors(frame_paths, rows, cols or len(frame_paths))
        except ImportError as e:
            msg = f"[stitch] {m} unavailable ({e})."
            if m in hint:
                msg += f" Install with: {hint[m]}"
            print(msg + ("  Falling back." if mode == "auto" else ""))
            last = e
        except Exception as e:
            print(f"[stitch] {m} failed ({e})." + ("  Falling back." if mode == "auto" else ""))
            last = e
    raise RuntimeError(f"stitching failed via {chain}: {last}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--user", default="ui_login", help="ONVIF SOAP username")
    ap.add_argument("--password", default=os.environ.get("ONVIF_PASS"),
                    help="ONVIF SOAP password (or env ONVIF_PASS)")
    ap.add_argument("--password-file")
    ap.add_argument("--http-user", default="root",
                    help="HTTP Basic user for the snapshot (system login)")
    ap.add_argument("--http-pass", default=os.environ.get("SNAP_PASS"),
                    help="HTTP Basic password for the snapshot (or env SNAP_PASS)")
    ap.add_argument("--steps", type=int, default=10, help="frames across the arc")
    ap.add_argument("--burst", type=float, default=0.4, help="seconds of pan between frames")
    ap.add_argument("--vx", type=float, default=0.5, help="pan velocity -1..1")
    ap.add_argument("--settle", type=float, default=0.6, help="seconds to settle before a grab")
    ap.add_argument("--tilt-rows", type=int, default=1,
                    help="number of tilt rows: 1 = single pan sweep, >1 = 2D mosaic")
    ap.add_argument("--tilt-burst", type=float, default=0.3,
                    help="seconds of tilt between rows (smaller = more vertical overlap)")
    ap.add_argument("--vy", type=float, default=0.5, help="tilt velocity -1..1")
    ap.add_argument("--light", action="store_true",
                    help="turn the camera's white LED on for the capture (via led.sh "
                         "over SSH, using --http-user/--http-pass) and off afterward")
    ap.add_argument("--light-pct", type=int, default=100, help="LED brightness 0-100 with --light")
    ap.add_argument("--zoom-out", action="store_true",
                    help="zoom the lens fully out (wide) before capturing, for a repeatable FOV")
    ap.add_argument("--zoom-secs", type=float, default=5.0,
                    help="seconds to drive zoom to the wide stop with --zoom-out")
    ap.add_argument("--preset",
                    help="recall this ONVIF preset token (e.g. '100') as the start corner "
                         "AND zoom before capturing, instead of --home. A preset stores "
                         "pan+tilt+zoom and recalls to an absolute position, so it fixes "
                         "both the top-left origin and the FOV in one shot. The script "
                         "waits for the recall move to finish (it can take ~16s+ from a far "
                         "start) before capturing. Skips the timed seek, like --home")
    ap.add_argument("--preset-secs", type=float, default=25.0,
                    help="max seconds to wait for the GotoPreset move to settle (the script "
                         "polls the view and proceeds as soon as motion stops; this is the "
                         "timeout, so err generous -- a far recall can take ~16s+)")
    ap.add_argument("--home", action="store_true",
                    help="drive pan-left + tilt-up to the travel limits before capturing "
                         "(a repeatable top-left start corner); skips the timed seek")
    ap.add_argument("--home-secs", type=float, default=15.0,
                    help="seconds to drive (at full speed) to the pan/tilt limits with --home; "
                         "hitting the stop early is harmless, so err generous (pan travel is long)")
    ap.add_argument("--pre-x", type=float, default=0.0,
                    help="before capturing, pan for this many seconds at |--vx| "
                         "(signed: + right, - left) to offset the capture's start position")
    ap.add_argument("--pre-y", type=float, default=0.0,
                    help="before capturing, tilt for this many seconds at |--vy| "
                         "(signed: + up, - down) to offset the capture's start position")
    ap.add_argument("--verify-moves", dest="verify_moves", action="store_true", default=True,
                    help="(default on) after each pan step, confirm the frame changed and "
                         "re-issue the move if it didn't -- guards the camera's occasional "
                         "dropped ContinuousMove that otherwise leaves a duplicate frame")
    ap.add_argument("--no-verify-moves", dest="verify_moves", action="store_false",
                    help="disable the dropped-move check")
    ap.add_argument("--verify-thresh", type=float, default=10.0,
                    help="mean luma delta below which a pan step counts as 'didn't move'")
    ap.add_argument("--verify-retries", type=int, default=2,
                    help="max re-issues of a pan step that looks dropped")
    ap.add_argument("--save-raw", action="store_true",
                    help="also save the raw (pre-undistort) frames to <frames-dir>-raw/ so a "
                         "later re-dewarp or zoom recalibration is exact")
    ap.add_argument("--scale", type=float, default=0.34,
                    help="downscale factor for the phase stitcher's composite")
    ap.add_argument("--stitch-scale", type=float, default=1.0,
                    help="downscale every frame by this factor (0<f<=1) before "
                         "stitching -- cuts stitch memory/output size on low-RAM "
                         "hosts. 1.0 = full resolution")
    ap.add_argument("--stitcher", choices=["auto", "phase", "opencv", "package", "neighbors"],
                    default="auto",
                    help="auto tries 'stitching' pkg -> OpenCV -> built-in phase; "
                         "'package' needs pip install stitching; 'opencv' needs opencv-python; "
                         "'neighbors' = grid-aware matching (match only --tilt-rows x --steps "
                         "neighbours, one global solve) -- much faster on big grids")
    ap.add_argument("--undistort", default="-0.17",
                    help="fisheye barrel correction applied to each frame before "
                         "stitching: 'k1' or 'k1,k2'. ~-0.17 is the sweet spot for THIS "
                         "camera at any zoom (tested wide + mid): gentle, leaves a tiny "
                         "residual bow but no artifacts. Stronger values (<= -0.35) "
                         "OVER-correct and smear the frame corners into radial 'swoosh' "
                         "streaks -- avoid. 'none' or '0' disables it")
    ap.add_argument("--no-crop", dest="crop", action="store_false", default=True,
                    help="don't trim the black border off the stitched panorama "
                         "(default: trim it)")
    ap.add_argument("--crop-keep", type=float, default=0.5,
                    help="when cropping, the min non-black fraction a kept edge "
                         "row/col must have (higher = tighter crop but more content "
                         "loss; 0.5 strips the frame while keeping wavy edges)")
    ap.add_argument("--overlap-map", default="",
                    help="also write a diagnostic image to this path showing how "
                         "much adjacent frames overlap (coverage heatmap with the "
                         "measured H/V overlap %%) -- a tuning aid for --burst / "
                         "--tilt-burst. Empty = off")
    ap.add_argument("--out", default="panorama.jpg")
    ap.add_argument("--frames-dir", default="pano_frames")
    args = ap.parse_args()

    if args.password_file:
        args.password = open(args.password_file).read().strip()
    if not args.password:
        sys.exit("No password. Use --password, --password-file, or ONVIF_PASS.")
    if args.tilt_rows > 1 and args.stitcher == "phase":
        sys.exit("--stitcher phase is 1D only; use package or opencv for tilt rows.")
    if args.preset and (args.home or args.zoom_out):
        sys.exit("--preset sets both the start corner and zoom; do not combine it "
                 "with --home or --zoom-out.")

    cam = Onvif(args.host, args.user, args.password, args.port,
                snap_user=args.http_user, snap_pass=args.http_pass)
    cam.sync_time()
    cam.discover()
    cam.profile()
    cam.snapshot_uri()

    def set_led(state):
        led = os.path.join(os.path.dirname(os.path.abspath(__file__)), "led.sh")
        env = dict(os.environ, CAM_HOST=args.host, CAM_USER=args.http_user,
                   CAM_PASS=(args.http_pass or ""))
        try:
            subprocess.run([led, state, str(args.light_pct)], env=env,
                           timeout=30, check=False)
        except Exception as e:
            print(f"[light] led.sh {state} failed: {e}")

    if args.preset:
        print(f"[preset] recall preset token {args.preset!r} (sets start corner + zoom)")
        cam.goto_preset(args.preset)
        ok, secs = wait_settled(cam, max_wait=args.preset_secs)
        print(f"[preset] {'settled' if ok else 'STILL MOVING at timeout -- raise --preset-secs'}"
              f" after {secs:.1f}s")
        time.sleep(args.settle)
    if args.zoom_out:
        print(f"[zoom] -> wide end ({args.zoom_secs:.1f}s)")
        cam.zoom(-1.0)
        time.sleep(args.zoom_secs)
        cam.stop()
        time.sleep(args.settle)
    if args.home:
        print(f"[home] -> pan-left + tilt-up limits at full speed ({args.home_secs:.1f}s)")
        cam.move(-1.0, 1.0)   # full speed into the stops (homing; overshoot is harmless)
        time.sleep(args.home_secs)
        cam.stop()
        time.sleep(args.settle)
    if args.pre_x or args.pre_y:
        print(f"[pre-move] offset start: pan {args.pre_x:+.1f}s, tilt {args.pre_y:+.1f}s")
        if args.pre_x:
            cam.move(abs(args.vx) if args.pre_x > 0 else -abs(args.vx), 0.0)
            time.sleep(abs(args.pre_x))
            cam.stop()
            time.sleep(args.settle)
        if args.pre_y:
            cam.move(0.0, abs(args.vy) if args.pre_y > 0 else -abs(args.vy))
            time.sleep(abs(args.pre_y))
            cam.stop()
            time.sleep(args.settle)
    # --- processing pipeline ------------------------------------------
    # Dewarp (and optionally downscale) each frame in a background thread as
    # soon as it is captured, overlapping the CPU-bound dewarp with the next
    # (I/O-/motion-bound) grab. The GIL is released during the camera's sleeps,
    # network grabs, and numpy's heavy array ops, so this genuinely runs the
    # dewarp of frame N while frame N+1 is being captured -- shaving most of the
    # dewarp time off the total, and keeping peak memory lower (each raw frame
    # is released as soon as it's processed, instead of holding them all).
    und = args.undistort.strip().lower()
    do_dewarp = und not in ("none", "0", "0.0", "off", "")
    if do_dewarp:
        ks = [float(v) for v in args.undistort.split(",")]
        k1, k2 = ks[0], (ks[1] if len(ks) > 1 else 0.0)
    ss = args.stitch_scale
    do_scale = bool(ss and 0 < ss < 1.0)
    raw_dir = None
    if args.save_raw:
        raw_dir = args.frames_dir.rstrip("/") + "-raw"
        os.makedirs(raw_dir, exist_ok=True)
    if do_dewarp:
        print(f"[undistort] dewarping each frame as captured (k1={k1} k2={k2})")
    if do_scale:
        print(f"[scale] downscaling each frame to {ss:.0%} before stitching")

    processed = []                 # (index, PIL.Image) filled by the worker
    work_q = queue.Queue()
    work_err = []

    def _worker():
        while True:
            item = work_q.get()
            if item is None:
                work_q.task_done()
                break
            idx, img = item
            try:
                if raw_dir:
                    img.save(os.path.join(raw_dir, f"frame_{idx:02d}.jpg"), quality=95)
                if do_dewarp:
                    img = undistort_fisheye(img, k1, k2)
                if do_scale:
                    img = img.resize((max(1, int(img.width * ss)),
                                      max(1, int(img.height * ss))))
                processed.append((idx, img))
            except Exception as e:                     # noqa: BLE001
                work_err.append(e)
            finally:
                work_q.task_done()

    worker = threading.Thread(target=_worker, name="dewarp", daemon=True)
    worker.start()

    counter = {"i": 0}

    def _on_frame(img):
        work_q.put((counter["i"], img))
        counter["i"] += 1

    if args.light:
        print("[light] white LED on")
        set_led("on")
        time.sleep(1.0)
    try:
        pan_tilt_capture(cam, args.steps, args.burst, args.vx, args.settle,
                         args.tilt_rows, args.tilt_burst, args.vy,
                         homed=args.home or bool(args.preset),
                         verify=args.verify_moves,
                         verify_thresh=args.verify_thresh,
                         verify_retries=args.verify_retries,
                         on_frame=_on_frame)
    finally:
        if args.light:
            print("[light] white LED off")
            set_led("off")
        work_q.put(None)           # tell the worker to drain + stop
        worker.join()
    if work_err:
        raise work_err[0]
    if raw_dir:
        print(f"[save] {counter['i']} raw frames -> {raw_dir}/")

    processed.sort(key=lambda p: p[0])     # restore capture order
    frames = [img for _, img in processed]
    if do_scale:
        args.scale = 1.0   # phase fallback must not downscale a second time

    os.makedirs(args.frames_dir, exist_ok=True)
    frame_paths = []
    for i, f in enumerate(frames):
        p = os.path.join(args.frames_dir, f"frame_{i:02d}.jpg")
        f.save(p, quality=92)
        frame_paths.append(p)
    print(f"[save] {len(frames)} frames -> {args.frames_dir}/")

    if args.overlap_map:
        # Produced before stitching so it's available even if a big stitch OOMs.
        try:
            overlap_map(frames, args.tilt_rows, args.steps, args.overlap_map)
        except Exception as e:
            print(f"[overlap] map failed ({e})")

    pano = make_composite(frames, frame_paths, args.stitcher, args.scale,
                          args.tilt_rows, args.steps)
    if args.crop:
        before = pano.size
        pano = autocrop_border(pano, keep=args.crop_keep)
        if pano.size != before:
            print(f"[crop] trimmed border {before[0]}x{before[1]} -> "
                  f"{pano.width}x{pano.height}")
    pano.save(args.out, quality=92)
    print(f"[done] composite {pano.width}x{pano.height} -> {args.out}")


if __name__ == "__main__":
    main()
