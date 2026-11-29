#!/usr/bin/env python3
"""
Volleyball VAR - laptop replay app

Records the last N seconds from every ESP32 camera, and lets you
instantly replay, slow-mo, frame-step, zoom and save clips.

Install once:   pip install flask requests
Run (1 camera): python var_app.py --cam http://192.168.1.50:81/stream
Run (6 cams):   python var_app.py --cam URL1 --cam URL2 ... --cam URL6
Try it without hardware:  python var_app.py --demo 2

Then open  http://localhost:5000  (or http://<laptop-ip>:5000 on a phone/tablet
on the same WiFi to use it as a remote control).

Keys:  R = replay   Esc/L = back to live   Space = play/pause
       <- / -> = frame step   1-4 = speed   S = save clip   F = toggle focus cam
"""
import argparse
import io
import os
import socket
import threading
import time
from collections import deque
from datetime import datetime

import json
import math

import requests
from flask import Flask, Response, jsonify, request

try:
    import cv2
    import numpy as np
except ImportError:  # ball tracking needs:  pip install opencv-python numpy
    cv2 = None
    np = None

# ---------------------------------------------------------------- settings
BUFFER_SECONDS = 60          # how much history each camera keeps in RAM
DEFAULT_REPLAY_SECONDS = 12  # how far back the REPLAY button grabs
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CLIPS_DIR = os.path.join(BASE_DIR, "clips")
CALIB_FILE = os.path.join(BASE_DIR, "calibration.json")


# ---------------------------------------------------------------- camera reader
class Camera:
    def __init__(self, cam_id, url):
        self.id = cam_id
        self.url = url
        self.frames = deque()            # (timestamp, jpeg_bytes)
        self.lock = threading.Lock()
        self.connected = False
        self.fps = 0.0
        self.last_error = ""
        self.new_frame = threading.Condition()
        self.offset = 0.0                # manual sync offset (seconds)

    def add_frame(self, jpg, ts=None):
        ts = ts if ts is not None else time.time()
        with self.lock:
            self.frames.append((ts, jpg))
            cutoff = ts - BUFFER_SECONDS
            while self.frames and self.frames[0][0] < cutoff:
                self.frames.popleft()
        with self.new_frame:
            self.new_frame.notify_all()

    def latest(self):
        with self.lock:
            return self.frames[-1] if self.frames else None

    def snapshot(self, start, end):
        with self.lock:
            return [(t + self.offset, j) for t, j in self.frames
                    if start <= t + self.offset <= end]

    def run(self):
        while True:
            try:
                self._read_stream()
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)[:120]
            self.connected = False
            self.fps = 0.0
            time.sleep(1.0)

    def _read_stream(self):
        r = requests.get(self.url, stream=True, timeout=(4, 6))
        r.raise_for_status()
        self.connected = True
        self.last_error = ""
        buf = bytearray()
        count, t0 = 0, time.time()
        for chunk in r.iter_content(chunk_size=16384):
            if not chunk:
                continue
            buf += chunk
            while True:
                soi = buf.find(b"\xff\xd8")
                if soi < 0:
                    if len(buf) > 2:
                        del buf[:-2]
                    break
                eoi = buf.find(b"\xff\xd9", soi + 2)
                if eoi < 0:
                    if soi > 0:
                        del buf[:soi]
                    break
                self.add_frame(bytes(buf[soi:eoi + 2]))
                del buf[:eoi + 2]
                count += 1
            now = time.time()
            if now - t0 >= 2:
                self.fps = count / (now - t0)
                count, t0 = 0, now


class DemoCamera(Camera):
    """Fake camera: an orange ball bouncing across a taped court, for testing without hardware."""

    def run(self):
        from PIL import Image, ImageDraw
        self.connected = True
        fps = 12
        n = 0
        while True:
            t = time.time()
            img = Image.new("RGB", (640, 480), (70, 110, 70))
            d = ImageDraw.Draw(img)
            d.polygon([(150, 250), (490, 250), (560, 440), (80, 440)], outline=(245, 245, 245), width=6)
            phase = (t / 4.0 + self.id * 0.37) % 1.0
            x = 20 + phase * 600
            hop = abs(math.sin(math.pi * 3 * phase))          # 3 bounces per pass
            ground = 300 + 140 * phase                         # further down-screen = closer to camera
            r = 14
            y = ground - r - 170 * hop
            d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 120, 20))
            d.text((10, 10), f"DEMO CAM {self.id}  frame {n}", fill=(255, 255, 255))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=80)
            self.add_frame(out.getvalue(), t)
            n += 1
            self.fps = fps
            time.sleep(max(0, 1 / fps - (time.time() - t)))


# ---------------------------------------------------------------- ball tracking (auto line calls)
EVENT_COUNTER = [0]
EVENTS = deque(maxlen=40)          # newest auto-calls from every camera
EVENTS_LOCK = threading.Lock()


class Tracker:
    """Finds the ball by colour, spots bounces, and judges IN/OUT against the taped court."""

    def __init__(self, cam):
        self.cam = cam
        self.court = None              # [[x, y], ...] court corners in image pixels
        self.hsv = None                # ball colour (h, s, v)
        self.size = (0, 0)
        self.dets = deque(maxlen=60)   # (t, x, y, r) - x is None when the ball wasn't found
        self.recent = deque(maxlen=4)  # (t, decoded image) for drawing the call
        self.last_bounce = 0.0
        self.lock = threading.Lock()

    # ---- calibration
    def set_color(self, x, y):
        f = self.cam.latest()
        if not f:
            return None
        img = cv2.imdecode(np.frombuffer(f[1], np.uint8), cv2.IMREAD_COLOR)
        h, w = img.shape[:2]
        x, y = int(min(max(x, 0), w - 1)), int(min(max(y, 0), h - 1))
        patch = img[max(0, y - 3):y + 4, max(0, x - 3):x + 4]
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV).reshape(-1, 3)
        self.hsv = tuple(int(v) for v in np.median(hsv, axis=0))
        return self.hsv

    def _mask(self, hsvimg):
        h, s, v = self.hsv
        dh = 10
        lo_s, lo_v = max(60, s - 70), max(50, v - 90)
        def rng(a, b):
            return cv2.inRange(hsvimg, (a, lo_s, lo_v), (b, 255, 255))
        if h - dh < 0:
            return rng(0, h + dh) | rng(180 + h - dh, 179)
        if h + dh > 179:
            return rng(h - dh, 179) | rng(0, h + dh - 180)
        return rng(h - dh, h + dh)

    def detect(self, img):
        m = self._mask(cv2.cvtColor(img, cv2.COLOR_BGR2HSV))
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        m = cv2.dilate(m, np.ones((3, 3), np.uint8))
        cnts, _ = cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        best, best_score = None, 0
        for c in cnts:
            area = cv2.contourArea(c)
            if area < 10:
                continue
            (x, y), r = cv2.minEnclosingCircle(c)
            roundness = area / (math.pi * r * r + 1e-6)
            if roundness < 0.35:
                continue
            score = area * roundness
            if score > best_score:
                best, best_score = (float(x), float(y), float(r)), score
        return best

    # ---- main loop
    def run(self):
        last = 0
        while True:
            f = self.cam.latest()
            if not f or f[0] == last or self.hsv is None:
                time.sleep(0.02)
                continue
            last = f[0]
            img = cv2.imdecode(np.frombuffer(f[1], np.uint8), cv2.IMREAD_COLOR)
            if img is None:
                continue
            self.size = (img.shape[1], img.shape[0])
            d = self.detect(img)
            with self.lock:
                self.dets.append((f[0],) + (d if d else (None, None, None)))
                self.recent.append((f[0], img))
            if d:
                self.check_bounce()

    def check_bounce(self):
        with self.lock:
            pts = list(self.dets)[-3:]
        if len(pts) < 3 or any(p[1] is None for p in pts):
            return
        (t1, x1, y1, r1), (t2, x2, y2, r2), (t3, x3, y3, r3) = pts
        if t3 - t1 > 1.5:
            return
        need = max(0.35 * r2, 2.0)
        # ball went DOWN the screen, then back UP = it hit the floor at the middle frame
        if not (y2 - y1 > need and y2 - y3 > need):
            return
        if t2 - self.last_bounce < 0.35:
            return
        self.last_bounce = t2
        cx, cy = x2, y2 + 0.8 * r2          # contact point = bottom of the ball
        if self.court and len(self.court) >= 3:
            poly = np.array(self.court, np.float32).reshape(-1, 1, 2)
            dist = cv2.pointPolygonTest(poly, (cx, cy), True)
            verdict = "IN" if dist >= -0.25 * r2 else "OUT"
        else:
            dist, verdict = 0.0, "BOUNCE"
        with self.lock:
            frame = next((im for t, im in self.recent if t == t2), None)
        jpg = self.annotate(frame, cx, cy, x2, y2, r2, verdict) if frame is not None else b""
        with EVENTS_LOCK:
            EVENT_COUNTER[0] += 1
            EVENTS.append({"id": EVENT_COUNTER[0], "cam": self.cam.id, "t": t2,
                           "verdict": verdict, "x": round(cx, 1), "y": round(cy, 1),
                           "margin_px": round(dist, 1), "jpg": jpg})
        print(f"[auto-call] cam {self.cam.id}: {verdict}  (margin {dist:.1f}px)")

    def annotate(self, frame, cx, cy, bx, by, r, verdict):
        img = frame.copy()
        col = (60, 220, 60) if verdict == "IN" else (40, 40, 240) if verdict == "OUT" else (0, 200, 255)
        if self.court:
            pts = np.array(self.court, np.int32).reshape(-1, 1, 2)
            cv2.polylines(img, [pts], True, (0, 255, 255), 1, cv2.LINE_AA)
        cv2.circle(img, (int(bx), int(by)), int(r) + 2, col, 2, cv2.LINE_AA)
        cv2.drawMarker(img, (int(cx), int(cy)), col, cv2.MARKER_CROSS, int(r) + 8, 2)
        # zoomed inset around the contact point
        h, w = img.shape[:2]
        k = int(max(r * 3, 20))
        x0, y0 = int(max(0, cx - k)), int(max(0, cy - k))
        x1, y1 = int(min(w, cx + k)), int(min(h, cy + k))
        crop = img[y0:y1, x0:x1]
        if crop.size:
            side = int(h * 0.45)
            zoom = cv2.resize(crop, (side, side), interpolation=cv2.INTER_NEAREST)
            cv2.rectangle(zoom, (0, 0), (side - 1, side - 1), col, 3)
            img[6:6 + side, w - side - 6:w - 6] = zoom
        cv2.putText(img, verdict, (10, h - 14), cv2.FONT_HERSHEY_DUPLEX, h / 240, (0, 0, 0), 6, cv2.LINE_AA)
        cv2.putText(img, verdict, (10, h - 14), cv2.FONT_HERSHEY_DUPLEX, h / 240, col, 2, cv2.LINE_AA)
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])
        return buf.tobytes() if ok else b""

    def status(self):
        now = time.time()
        with self.lock:
            dets = list(self.dets)
        ball, trail = None, []
        if dets and dets[-1][1] is not None and now - dets[-1][0] < 0.8:
            ball = [round(dets[-1][1], 1), round(dets[-1][2], 1), round(dets[-1][3], 1)]
        for t, x, y, r in dets:
            if now - t < 1.5:
                trail.append([round(x, 1), round(y, 1)] if x is not None else None)
        return {"court": self.court, "color_set": self.hsv is not None, "ball": ball,
                "trail": trail, "w": self.size[0], "h": self.size[1]}


TRACKERS = {}


def save_calibration():
    data = {str(cid): {"court": tr.court, "hsv": tr.hsv} for cid, tr in TRACKERS.items()}
    with open(CALIB_FILE, "w") as fh:
        json.dump(data, fh, indent=1)


def load_calibration():
    if not os.path.exists(CALIB_FILE):
        return
    try:
        data = json.load(open(CALIB_FILE))
    except (OSError, ValueError):
        return
    for cid, tr in TRACKERS.items():
        c = data.get(str(cid))
        if c:
            tr.court = c.get("court")
            tr.hsv = tuple(c["hsv"]) if c.get("hsv") else None


# ---------------------------------------------------------------- web app
app = Flask(__name__)
CAMS = {}
PASSWORD = None   # set with --password; then every page asks for it (any username)


@app.before_request
def require_password():
    if not PASSWORD:
        return None
    auth = request.authorization
    if auth and auth.password == PASSWORD:
        return None
    return Response("Password required", 401, {"WWW-Authenticate": 'Basic realm="Volleyball VAR"'})
REPLAY = {"start": 0, "end": 0, "frames": {}}
REPLAY_LOCK = threading.Lock()


@app.route("/")
def index():
    return Response(PAGE, mimetype="text/html")


@app.route("/api/status")
def status():
    out = []
    for c in CAMS.values():
        with c.lock:
            span = (c.frames[-1][0] - c.frames[0][0]) if len(c.frames) > 1 else 0
        out.append({"id": c.id, "url": c.url, "connected": c.connected,
                    "fps": round(c.fps, 1), "buffer_s": round(span, 1),
                    "error": c.last_error, "offset": c.offset})
    return jsonify(out)


@app.route("/live/<int:cam_id>")
def live(cam_id):
    cam = CAMS.get(cam_id)
    if not cam:
        return "no such camera", 404

    def gen():
        last_ts = 0
        while True:
            with cam.new_frame:
                cam.new_frame.wait(timeout=2)
            f = cam.latest()
            if not f or f[0] == last_ts:
                continue
            last_ts = f[0]
            yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                   + str(len(f[1])).encode() + b"\r\n\r\n" + f[1] + b"\r\n")

    return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")


@app.route("/api/replay", methods=["POST"])
def make_replay():
    secs = float(request.args.get("seconds", DEFAULT_REPLAY_SECONDS))
    end = time.time()
    start = end - secs
    frames = {cid: c.snapshot(start, end) for cid, c in CAMS.items()}
    with REPLAY_LOCK:
        REPLAY.update(start=start, end=end, frames=frames)
    return jsonify({"start": start, "end": end,
                    "cams": {cid: [round(t, 4) for t, _ in fr] for cid, fr in frames.items()}})


@app.route("/api/replay/frame/<int:cam_id>/<int:idx>")
def replay_frame(cam_id, idx):
    with REPLAY_LOCK:
        fr = REPLAY["frames"].get(cam_id, [])
        if not 0 <= idx < len(fr):
            return "out of range", 404
        jpg = fr[idx][1]
    resp = Response(jpg, mimetype="image/jpeg")
    resp.headers["Cache-Control"] = "max-age=600"
    return resp


@app.route("/api/replay/save", methods=["POST"])
def save_replay():
    label = "".join(ch for ch in request.args.get("label", "") if ch.isalnum() or ch in "-_")[:30]
    with REPLAY_LOCK:
        frames = dict(REPLAY["frames"])
    if not any(frames.values()):
        return jsonify({"ok": False, "error": "nothing to save - press REPLAY first"})
    name = datetime.now().strftime("%Y%m%d_%H%M%S") + (f"_{label}" if label else "")
    folder = os.path.join(CLIPS_DIR, name)
    made_videos = []
    for cid, fr in frames.items():
        if not fr:
            continue
        cdir = os.path.join(folder, f"cam{cid}")
        os.makedirs(cdir, exist_ok=True)
        for i, (t, jpg) in enumerate(fr):
            with open(os.path.join(cdir, f"{i:05d}.jpg"), "wb") as fh:
                fh.write(jpg)
        if write_video(fr, os.path.join(folder, f"cam{cid}.mp4")):
            made_videos.append(f"cam{cid}.mp4")
    return jsonify({"ok": True, "folder": folder, "videos": made_videos})


def write_video(frames, path):
    """Optional: needs  pip install opencv-python  - otherwise JPG frames are still saved."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return False
    if len(frames) < 2:
        return False
    fps = max(1.0, (len(frames) - 1) / (frames[-1][0] - frames[0][0]))
    first = cv2.imdecode(np.frombuffer(frames[0][1], np.uint8), cv2.IMREAD_COLOR)
    h, w = first.shape[:2]
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (w, h))
    for _, jpg in frames:
        img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            vw.write(img if img.shape[:2] == (h, w) else cv2.resize(img, (w, h)))
    vw.release()
    return True


@app.route("/api/offset/<int:cam_id>", methods=["POST"])
def set_offset(cam_id):
    cam = CAMS.get(cam_id)
    if cam:
        cam.offset = float(request.args.get("value", 0))
    return jsonify({"ok": bool(cam)})


@app.route("/api/track/<int:cam_id>")
def track(cam_id):
    tr = TRACKERS.get(cam_id)
    if not tr:
        return jsonify({"enabled": False})
    st = tr.status()
    st["enabled"] = True
    return jsonify(st)


@app.route("/api/court/<int:cam_id>", methods=["POST"])
def set_court(cam_id):
    tr = TRACKERS.get(cam_id)
    if not tr:
        return jsonify({"ok": False, "error": "ball tracking needs: pip install opencv-python numpy"})
    pts = (request.get_json(silent=True) or {}).get("points") or None
    tr.court = [[float(x), float(y)] for x, y in pts] if pts else None
    save_calibration()
    return jsonify({"ok": True, "court": tr.court})


@app.route("/api/ballcolor/<int:cam_id>", methods=["POST"])
def set_ball_color(cam_id):
    tr = TRACKERS.get(cam_id)
    if not tr:
        return jsonify({"ok": False, "error": "ball tracking needs: pip install opencv-python numpy"})
    hsv = tr.set_color(float(request.args.get("x", 0)), float(request.args.get("y", 0)))
    save_calibration()
    return jsonify({"ok": hsv is not None, "hsv": hsv})


@app.route("/api/events")
def events():
    with EVENTS_LOCK:
        evs = [{k: v for k, v in e.items() if k != "jpg"} for e in EVENTS]
    return jsonify(evs[-20:])


@app.route("/api/event/<int:ev_id>.jpg")
def event_jpg(ev_id):
    with EVENTS_LOCK:
        e = next((e for e in EVENTS if e["id"] == ev_id), None)
    if not e or not e["jpg"]:
        return "not found", 404
    return Response(e["jpg"], mimetype="image/jpeg")


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


# ---------------------------------------------------------------- page
PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Volleyball VAR</title>
<style>
*{box-sizing:border-box}
body{margin:0;background:#0b0d12;color:#e8e8ee;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;user-select:none}
header{display:flex;align-items:center;gap:10px;padding:8px 12px;background:#141821;flex-wrap:wrap}
h1{font-size:18px;margin:0 8px 0 0;letter-spacing:.5px}
#mode{font-weight:700;padding:4px 10px;border-radius:6px;background:#1e7b34}
#mode.replay{background:#b3261e;animation:pulse 1s infinite}
@keyframes pulse{50%{opacity:.6}}
button{background:#2a3142;color:#fff;border:0;border-radius:8px;padding:10px 14px;font-size:15px;cursor:pointer}
button:hover{background:#39425a}
button.big{background:#d32f2f;font-weight:800;font-size:17px;padding:12px 20px}
button.on{background:#3f6fd8}
select{background:#2a3142;color:#fff;border:0;border-radius:8px;padding:9px}
#grid{display:grid;gap:6px;padding:6px;grid-template-columns:repeat(auto-fit,minmax(320px,1fr))}
#grid.focus{grid-template-columns:1fr}
.tile{position:relative;background:#000;border-radius:8px;overflow:hidden;aspect-ratio:4/3}
#grid.focus .tile{display:none}
#grid.focus .tile.sel{display:block;aspect-ratio:auto;height:calc(100vh - 190px)}
.tile img{width:100%;height:100%;object-fit:contain;transform-origin:center;transition:transform .15s}
.tag{position:absolute;left:8px;top:8px;background:#000a;padding:3px 8px;border-radius:6px;font-size:13px}
.tag .dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:#e33;margin-right:5px}
.tag .dot.ok{background:#3c3}
#controls{display:none;padding:8px 12px;background:#141821;gap:8px;align-items:center;flex-wrap:wrap}
#controls.show{display:flex}
#scrub{flex:1;min-width:200px;height:28px}
#clock{font-variant-numeric:tabular-nums;min-width:90px}
#verdict{position:fixed;inset:0;display:none;align-items:center;justify-content:center;pointer-events:none;z-index:9}
#verdict span{font-size:min(22vw,220px);font-weight:900;padding:10px 60px;border-radius:24px;background:#000c;letter-spacing:6px}
#toast{position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:#222b;padding:10px 16px;border-radius:8px;display:none}
.vbtn{font-weight:800}
.help{opacity:.55;font-size:12px}
.ov{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
.tile.setup{outline:3px dashed #ffd23f;cursor:crosshair}
#setupBar{display:none;padding:8px 12px;background:#3a3010;color:#ffe9a8;gap:10px;align-items:center}
#setupBar.show{display:flex}
#hawk{position:fixed;inset:0;display:none;align-items:center;justify-content:center;background:#000b;z-index:10;flex-direction:column;gap:12px}
#hawk img{max-width:92vw;max-height:72vh;border-radius:10px;border:4px solid #fff}
#hawk .v{font-size:min(14vw,120px);font-weight:900;letter-spacing:6px}
#lastCall{font-weight:700;opacity:.9}
</style></head><body>
<header>
  <h1>🏐 VOLLEYBALL VAR</h1>
  <span id="mode">LIVE</span>
  <button class="big" onclick="startReplay()">⏪ REPLAY (R)</button>
  <select id="secs" title="How many seconds to grab">
    <option value="6">last 6s</option><option value="12" selected>last 12s</option>
    <option value="20">last 20s</option><option value="40">last 40s</option></select>
  <button onclick="goLive()">● LIVE (Esc)</button>
  <button id="focusBtn" onclick="toggleFocus()">⛶ Focus (F)</button>
  <button onclick="beginSetup('court')">🎯 Set court</button>
  <button onclick="beginSetup('ball')">🎨 Pick ball</button>
  <button id="autoBtn" class="on" onclick="toggleAuto()">🤖 Auto-call ON</button>
  <span id="lastCall"></span>
  <span style="flex:1"></span>
  <button class="vbtn" style="background:#1e7b34" onclick="verdict('IN')">IN</button>
  <button class="vbtn" style="background:#b3261e" onclick="verdict('OUT')">OUT</button>
  <button class="vbtn" style="background:#8a5a00" onclick="verdict('TOUCH')">TOUCH</button>
  <button class="vbtn" style="background:#5a3c99" onclick="verdict('NET')">NET</button>
  <button class="vbtn" onclick="verdict('')">✕</button>
</header>
<div id="setupBar"><span id="setupMsg"></span><span style="flex:1"></span>
  <button onclick="undoPoint()">↶ Undo point</button><button onclick="clearCourt()">Clear court</button><button onclick="endSetup()">Cancel</button></div>
<div id="controls">
  <button onclick="playPause()" id="playBtn">▶ Play</button>
  <button onclick="step(-1)">◀ Frame</button>
  <button onclick="step(1)">Frame ▶</button>
  <span>Speed</span>
  <button class="spd" data-s="0.1" onclick="setSpeed(0.1)">0.1×</button>
  <button class="spd" data-s="0.25" onclick="setSpeed(0.25)">¼×</button>
  <button class="spd on" data-s="0.5" onclick="setSpeed(0.5)">½×</button>
  <button class="spd" data-s="1" onclick="setSpeed(1)">1×</button>
  <input type="range" id="scrub" min="0" max="1000" value="1000" step="1">
  <span id="clock">0.00s</span>
  <button onclick="saveClip()">💾 Save (S)</button>
  <span class="help">Double-click picture = zoom · ←/→ step · Space play</span>
</div>
<div id="grid"></div>
<div id="verdict"><span id="vtext"></span></div>
<div id="toast"></div>
<div id="hawk" onclick="hideHawk()"><div class="v" id="hawkV"></div><img id="hawkImg">
  <div><button onclick="event.stopPropagation();replayEvent()">⏪ Replay it</button> <button onclick="hideHawk()">Close</button></div></div>
<script>
let cams=[], mode='live', rep=null, cache={}, t=0, playing=false, speed=0.5, sel=null, raf=null, lastTick=0;
const grid=document.getElementById('grid'), scrub=document.getElementById('scrub');

async function loadCams(){
  cams=await (await fetch('/api/status')).json();
  grid.innerHTML='';
  cams.forEach(c=>{
    const d=document.createElement('div'); d.className='tile'; d.id='tile'+c.id;
    d.innerHTML=`<img id="img${c.id}" src="/live/${c.id}"><canvas class="ov" id="ov${c.id}"></canvas><div class="tag"><span class="dot" id="dot${c.id}"></span>CAM ${c.id} <span id="fps${c.id}"></span></div>`;
    d.onclick=(e)=>{ if(setup) setupClick(c.id,e); else selectCam(c.id); };
    d.querySelector('img').ondblclick=zoom;
    grid.appendChild(d);
  });
  if(cams.length) selectCam(cams[0].id);
  if(cams.length===1) grid.classList.add('focus');
}
function selectCam(id){sel=id;document.querySelectorAll('.tile').forEach(e=>e.classList.toggle('sel',e.id==='tile'+id));}
function toggleFocus(){grid.classList.toggle('focus');document.getElementById('focusBtn').classList.toggle('on');}
function zoom(e){
  const img=e.target, r=img.getBoundingClientRect();
  if(img.dataset.z){img.style.transform='';delete img.dataset.z;return;}
  const ox=((e.clientX-r.left)/r.width*100), oy=((e.clientY-r.top)/r.height*100);
  img.style.transformOrigin=`${ox}% ${oy}%`; img.style.transform='scale(3)'; img.dataset.z=1;
}
async function poll(){
  try{
    const s=await (await fetch('/api/status')).json();
    s.forEach(c=>{const d=document.getElementById('dot'+c.id),f=document.getElementById('fps'+c.id);
      if(d){d.classList.toggle('ok',c.connected);f.textContent=c.connected?`· ${c.fps} fps`:'· offline';}});
  }catch(e){}
}
async function startReplay(secsOverride, focusT){
  const secs=secsOverride||document.getElementById('secs').value;
  rep=await (await fetch('/api/replay?seconds='+secs,{method:'POST'})).json();
  mode='replay'; cache={};
  document.getElementById('mode').textContent='REPLAY'; document.getElementById('mode').classList.add('replay');
  document.getElementById('controls').classList.add('show');
  for(const id in rep.cams){
    cache[id]=rep.cams[id].map((ts,i)=>{const im=new Image(); im.src=`/api/replay/frame/${id}/${i}?k=${rep.end}`; return im;});
    const img=document.getElementById('img'+id); if(img) img.src='';
  }
  t=focusT?Math.min(rep.end,Math.max(rep.start,focusT)):Math.max(rep.start, rep.end-3); // start 3s before the button press
  playing=false; setSpeed(speed); draw(); toast('Replay ready – scrub or press Space');
}
function goLive(){
  mode='live'; playing=false; rep=null;
  document.getElementById('mode').textContent='LIVE'; document.getElementById('mode').classList.remove('replay');
  document.getElementById('controls').classList.remove('show');
  cams.forEach(c=>{const img=document.getElementById('img'+c.id); img.src='/live/'+c.id+'?'+Date.now();});
}
function nearest(arr,x){let lo=0,hi=arr.length-1;if(hi<0)return -1;
  while(lo<hi){const m=(lo+hi)>>1; if(arr[m]<x) lo=m+1; else hi=m;}
  if(lo>0 && Math.abs(arr[lo-1]-x)<Math.abs(arr[lo]-x)) lo--; return lo;}
function draw(){
  if(!rep) return;
  for(const id in rep.cams){
    const i=nearest(rep.cams[id],t), img=document.getElementById('img'+id);
    if(i>=0 && img && cache[id][i]) { if(img.src!==cache[id][i].src) img.src=cache[id][i].src; }
  }
  const span=rep.end-rep.start||1;
  scrub.value=Math.round((t-rep.start)/span*1000);
  document.getElementById('clock').textContent=(t-rep.end).toFixed(2)+'s';
}
function tick(now){
  if(!playing){raf=null;return;}
  const dt=(now-lastTick)/1000; lastTick=now;
  t+=dt*speed; if(t>=rep.end){t=rep.end;playing=false;updPlay();}
  draw(); raf=requestAnimationFrame(tick);
}
function playPause(){ if(mode!=='replay')return; playing=!playing; if(playing&&t>=rep.end-0.01) t=rep.start;
  updPlay(); if(playing){lastTick=performance.now(); raf=requestAnimationFrame(tick);} }
function updPlay(){document.getElementById('playBtn').textContent=playing?'⏸ Pause':'▶ Play';}
function setSpeed(s){speed=s;document.querySelectorAll('.spd').forEach(b=>b.classList.toggle('on',+b.dataset.s===s));}
function step(dir){
  if(mode!=='replay')return; playing=false; updPlay();
  const id=sel in rep.cams?sel:Object.keys(rep.cams)[0], arr=rep.cams[id]; if(!arr||!arr.length)return;
  let i=nearest(arr,t)+dir; i=Math.max(0,Math.min(arr.length-1,i)); t=arr[i]; draw();
}
scrub.oninput=()=>{ if(!rep)return; playing=false; updPlay(); t=rep.start+(rep.end-rep.start)*scrub.value/1000; draw(); };
async function saveClip(){
  if(mode!=='replay'){toast('Press REPLAY first');return;}
  const r=await (await fetch('/api/replay/save',{method:'POST'})).json();
  toast(r.ok?('Saved: '+r.folder):r.error, 5000);
}
let vtimer=null;
function verdict(txt){
  const v=document.getElementById('verdict'), s=document.getElementById('vtext');
  clearTimeout(vtimer);
  if(!txt){v.style.display='none';return;}
  s.textContent=txt; s.style.color={IN:'#4cff7a',OUT:'#ff5252',TOUCH:'#ffc14d',NET:'#c9a6ff'}[txt]||'#fff';
  v.style.display='flex'; vtimer=setTimeout(()=>v.style.display='none',5000);
}
function toast(m,ms=2500){const e=document.getElementById('toast');e.textContent=m;e.style.display='block';setTimeout(()=>e.style.display='none',ms);}
document.onkeydown=e=>{
  const k=e.key.toLowerCase();
  if(k==='r') startReplay();
  else if(k==='escape'){ if(setup) endSetup(); else if(document.getElementById('hawk').style.display==='flex') hideHawk(); else goLive(); }
  else if(k==='l') goLive();
  else if(k===' '){e.preventDefault();playPause();}
  else if(k==='arrowleft') step(-1);
  else if(k==='arrowright') step(1);
  else if(k==='s') saveClip();
  else if(k==='f') toggleFocus();
  else if(k>='1'&&k<='4') setSpeed([0.1,0.25,0.5,1][+k-1]);
};
// ---------- ball tracking overlay, court setup, auto calls
let setup=null, setupPts=[], track={}, autoOn=true, lastEv=0, hawkEv=null;
function imgRect(id){ // where the camera picture actually sits inside the tile (object-fit: contain)
  const tile=document.getElementById('tile'+id), tr=track[id]||{};
  const W=tile.clientWidth, H=tile.clientHeight, w=tr.w||640, h=tr.h||480;
  const sc=Math.min(W/w,H/h); return {sc, ox:(W-w*sc)/2, oy:(H-h*sc)/2, W, H};
}
function beginSetup(kind){
  if(mode!=='live') goLive();
  if(sel==null){toast('No camera');return;}
  setup=kind; setupPts=kind==='court'?[]:setupPts;
  document.querySelectorAll('.tile').forEach(e=>e.classList.toggle('setup',e.id==='tile'+sel));
  document.getElementById('setupBar').classList.add('show');
  document.getElementById('setupMsg').textContent = kind==='court'
    ? `CAM ${sel}: click the 4 OUTER corners of your taped court, going around in order (0/4)`
    : `CAM ${sel}: hold the ball still in view and click on it`;
}
function endSetup(){ setup=null; document.getElementById('setupBar').classList.remove('show');
  document.querySelectorAll('.tile').forEach(e=>e.classList.remove('setup')); }
async function setupClick(id,e){
  if(id!==sel){selectCam(id); beginSetup(setup); return;}
  const tile=document.getElementById('tile'+id), b=tile.getBoundingClientRect(), r=imgRect(id);
  const x=(e.clientX-b.left-r.ox)/r.sc, y=(e.clientY-b.top-r.oy)/r.sc;
  if(setup==='ball'){
    const res=await (await fetch(`/api/ballcolor/${id}?x=${x}&y=${y}`,{method:'POST'})).json();
    toast(res.ok?'Ball colour saved – move the ball, a circle should follow it':(res.error||'Could not read colour'),4000);
    endSetup(); return;
  }
  setupPts.push([x,y]);
  document.getElementById('setupMsg').textContent=`CAM ${sel}: click the 4 OUTER corners of your taped court, going around in order (${setupPts.length}/4)`;
  if(setupPts.length>=4){
    const res=await (await fetch(`/api/court/${id}`,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({points:setupPts})})).json();
    toast(res.ok?'Court saved ✔':(res.error||'Error'),4000); endSetup();
  }
}
function undoPoint(){ setupPts.pop(); if(setup) beginSetup('court'); }
async function clearCourt(){ await fetch(`/api/court/${sel}`,{method:'POST',headers:{'Content-Type':'application/json'},body:'{"points":null}'}); setupPts=[]; toast('Court cleared'); }
function toggleAuto(){ autoOn=!autoOn; const b=document.getElementById('autoBtn');
  b.classList.toggle('on',autoOn); b.textContent=autoOn?'🤖 Auto-call ON':'🤖 Auto-call OFF'; }
function drawOverlay(id){
  const cv=document.getElementById('ov'+id); if(!cv) return;
  const img=document.getElementById('img'+id), r=imgRect(id), tr=track[id]||{};
  cv.width=r.W; cv.height=r.H; const g=cv.getContext('2d'); g.clearRect(0,0,r.W,r.H);
  if(img.dataset.z) return;  // zoomed – skip overlay
  const P=p=>[r.ox+p[0]*r.sc, r.oy+p[1]*r.sc];
  const court=(setup==='court'&&id===sel)?setupPts:tr.court;
  if(court&&court.length){
    g.strokeStyle='#ffd23f'; g.lineWidth=2; g.setLineDash(setup?[6,4]:[]); g.beginPath();
    court.forEach((p,i)=>{const [a,b]=P(p); i?g.lineTo(a,b):g.moveTo(a,b);});
    if(court.length>2) g.closePath(); g.stroke(); g.setLineDash([]);
    court.forEach(p=>{const [a,b]=P(p); g.fillStyle='#ffd23f'; g.beginPath(); g.arc(a,b,4,0,7); g.fill();});
  }
  if(mode==='live'&&tr.trail&&tr.trail.length>1){
    g.strokeStyle='rgba(0,200,255,.7)'; g.lineWidth=2; g.beginPath();
    let pen=false; tr.trail.forEach(p=>{ if(!p){pen=false;return;} const [a,b]=P(p); pen?g.lineTo(a,b):g.moveTo(a,b); pen=true; }); g.stroke();
  }
  if(mode==='live'&&tr.ball){ const [a,b]=P(tr.ball); g.strokeStyle='#00e5ff'; g.lineWidth=3;
    g.beginPath(); g.arc(a,b,Math.max(6,tr.ball[2]*r.sc+3),0,7); g.stroke(); }
}
async function trackPoll(){
  for(const c of cams){
    try{ const t=await (await fetch('/api/track/'+c.id)).json(); if(t.enabled) track[c.id]=t; }catch(e){}
    drawOverlay(c.id);
  }
}
async function eventPoll(){
  try{
    const evs=await (await fetch('/api/events')).json(); if(!evs.length) return;
    const ev=evs[evs.length-1]; if(ev.id<=lastEv) return;
    const first=lastEv===0; lastEv=ev.id; if(first) return;   // don't pop up old calls on page load
    document.getElementById('lastCall').textContent=`Last call: ${ev.verdict} (cam ${ev.cam})`;
    if(autoOn && mode==='live' && !setup) showHawk(ev);
  }catch(e){}
}
function showHawk(ev){
  hawkEv=ev; const v=document.getElementById('hawkV');
  v.textContent=ev.verdict; v.style.color={IN:'#4cff7a',OUT:'#ff5252'}[ev.verdict]||'#ffd23f';
  document.getElementById('hawkImg').src=`/api/event/${ev.id}.jpg`;
  document.getElementById('hawk').style.display='flex';
  clearTimeout(window.hawkT); window.hawkT=setTimeout(hideHawk,7000);
}
function hideHawk(){ document.getElementById('hawk').style.display='none'; }
function replayEvent(){ hideHawk(); if(hawkEv) startReplay(8, hawkEv.t-1.0); }
loadCams(); poll(); setInterval(poll,2000); setInterval(trackPoll,200); setInterval(eventPoll,400);
</script></body></html>"""


# ---------------------------------------------------------------- main
def main():
    global BUFFER_SECONDS
    ap = argparse.ArgumentParser(description="Volleyball VAR replay app")
    ap.add_argument("--cam", action="append", default=[], metavar="URL",
                    help="camera stream URL, e.g. http://192.168.1.50:81/stream (repeat for more cameras)")
    ap.add_argument("--demo", type=int, default=0, metavar="N", help="add N fake cameras for testing")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--buffer", type=int, default=BUFFER_SECONDS, help="seconds of history to keep")
    ap.add_argument("--password", default=None, help="ask viewers for this password (use it when sharing online)")
    args = ap.parse_args()
    BUFFER_SECONDS = args.buffer
    global PASSWORD
    PASSWORD = args.password

    if not args.cam and not args.demo:
        ap.error("give at least one --cam URL (or --demo 2 to test without cameras)")

    n = 0
    for url in args.cam:
        n += 1
        if not url.startswith("http"):
            url = f"http://{url}:81/stream"     # allow just an IP address
        CAMS[n] = Camera(n, url)
    for _ in range(args.demo):
        n += 1
        CAMS[n] = DemoCamera(n, "demo")
    for c in CAMS.values():
        threading.Thread(target=c.run, daemon=True).start()
    if cv2 is not None:
        for cid, c in CAMS.items():
            TRACKERS[cid] = Tracker(c)
        load_calibration()
        for tr in TRACKERS.values():
            threading.Thread(target=tr.run, daemon=True).start()
    else:
        print("NOTE: auto line calls are off - run:  pip install opencv-python numpy")

    print("=" * 56)
    print(f" Volleyball VAR running with {len(CAMS)} camera(s)")
    print(f"   On this laptop : http://localhost:{args.port}")
    print(f"   Phone / tablet : http://{lan_ip()}:{args.port}")
    print(f"   Clips saved to : {CLIPS_DIR}")
    print(f"   Password       : {'ON' if PASSWORD else 'off (anyone with the link can open it)'}")
    print("=" * 56)
    app.run(host="0.0.0.0", port=args.port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
