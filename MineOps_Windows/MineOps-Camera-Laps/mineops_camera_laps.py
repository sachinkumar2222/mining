"""Count loaded yellow model trucks using one rectangular crossing per level."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mineops_urls as net
import argparse
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from queue import Queue, Full, Empty
from pathlib import Path

import cv2
import numpy as np
import requests

LEVELS = ("1", "2", "3")
DEFAULT_LOAD_THRESHOLD = 10.0

# Match the locally verified v3 detector when SciPy is available.
# OpenCV implements the same morphology, components and convex hull if not.
try:
    from scipy import ndimage as nd
    from scipy.spatial import ConvexHull, QhullError
except ImportError:
    nd = None


def load_threshold(value):
    if type(value) not in (int, float) or not 1 <= value <= 90:
        raise ValueError("Load threshold must be between 1 and 90 percent.")
    return float(value)


def components(mask, morphology):
    if nd is not None:
        mask = getattr(nd, "binary_" + morphology)(mask, iterations=1)
        labels, _ = nd.label(mask)
        return labels, nd.find_objects(labels)
    kernel = np.array([[0,1,0],[1,1,1],[0,1,0]], dtype=np.uint8)
    # Explicit zero padding matches scipy.ndimage's border convention.
    image = mask.astype(np.uint8)
    def erode(a):
        return cv2.erode(a, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0)
    def dilate(a):
        return cv2.dilate(a, kernel, borderType=cv2.BORDER_CONSTANT, borderValue=0)
    image = erode(dilate(image)) if morphology == "closing" else dilate(erode(image))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(image, connectivity=4)
    return labels, [(slice(y,y+h),slice(x,x+w)) for x,y,w,h,_ in stats[1:]]


def hull_equations(body):
    pts = np.column_stack(np.nonzero(body))
    if nd is not None:
        try:
            return ConvexHull(pts).equations
        except QhullError:
            return []
    # Use (row, column) throughout, including the normalized hull equations.
    polygon = cv2.convexHull(pts.astype(np.int32)).reshape(-1,2).astype(float)
    if len(polygon) < 3:
        return []
    center = polygon.mean(axis=0)
    equations = []
    for a,b in zip(polygon, np.roll(polygon,-1,axis=0)):
        edge = b-a
        norm = np.linalg.norm(edge)
        if norm == 0:
            continue
        normal = np.array([edge[1],-edge[0]])/norm
        offset = -normal @ a
        if normal @ center + offset > 0:
            normal, offset = -normal, -offset
        equations.append((*normal,offset))
    return equations


class FinishGate:
    """Require a clear view before accepting a stable truck detection."""

    def __init__(self, confirm=0.12, clear=0.25):
        self.confirm = confirm
        self.clear = clear
        self.reset()

    def reset(self):
        self.armed = False
        self.present = None
        self.since = None

    def update(self, present, now):
        if present != self.present:
            self.present, self.since = present, now
        elapsed = now - self.since
        if not present and elapsed >= self.clear:
            self.armed = True
        if present and self.armed and elapsed >= self.confirm:
            self.armed = False
            return True
        return False


class LapStore:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts = dict.fromkeys(LEVELS, 0)
        self.states = {}

    def snapshot(self):
        with self.lock:
            return self.counts.copy()

    def state_snapshot(self):
        with self.lock:
            return {k: v.copy() for k, v in self.states.items()}

    def classify(self, level, state):
        with self.lock:
            self.states[level] = {"state": state, "at": datetime.now(timezone.utc).isoformat()}

    def save(self, updated):
        self.counts = updated

    def reset(self):
        with self.lock:
            self.counts = dict.fromkeys(LEVELS, 0)
            self.states = {}
            return self.counts.copy()

    def merge(self, totals):
        with self.lock:
            updated = {key: max(self.counts[key], totals[key]) for key in LEVELS}
            if updated != self.counts:
                self.save(updated)

    def count_lap(self, level):
        with self.lock:
            if self.counts[level] == 0xFFFFFFFF:
                return
            updated = self.counts.copy()
            updated[level] += 1
            self.save(updated)
            print(f"Level {level}: {updated[level]} laps", flush=True)


_rtsp_attempt = 0


class FFmpegCapture:
    """Read RTSP frames via ffmpeg image2pipe (mjpeg) with OpenCV-compatible interface."""

    def __init__(self, url, transport="tcp"):
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error"]
        if transport in ("tcp", "udp"):
            cmd += ["-rtsp_transport", transport, "-timeout", "6000000"]
        cmd += ["-i", url, "-an", "-sn", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "-fps_mode", "passthrough", "pipe:1"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.buf = bytearray()

    def isOpened(self):
        return self.proc is not None and self.proc.poll() is None

    def read(self):
        if not self.isOpened():
            return False, None
        while self.isOpened():
            start = self.buf.find(b"\xff\xd8")
            if start != -1:
                end = self.buf.find(b"\xff\xd9", start + 2)
                if end != -1:
                    jpg = bytes(self.buf[start:end + 2])
                    del self.buf[:end + 2]
                    frame = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                    if frame is not None:
                        return True, frame
                    continue
                if start > 0:
                    del self.buf[:start]
            elif len(self.buf) > 262144:
                self.buf.clear()
            chunk = self.proc.stdout.read(32768)
            if not chunk:
                return False, None
            self.buf.extend(chunk)
        return False, None

    def release(self):
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()
            self.proc = None


def open_camera(url):
    if shutil.which("ffmpeg") and str(url).lower().startswith(("rtsp://", "rtsps://")):
        return FFmpegCapture(url, "tcp")
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    return cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 10000,
        cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000,
    ])


def finish_roi(frame, spec):
    x, y, w, h = spec["roi"]
    height, width = frame.shape[:2]
    if [width, height] != spec["size"]:
        raise ValueError("Stream resolution changed. Run calibration again.")
    return frame[y:y+h, x:x+w]


def marker_area(frame, spec):
    hsv = cv2.cvtColor(finish_roi(frame, spec), cv2.COLOR_BGR2HSV)
    hue = hsv[:, :, 0].astype(np.int16)
    distance = np.abs(hue - spec["hue"])
    hue_match = np.minimum(distance, 180 - distance) <= spec["hue_tolerance"]
    mask = (hue_match & (hsv[:, :, 1] >= spec["min_saturation"])
            & (hsv[:, :, 2] >= spec["min_value"])).astype(np.uint8)
    _, _, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    return int(stats[1:, cv2.CC_STAT_AREA].max()) if len(stats) > 1 else 0


def keyboard_roi(title, frame):
    height, width = frame.shape[:2]
    scale = min(1.0, 900 / width, 480 / height)
    view_width = max(1, round(width * scale))
    view_height = max(1, round(height * scale))
    view = cv2.resize(frame, (view_width, view_height), interpolation=cv2.INTER_AREA)

    w, h = max(1, view_width // 4), max(1, view_height // 4)
    x, y = (view_width - w) // 2, (view_height - h) // 2
    while True:
        preview = view.copy()
        cv2.rectangle(preview, (x, y), (x+w-1, y+h-1), (0, 255, 0), 2)
        cv2.imshow(title, preview)
        key = cv2.waitKey(0) & 0xFF
        if key in (10, 13):
            left = round(x * width / view_width)
            top = round(y * height / view_height)
            right = round((x+w) * width / view_width)
            bottom = round((y+h) * height / view_height)
            return left, top, right-left, bottom-top
        if key == 27:
            return 0, 0, 0, 0

        move = {ord("a"): (-5, 0), ord("d"): (5, 0),
                ord("w"): (0, -5), ord("s"): (0, 5)}
        dx, dy = move.get(key, (0, 0))
        x, y = x + dx, y + dy
        if key in (ord("-"), ord("+"), ord("=")):
            factor = 0.85 if key == ord("-") else 1.18
            new_w = min(view_width, max(4, round(w * factor)))
            new_h = min(view_height, max(4, round(h * factor)))
            x, y = x + (w-new_w)//2, y + (h-new_h)//2
            w, h = new_w, new_h
        x = min(max(0, x), view_width-w)
        y = min(max(0, y), view_height-h)


def calibrate(config, path):
    for level in LEVELS:
        spec = config["levels"][level]
        cap = open_camera(spec["rtsp"])
        try:
            ok, frame = cap.read()
            if not ok:
                raise RuntimeError(f"Level {level}: no RTSP frame.")
        finally:
            cap.release()
        title = f"Level {level}"
        print(f"{title}: Select a narrow finish zone. Press Enter.", flush=True)
        roi = list(map(int, keyboard_roi(title, frame)))
        if min(roi[2:]) <= 0:
            raise RuntimeError("Finish zone selection cancelled.")
        print(f"{title}: Select a small patch of the truck's distinct color. Press Enter.", flush=True)
        x, y, w, h = map(int, keyboard_roi(title, frame))
        cv2.destroyWindow(title)
        if min(w, h) <= 0:
            raise RuntimeError("Truck color selection cancelled.")
        hsv = cv2.cvtColor(frame[y:y+h, x:x+w], cv2.COLOR_BGR2HSV)
        saturated = hsv[(hsv[:, :, 1] >= 75) & (hsv[:, :, 2] >= 55)]
        if len(saturated) == 0:
            raise RuntimeError("Choose a saturated color patch, such as bright tape.")
        hues = saturated[:, 0].astype(int)
        dominant = int(np.bincount(hues, minlength=180).argmax())
        spec.update(roi=roi, size=[frame.shape[1], frame.shape[0]], hue=dominant)
    path.write_text(json.dumps(config, indent=2) + "\n")


def bed_feature(frame, roi):
    x, y, w, h = map(int, roi)
    if min(w, h) < 4 or x < 0 or y < 0 or x+w > frame.shape[1] or y+h > frame.shape[0]:
        raise ValueError("Invalid truck bed ROI")
    crop = frame[y:y+h, x:x+w]
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    color = cv2.calcHist([hsv], [0, 1], None, [18, 8], [0, 180, 0, 256]).flatten()
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    gradient = cv2.convertScaleAbs(cv2.Laplacian(gray, cv2.CV_32F))
    texture = cv2.calcHist([gradient], [0], None, [16], [0, 256]).flatten()
    color /= max(float(color.sum()), 1)
    texture /= max(float(texture.sum()), 1)
    return np.concatenate((color * .7, texture * .3)).astype("float32")


def classify_bed(frame, spec):
    if not spec or not all(k in spec for k in ("roi", "empty", "loaded", "size")):
        return "UNKNOWN"
    if spec["size"] != [frame.shape[1], frame.shape[0]]:
        return "UNKNOWN"
    feature = bed_feature(frame, spec["roi"])
    distances = [cv2.compareHist(feature, np.asarray(spec[k], dtype="float32"), cv2.HISTCMP_BHATTACHARYYA)
                 for k in ("empty", "loaded")]
    if min(distances) > spec.get("max_distance", .65) or abs(distances[0]-distances[1]) < spec.get("margin", .08):
        return "UNKNOWN"
    return "EMPTY" if distances[0] < distances[1] else "LOADED"


def capture_frame(url):
    cap = open_camera(url)
    try:
        ok, frame = cap.read()
        if not ok:
            raise RuntimeError("Cannot read truck camera")
        return frame
    finally:
        cap.release()


def select_region(title, frame):
    roi = tuple(map(int, cv2.selectROI(title, frame, showCrosshair=True, fromCenter=False)))
    cv2.destroyWindow(title)
    if min(roi[2:]) < 4:
        raise RuntimeError("Selection cancelled")
    return roi


def calibrate_load(config, path, dump=False):
    targets = ["dump"] if dump else list(LEVELS)
    for level in targets:
        base = config if dump else config["levels"][level]
        url = config.get("rtsp") or base["rtsp"]
        input(f"Position an EMPTY truck at {'the dump zone' if dump else 'Level '+level+' crossing'}. Press Enter to capture: ")
        empty = capture_frame(url)
        if dump:
            marker = select_region("Select truck cab color", empty)
            x, y, w, h = marker
            hsv = cv2.cvtColor(empty[y:y+h, x:x+w], cv2.COLOR_BGR2HSV)
            hues = hsv[:, :, 0][(hsv[:, :, 1] >= 80) & (hsv[:, :, 2] >= 60)]
            if not len(hues):
                raise RuntimeError("Choose a saturated cab color")
            marker_spec = {"roi": list(marker), "size": [empty.shape[1], empty.shape[0]],
                           "hue": int(np.bincount(hues, minlength=180).argmax()),
                           "hue_tolerance": 12, "min_saturation": 80, "min_value": 60, "min_area": 30}
        roi = select_region("Select truck bed interior", empty)
        ef = bed_feature(empty, roi)
        input("Position a LOADED truck at the SAME location. Press Enter to capture: ")
        loaded = capture_frame(url)
        if loaded.shape[:2] != empty.shape[:2]:
            raise RuntimeError("Camera resolution changed")
        lf = bed_feature(loaded, roi)
        distance = cv2.compareHist(ef, lf, cv2.HISTCMP_BHATTACHARYYA)
        print(f"Empty/loaded sample distance: {distance:.3f}", flush=True)
        if distance < .12:
            raise RuntimeError("Samples look too similar. Select a clearer bed area and repeat.")
        spec = {"roi": list(roi), "size": [empty.shape[1], empty.shape[0]],
                "empty": ef.tolist(), "loaded": lf.tolist(), "margin": .08, "max_distance": .65}
        if dump:
            config["dump_zone"] = {"enabled": True, "marker": marker_spec, "bed": spec}
        else:
            base["bed"] = spec
    path.write_text(json.dumps(config, indent=2) + "\n")
    print("Saved calibration to", path, flush=True)


class PassClassifier:
    def __init__(self, clear=.25, confirm=.15):
        self.clear, self.confirm = clear, confirm
        self.reset()

    def reset(self):
        self.armed = False
        self.present = False
        self.last_clear = None
        self.candidate = None
        self.since = None

    def update(self, present, state, now):
        if not present:
            if self.present or self.last_clear is None:
                self.last_clear = now
            self.present = False
            self.candidate = None
            self.since = None
            if now - self.last_clear >= self.clear:
                self.armed = True
            return None
        self.present = True
        self.last_clear = None
        if state == "UNKNOWN":
            self.candidate = None
            self.since = None
            return None
        if state != self.candidate:
            self.candidate, self.since = state, now
        if self.armed and now - self.since >= self.confirm:
            self.armed = False
            return state
        return None


class DumpGate:
    def __init__(self):
        self.reset()

    def reset(self):
        self.loaded = False
        self.fired = False
        self.candidate = None
        self.since = 0
        self.clear_since = None

    def update(self, present, state, now):
        if not present:
            if self.clear_since is None:
                self.clear_since = now
            if now - self.clear_since >= .35:
                self.reset()
            return False
        self.clear_since = None
        if state != self.candidate:
            self.candidate, self.since = state, now
        if state == "LOADED" and now - self.since >= .15:
            self.loaded = True
        if state == "EMPTY" and self.loaded and not self.fired and now - self.since >= .25:
            self.fired = True
            return True
        return False


def send_loading_events(config, token, stop, events):
    url = config["api_url"].rsplit("/", 1)[0] + "/truck-dump"
    while not stop.is_set():
        try:
            detected_at, event_id = events.get(timeout=0.2)
        except Empty:
            continue
        if time.monotonic() - detected_at > 2:
            continue
        while not stop.is_set() and time.monotonic() - detected_at <= 2:
            try:
                response = requests.post(url, json={"device_id": config["device_id"],
                                                   "event_id": event_id},
                                         headers={"X-Device-Token": token}, timeout=(0.4, 0.6))
                response.raise_for_status()
                print("[DUMP] Three-second truck pause requested.", flush=True)
                break
            except requests.RequestException as exc:
                print(f"[DUMP] Pause request failed: {exc}", flush=True)
                stop.wait(.15)


ZONE_EDITOR = r"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Haulage detection</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#141a20;color:#dce6ef;font:14px system-ui}main{max-width:1500px;margin:auto;padding:22px}h1,h2,p{margin:0}h1{font-size:27px;font-weight:550}h2{font-size:16px}p,small{color:#9eafbd;line-height:1.5}.tag{color:#e7b761;letter-spacing:2px;font-size:11px;margin-bottom:6px}.levels,.grid{display:grid;gap:14px;margin-top:18px}.levels{grid-template-columns:repeat(3,1fr)}.grid{grid-template-columns:minmax(0,2.5fr) minmax(240px,1fr)}.card{background:#202932;border:1px solid #36434f;border-radius:10px;padding:16px}.status{display:block;color:#e7b761;font-size:18px;margin:5px 0}.good{color:#64d69b}.count{font-size:24px;font-weight:600}.feed{background:#10151a;border-radius:6px;margin-top:12px;overflow:hidden;min-height:100px;display:grid;place-items:center}canvas{display:block;width:100%;height:auto;touch-action:none;cursor:crosshair}button,input,select{font:inherit;border:1px solid #475665;background:#29343e;color:#dce6ef;border-radius:7px;padding:9px 12px}button{cursor:pointer}button.active,.primary{background:#e7b761;color:#1a2026;border-color:#e7b761}.row{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}label{display:block;color:#a9b9c7;margin:14px 0 5px}input,select{width:100%}#message{margin-top:10px;color:#e7b761;min-height:20px}.hint{margin-top:10px}@media(max-width:760px){.grid,.levels{grid-template-columns:1fr}main{padding:12px}}
.dimensions label{flex:1;min-width:80px;margin:0}.dimensions input{display:block;margin-top:4px}.thresholds{margin-top:18px}.thresholds input[type=range]{padding:0;accent-color:#e7b761}.thresholds label{margin:0}.thresholds output{color:#e7b761;font-weight:700}.score{display:block;margin-top:6px}.thresholds .row{align-items:center}#threshold-msg{color:#e7b761}button:disabled{opacity:.5;cursor:default}</style>
<main>
<a style="float:right;color:#efbe69" href="./">Back to live view</a><div class="tag">MINEOPS · HAULAGE</div><h1>Haulage detection</h1>
<p>Three levels, three independent load zones and counts.</p>
<div class="levels" id="cards"></div>
<div class="grid">
<section class="card"><h2>Live truck camera</h2><div class="feed"><canvas id="view" width="1280" height="720"></canvas></div><p class="hint" id="feedmsg">Waiting for camera…</p></section>
<section class="card"><h2>Zone setup</h2>
<label for="level">Level</label><select id="level"><option value="1">Level 1</option><option value="2">Level 2</option><option value="3">Level 3</option></select>
<p class="hint">Draw one box around a single lane. Fit one whole truck with a small margin. Drag inside to move; drag an amber corner or edge to resize. Keep other lanes and yellow objects outside.</p>
<div class="row"><button id="edit" class="active">Move / resize</button><button id="draw">Draw zone</button></div>
<div class="row dimensions"><label>Width (px)<input id="w" type="number" min="16"></label><label>Height (px)<input id="h" type="number" min="16"></label></div>
<button id="freeze">Freeze image</button>

<div class="row"><button id="save" class="primary">Save selected level</button></div>
<p id="message" role="status"></p><small>Only loaded trucks count. No sample captures required.</small>
</section></div>
<section class="card thresholds"><h2>Load detection thresholds</h2><p class="hint">Default: 10% for every level. Raise a threshold if empty trucks are counted; lower it if loaded trucks are missed. Changes apply only after saving.</p>
<div class="levels" id="thresholds"></div><div class="row"><button class="primary" id="save-thresholds">Save thresholds</button><span id="threshold-msg" role="status"></span></div>
<small>Load score is the largest dark area inside the estimated truck outline, as a percentage of that outline. Only a loaded passage counts as one lap.</small></section></main>
<script>
const $=id=>document.getElementById(id), c=$('view'),ctx=c.getContext('2d'),raw=document.createElement('canvas'),rc=raw.getContext('2d');
const keys=['1','2','3'],clamp=(v,a,b)=>Math.min(b,Math.max(a,v));
let level='1',zones={},dirty={},thresholds={},ready=false,loaded=false,frozen=false,drag=null,mode='draw',live=false,saving=false;
function msg(s){$('message').textContent=s}
function pause(v){frozen=v;$('freeze').textContent=v?'Resume live':'Freeze image';$('feedmsg').textContent=v?'Frozen preview · detection continues':live?'Live · amber = selected zone':'Waiting for camera…'}
$('freeze').onclick=()=>pause(!frozen);
function handles([x,y,w,h]){return {nw:[x,y],n:[x+w/2,y],ne:[x+w,y],e:[x+w,y+h/2],se:[x+w,y+h],s:[x+w/2,y+h],sw:[x,y+h],w:[x,y+h/2]}}
function valid(k){return ready&&zones[k]?.roi&&zones[k].size.join()=== [raw.width,raw.height].join()}
function render(){
 if(!ready)return;ctx.drawImage(raw,0,0);
 const u=raw.width/Math.max(1,c.getBoundingClientRect().width);
 for(const k of [...keys.filter(k=>k!==level),level]){
 if(!valid(k))continue;const box=zones[k].roi,[x,y,w,h]=box;
 ctx.strokeStyle=k===level?'#ffba42':'#5fe7d6';ctx.lineWidth=2*u;ctx.strokeRect(...box);
 ctx.fillStyle='#101820';ctx.fillRect(x,Math.max(0,y-23*u),26*u,18*u);
 ctx.fillStyle=ctx.strokeStyle;ctx.font='bold '+(12*u)+'px sans-serif';ctx.fillText('L'+k,x+4*u,Math.max(0,y-23*u)+14*u);
 if(k===level&&mode==='edit')for(const [a,b] of Object.values(handles(box))){ctx.fillStyle='#161616';ctx.fillRect(a-5*u,b-5*u,10*u,10*u);ctx.fillStyle='#ffba42';ctx.fillRect(a-4*u,b-4*u,8*u,8*u)}
 }}
function dims(){const b=valid(level)?zones[level].roi:null;$('w').value=b?.[2]??'';$('h').value=b?.[3]??'';$('w').max=raw.width;$('h').max=raw.height}
function setMode(m){mode=m;for(const id of ['edit','draw'])$(id).classList.toggle('active',id===m);render()}
function select(k){if(drag||saving){$('level').value=level;return}level=k;$('level').value=k;dims();setMode(valid(k)?'edit':'draw');msg(dirty[k]?'Unsaved changes':zones[k]&&ready&&!valid(k)?'Resolution changed. Draw a new zone.':'')}
$('level').onchange=()=>select($('level').value);
for(const k of keys){
 const el=document.createElement('section');el.className='card';el.innerHTML='<small>LEVEL '+k+'</small><b class="status" id="s'+k+'"></b><span class="count" id="c'+k+'">—</span> <small>laps</small><small class="score" id="score'+k+'">Waiting for camera</small>';$('cards').append(el);
 const slider=document.createElement('label');slider.innerHTML='Level '+k+' · <output id="pct'+k+'">10</output>%<input id="t'+k+'" type="range" min="1" max="90" step=".5" value="10" disabled>';$('thresholds').append(slider);
 $('t'+k).oninput=()=>{$('pct'+k).textContent=$('t'+k).value;$('threshold-msg').textContent='Unsaved thresholds';}
}
$('save-thresholds').disabled=true;
$('edit').onclick=()=>setMode(valid(level)?'edit':'draw');$('draw').onclick=()=>setMode('draw');
function pos(e){const r=c.getBoundingClientRect();return [clamp(Math.round((e.clientX-r.left)*raw.width/r.width),0,raw.width),clamp(Math.round((e.clientY-r.top)*raw.height/r.height),0,raw.height)]}
function hit([a,b]){
 if(!valid(level)||mode==='draw')return 'draw';
 const box=zones[level].roi,[x,y,w,h]=box,d=Math.min(11*raw.width/Math.max(1,c.getBoundingClientRect().width),w/3,h/3);
 for(const [id,[i,j]] of Object.entries(handles(box)))if(Math.abs(i-a)<=d&&Math.abs(j-b)<=d)return id;
 return a>=x&&a<=x+w&&b>=y&&b<=y+h?'move':'';
}
function apply(box){zones[level]={size:[raw.width,raw.height],roi:box};dims();render()}
function changed(){dirty[level]=true;msg('Unsaved changes · click Save selected level.')}
c.onpointerdown=e=>{if(!ready||!loaded||saving||drag||e.button!==0)return;
 const p=pos(e),id=hit(p);if(!id){msg('Choose Draw zone to replace the rectangle.');return}
 drag={id,p,old:zones[level],pointer:e.pointerId};c.setPointerCapture(e.pointerId);pause(true)};
c.onpointermove=e=>{
 if(!ready)return;const [a,b]=pos(e);
 if(!drag){const t=hit([a,b]);c.style.cursor=t==='draw'?'crosshair':t==='move'?'move':t?t+'-resize':'default';return}
 if(e.pointerId!==drag.pointer)return;
 const {id,p,old}=drag;
 if(id==='draw'){apply([Math.min(a,p[0]),Math.min(b,p[1]),Math.abs(a-p[0]),Math.abs(b-p[1])]);return}
 let [x,y,w,h]=old.roi,r=x+w,s=y+h,dx=a-p[0],dy=b-p[1];
 if(id==='move'){apply([clamp(x+dx,0,raw.width-w),clamp(y+dy,0,raw.height-h),w,h]);return}
 if(id.includes('w'))x=clamp(x+dx,0,r-16);
 if(id.includes('e'))r=clamp(r+dx,x+16,raw.width);
 if(id.includes('n'))y=clamp(y+dy,0,s-16);
 if(id.includes('s'))s=clamp(s+dy,y+16,raw.height);
 apply([x,y,r-x,s-y])};
function cancel(){if(drag){zones[level]=drag.old;drag=null;dims();render()}}
c.onpointercancel=cancel;c.onlostpointercapture=cancel;
c.onpointerup=e=>{if(!drag||e.pointerId!==drag.pointer)return;c.onpointermove(e);
 const b=zones[level].roi;if(Math.min(b[2],b[3])<16){cancel();msg('Minimum size is 16 × 16 pixels.');return}
 drag=null;setMode('edit');changed()};
for(const id of ['w','h'])$(id).onchange=()=>{
 if(!valid(level)||saving){dims();return}const [x,y,w0,h0]=zones[level].roi,w=clamp(Math.round(+$('w').value||w0),16,raw.width),h=clamp(Math.round(+$('h').value||h0),16,raw.height);
 apply([Math.min(x,raw.width-w),Math.min(y,raw.height-h),w,h]);changed()};
async function post(data){const r=await fetch('zones',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});const d=await r.json();if(!r.ok)throw Error(d.error||'Request failed');return d}
$('save').onclick=async()=>{
 if(!loaded||drag||saving)return;
 if(!valid(level)){msg('Draw a zone on the current camera image first.');return}
 saving=true;$('save').disabled=true;
 try{await post({level,zone:zones[level]});dirty[level]=false;pause(false);msg('Level '+level+' saved. Clear the lane to arm detection.')}
 catch(e){msg(e.message)}finally{saving=false;$('save').disabled=false}};
$('save-thresholds').onclick=async()=>{
 if(!loaded||saving||drag)return;
 saving=true;$('save-thresholds').disabled=true;for(const k of keys)$('t'+k).disabled=true;
 try{const d=await post({thresholds:Object.fromEntries(keys.map(k=>[k,+$('t'+k).value]))});thresholds=d.thresholds;$('threshold-msg').textContent='Thresholds saved and applied. Clear the lane after changes.'}
 catch(e){$('threshold-msg').textContent=e.message}finally{saving=false;$('save-thresholds').disabled=false;for(const k of keys)$('t'+k).disabled=false}};
async function init(){
 try{const r=await fetch('zones',{cache:'no-store'});if(!r.ok)throw Error();const d=await r.json();
 zones=d.zones||{};thresholds=d.thresholds||{};
 for(const k of keys){const t=thresholds[k]??10;$('t'+k).value=t;$('pct'+k).textContent=t;$('t'+k).disabled=false}
 loaded=true;$('save-thresholds').disabled=false;select(level)}
 catch{msg('Could not read saved zones. Retrying…');setTimeout(init,2000)}}
async function poll(){try{
 const r=await fetch('status',{cache:'no-store'});if(!r.ok)throw Error();const d=await r.json();live=d.camera_online;
 c.style.opacity=live||frozen?'1':'.32';
 if(!frozen)$('feedmsg').textContent=live?'Live · drag amber handles to resize':'Camera unavailable · counting paused';
 for(const k of keys){const r=d.results?.[k],state=d.live?.[k];$('c'+k).textContent=d.laps[k];$('s'+k).textContent=({LOADED:'Load truck',EMPTY:'Empty truck','SETUP REQUIRED':'Adjust zone'})[state]||'';$('s'+k).classList.toggle('good',state==='LOADED');
 $('score'+k).textContent=dirty[k]?'Unsaved zone · using previous settings':!live?'Waiting for camera':!r?'Draw or adjust zone':'Load score '+r.score+'% / '+r.threshold+'% · '+(r.armed?'Armed':'Wait for lane to clear')}
 }catch{live=false;if(!frozen){c.style.opacity='.32';$('feedmsg').textContent='Detector unavailable'}}
 setTimeout(poll,350)}
async function loop(){try{if(!frozen&&!drag){const r=await fetch('capture?kind=live',{cache:'no-store'});if(r.ok){const img=await createImageBitmap(await r.blob());if(!frozen&&!drag){const resize=!ready||raw.width!==img.width||raw.height!==img.height;if(resize){raw.width=c.width=img.width;raw.height=c.height=img.height}rc.drawImage(img,0,0);ready=true;if(resize)select(level);render()}img.close()}}}catch{}setTimeout(loop,live?140:750)}
pause(false);init();poll();loop();
</script></html>"""

class Gate:
    def __init__(self,armed=True):
        self.armed=armed
        self.present=self.clear=None
        self.hits=0
        self.until=0
        self.label="UNDETECTED"
    def reset(self):
        self.__init__(armed=self.armed)

    def update(self,state,now):
        if state=="UNDETECTED":
            if self.clear is None:self.clear=now
            self.hits=0
            if now-self.clear>=.32:
                self.armed=True
                self.present=None
            return False
        if state=="PASSING":
            self.hits=0
            if self.clear is None:self.clear=now
            if not self.armed and now-self.clear>=1.5:
                self.armed=True
                self.present=None
            return False
        if self.present is None:
            self.label="UNDETECTED"
            self.present=now
        self.clear=None
        self.hits=self.hits+1 if state=="LOADED" else 0
        if self.hits>=2:
            self.label="LOADED"
            self.until=now+1
            if self.armed:
                self.armed=False
                return True
        elif state=="EMPTY" and now-self.present>.18 and self.armed:
            self.label="EMPTY"
            self.until=now+.7
        return False
    def display(self,now):
        return self.label if now<self.until else "UNDETECTED"

def validate_zone(z):
    roi=z.get("roi"); size=z.get("size")
    if not isinstance(roi,list) or len(roi)!=4 or any(type(v)!=int for v in roi):
        raise ValueError("Draw one crossing rectangle.")
    if not isinstance(size,list) or len(size)!=2 or any(type(v)!=int or not 1<=v<=8192 for v in size):
        raise ValueError("Invalid camera dimensions.")
    x,y,w,h=roi
    if min(x,y)<0 or min(w,h)<16 or x+w>size[0] or y+h>size[1]:
        raise ValueError("Keep a box at least 16 pixels wide and high inside the feed.")
    return {"roi":roi,"size":size}

def classify(crop, threshold=DEFAULT_LOAD_THRESHOLD, level="1"):
    b,g,r=np.moveaxis(crop.astype(np.int16),2,0)
    yellow=(r>175)&(g>103)&(r-b>58)&(g-b>42)&(g*10>=r*5)
    white=(r>220)&(g>222)&(b>182)&(r+16>=b)
    paint=(white|yellow) if level=="1" else yellow
    lab,boxes=components(paint,"closing")
    H,W=r.shape
    state="UNDETECTED"
    best=0
    for i,box in enumerate(boxes,1):
        y,x=box
        w,h=x.stop-x.start,y.stop-y.start
        if min(w,h)<12 or max(w,h)<23:continue
        body=lab[box]==i
        if body.sum()<200 or body.mean()<.22:continue
        state="PASSING"
        if abs(x.start+x.stop-W)>.56*W or abs(y.start+y.stop-H)>.72*H:continue
        if x.start<3 or x.stop>W-3:continue
        # Estimate the enclosed bed using a filled convex silhouette.
        border=hull_equations(body)
        if len(border)==0:continue
        yy,xx=np.indices(body.shape)
        inside=np.ones(body.shape,bool)
        for a,c,d in border:
            inside&=(a*yy+c*xx+d<=-1)
        dark=inside&~paint[box]&(r[box]<183)&(g[box]<196)&(b[box]<198)&(r[box]-g[box]<23)
        areas=np.bincount(components(dark,"opening")[0].ravel())
        score=areas[1:].max()/max(1,inside.sum()) if len(areas)>1 else 0
        best=max(best,score)
        state="EMPTY"
    return ("LOADED" if best*100>=threshold else state),round(float(best),3)

def watch_camera(config, store, stop, previews, preview_lock, events):
    levels = config["levels"]
    gates = {level: Gate(False) for level in LEVELS}
    dump_gate = DumpGate()
    revision = None
    saved_zone_keys = {}
    saved_dump = None
    while not stop.is_set():
        cap = None
        try:
            cap = open_camera(config.get("rtsp") or levels["1"]["rtsp"])
            previous_frame = None
            for gate in gates.values():
                gate.reset()
            dump_gate.reset()
            misses = 0
            while not stop.is_set() and cap.isOpened():
                ok, frame = cap.read()
                if not ok:
                    misses += 1
                    if misses >= 3:
                        break
                    stop.wait(.1)
                    continue
                misses = 0
                now = time.monotonic()
                if previous_frame is not None and now - previous_frame > .75:
                    for gate in gates.values():
                        gate.reset()
                    dump_gate.reset()
                previous_frame = now
                if revision != config.get("_revision", 0):
                    revision = config.get("_revision", 0)
                    levels = config["levels"]
                    # Only re-arm edited levels, and require a clear lane first.
                    for level in LEVELS:
                        spec = levels[level]
                        key = (spec.get("roi"), spec.get("size"), spec.get("threshold", DEFAULT_LOAD_THRESHOLD))
                        if saved_zone_keys.get(level) != key:
                            gates[level] = Gate(False)
                            saved_zone_keys[level] = key
                    if saved_dump != config.get("dump_zone", {}):
                        dump_gate.reset()
                        saved_dump = config.get("dump_zone", {})
                dump = config.get("dump_zone", {})
                live = {}
                results = {}
                preview = frame.copy()
                for level in LEVELS:
                    spec = levels[level]
                    gate = gates[level]
                    if not spec.get("roi") or spec.get("size") != [frame.shape[1], frame.shape[0]]:
                        live[level] = "SETUP REQUIRED"
                        gates[level] = Gate(False)
                        continue
                    threshold = spec.get("threshold", DEFAULT_LOAD_THRESHOLD)
                    observation, score = classify(finish_roi(frame, spec), threshold, level)
                    if gate.update(observation, now):
                        store.count_lap(level)
                    state = gate.display(now)
                    live[level] = state
                    results[level] = {"score": round(score*100,1), "seen": observation,
                                      "armed": gate.armed, "threshold": threshold}
                    if previews.get("live", {}).get(level) != state:
                        store.classify(level, state)
                    x, y, w, h = spec["roi"]
                    color = (40, 210, 40) if state == "LOADED" else (0, 180, 255)
                    cv2.rectangle(preview, (x, y), (x+w, y+h), color, 2)
                    label = {"LOADED": "Load truck", "EMPTY": "Empty truck"}.get(state, "")
                    if label:
                        cv2.putText(preview, f"L{level} {label}", (x, max(18, y-6)),
                                    cv2.FONT_HERSHEY_SIMPLEX, .55, color, 2)
                if dump.get("enabled") and dump.get("marker") and dump.get("bed"):
                    marker = dump["marker"]
                    present = marker_area(frame, marker) >= marker["min_area"]
                    state = classify_bed(frame, dump["bed"]) if present else "UNKNOWN"
                    if dump_gate.update(present, state, now) and events is not None:
                        try:
                            events.put_nowait((now, uuid.uuid4().hex))
                        except Full:
                            print("[DUMP] Event queue full.", flush=True)
                    x, y, w, h = marker["roi"]
                    cv2.rectangle(preview, (x, y), (x+w, y+h), (255, 180, 0), 2)
                    cv2.putText(preview, "Dump " + state, (x, max(18, y-6)),
                                cv2.FONT_HERSHEY_SIMPLEX, .55, (255, 180, 0), 2)
                with preview_lock:
                    previews["1-3"] = preview
                    previews["raw"] = (now, frame.copy())
                    previews["live"] = live
                    previews["results"] = results
        except (ValueError, cv2.error) as exc:
            print(f"Camera: {exc}", flush=True)
        finally:
            if cap is not None:
                cap.release()
            with preview_lock:
                previews.clear()
        if not stop.is_set():
            print("Camera: reconnecting RTSP", flush=True)
            stop.wait(.5)


EDITOR = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TruckWatch · Zone Calibration</title>
<style>
:root{color-scheme:dark;--panel:rgba(15,23,42,.56);--panel-2:rgba(15,23,42,.72);--line:rgba(255,255,255,.16);--muted:#b4bcc8;font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#f3f4f6}
*{box-sizing:border-box}
html,body{margin:0;min-height:100vh;background:radial-gradient(circle at top right,#162032 0%,#090a0c 55%) fixed}
a,button,select{font:inherit;text-decoration:none}
.topbar{border-bottom:1px solid var(--line);padding:12px 22px;display:flex;align-items:center;justify-content:space-between;gap:12px;background:rgba(12,14,18,.78);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);position:sticky;top:0;z-index:10;flex-wrap:wrap}
.brand{display:inline-flex;align-items:center;gap:8px;background:#ffffff;color:#090a0c;padding:8px 16px;border-radius:8px;font-size:16px;font-weight:850;letter-spacing:.7px;text-transform:uppercase}
.brand span{font-size:13px;color:#4b5563;font-weight:700;margin-left:4px}
.back{border:1px solid rgba(255,255,255,.24);border-radius:8px;padding:9px 16px;background:rgba(255,255,255,.08);color:#ffffff;font-size:14.5px;font-weight:750;text-transform:uppercase}
.back:hover{background:rgba(255,255,255,.16)}
main{max-width:1520px;margin:auto;padding:16px 22px 28px}
.toolbar{background:var(--panel);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border:1px solid var(--line);border-radius:12px;padding:14px 18px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.controls{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
label{display:inline-flex;align-items:center;gap:8px;font-size:14.5px;font-weight:750;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
select,button{border:1px solid rgba(255,255,255,.24);border-radius:8px;padding:10px 15px;background:rgba(10,14,22,.82);color:#ffffff;font-size:15px;font-weight:750;cursor:pointer}
button{background:rgba(255,255,255,.12);text-transform:uppercase;letter-spacing:.4px;transition:background .15s,transform .1s}
button:hover:not(:disabled){background:rgba(255,255,255,.18);border-color:rgba(255,255,255,.4)}
button:active:not(:disabled){transform:scale(.97)}
#saveBtn{background:#22c55e;border-color:#22c55e;color:#ffffff;font-weight:800}
#saveBtn:hover:not(:disabled){background:#16a34a}
.legend{display:flex;gap:8px;flex-wrap:wrap;font-size:13.5px;font-weight:750}
.dot{display:inline-flex;align-items:center;gap:6px;padding:5px 11px;border-radius:999px;background:rgba(255,255,255,.08);border:1px solid var(--line)}
.dot i{width:10px;height:10px;border-radius:2px;display:inline-block}
#msg{background:var(--panel);backdrop-filter:blur(12px);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:0 0 14px;font-size:15px;font-weight:700;color:#ffffff;white-space:pre-wrap}
.views{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.card{background:var(--panel);backdrop-filter:blur(14px);border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:0 10px 28px rgba(0,0,0,.32)}
.card-head{padding:12px 16px;border-bottom:1px solid var(--line);background:var(--panel-2);display:flex;align-items:center;justify-content:space-between}
.card-head h3{margin:0;font-size:16px;font-weight:800;letter-spacing:.5px;text-transform:uppercase;color:#ffffff}
.card-head span{font-size:13px;font-weight:750;color:var(--muted);text-transform:uppercase}
.canvas-wrap{padding:10px;background:rgba(0,0,0,.35)}
canvas{display:block;width:100%;background:#090d14;touch-action:none;border-radius:8px;cursor:crosshair}
@media(max-width:850px){.views{grid-template-columns:1fr}}
</style></head><body>
<header class="topbar"><div class="brand">TruckWatch <span>Zone Calibration</span></div><a class="back" href="/">← Back to TruckWatch</a></header>
<main>
<div class="toolbar">
  <div class="controls">
    <label>Zone <select id="zone"><option value="1">Level 1</option><option value="2">Level 2</option><option value="3">Level 3</option><option value="dump">Dump zone</option></select></label>
    <button id="emptyBtn">1. Capture empty</button>
    <label>Draw <select id="kind"><option value="cross">Crossing</option><option value="cab">Cab color</option><option value="bed">Bed interior</option></select></label>
    <button id="loadBtn">2. Capture loaded</button>
    <button id="saveBtn">3. Save zone</button>
  </div>
  <div class="legend">
    <span class="dot"><i style="background:#ffbd30"></i>Crossing</span>
    <span class="dot"><i style="background:#00cfff"></i>Cab</span>
    <span class="dot"><i style="background:#00ff75"></i>Bed</span>
  </div>
</div>
<p id="msg">Select a zone and capture an empty truck.</p>
<div class="views">
  <section class="card"><div class="card-head"><h3>Empty — Draw Here</h3><span>Drag to draw · move · resize</span></div><div class="canvas-wrap"><canvas id="e" width="1280" height="720"></canvas></div></section>
  <section class="card"><div class="card-head"><h3>Loaded</h3><span>Compare position</span></div><div class="canvas-wrap"><canvas id="l" width="1280" height="720"></canvas></div></section>
</div>
</main>
<script>
const $=id=>document.getElementById(id), E=$('e'), L=$('l');
let images={}, boxes={}, start=null, busy=false, saved={};
function msg(t){$('msg').textContent=t}
function draw(){
 for(const [name,c] of [['empty',E],['loaded',L]]){
  const ctx=c.getContext('2d');ctx.clearRect(0,0,c.width,c.height);
  if(images[name])ctx.drawImage(images[name],0,0);
  if(!images[name])continue;
  for(const [k,b] of Object.entries(boxes)){
   ctx.strokeStyle={cross:'#ffbd30',cab:'#00cfff',bed:'#00ff75'}[k];ctx.lineWidth=3;ctx.strokeRect(...b);
   ctx.fillStyle=ctx.strokeStyle;ctx.font='bold 22px sans-serif';ctx.fillText(k,b[0],Math.max(24,b[1]-6));ctx.fillRect(b[0]+b[2]-6,b[1]+b[3]-6,6,6);
  }
 }
}
function reset(){
 images={};start=null;boxes=structuredClone(saved[$('zone').value]||{});
 $('kind').value=$('zone').value==='dump'?'cab':'cross';
 $('kind').options[0].disabled=$('zone').value==='dump';draw();msg('Capture an empty truck. Existing boxes appear on capture.');
}
$('zone').onchange=reset;
function pt(ev){let r=E.getBoundingClientRect();return [
 Math.max(0,Math.min(E.width-1,Math.round((ev.clientX-r.left)*E.width/r.width))),
 Math.max(0,Math.min(E.height-1,Math.round((ev.clientY-r.top)*E.height/r.height)))];}
E.onpointerdown=ev=>{
 if(!images.empty||busy)return;
 const p=pt(ev), k=$('kind').value, b=boxes[k];
 let mode='draw';
 if(b&&Math.abs(p[0]-(b[0]+b[2]))<18&&Math.abs(p[1]-(b[1]+b[3]))<18)mode='resize';
 else if(b&&p[0]>=b[0]&&p[0]<=b[0]+b[2]&&p[1]>=b[1]&&p[1]<=b[1]+b[3])mode='move';
 start={p,mode,b:b?b.slice():null,k};E.setPointerCapture(ev.pointerId);
};
E.onpointermove=ev=>{
 if(!start)return;const p=pt(ev),{b,mode,k}=start, q=start.p;
 if(mode==='move')boxes[k]=[
  Math.max(0,Math.min(E.width-b[2],b[0]+p[0]-q[0])),
  Math.max(0,Math.min(E.height-b[3],b[1]+p[1]-q[1])),b[2],b[3]];
 else if(mode==='resize')boxes[k]=[b[0],b[1],Math.max(4,p[0]-b[0]),Math.max(4,p[1]-b[1])];
 else boxes[k]=[Math.min(q[0],p[0]),Math.min(q[1],p[1]),Math.abs(p[0]-q[0]),Math.abs(p[1]-q[1])];
 draw();
};
E.onpointerup=E.onpointercancel=()=>{start=null};
async function capture(name){
 if(busy)return;if(name==='loaded'&&!images.empty){msg('Capture empty first.');return}
 busy=true;msg('Capturing...');
 try{let im=new Image();im.src='/capture?kind='+name+'&t='+Date.now();await im.decode();
  if(name==='empty')images.loaded=null;
  if(name==='loaded'&&(im.width!==E.width||im.height!==E.height))throw Error('Resolution changed. Capture empty again.');
  images[name]=im;E.width=L.width=im.width;E.height=L.height=im.height;draw();
  msg(name==='empty'?'Draw crossing, cab color and bed interior. Then capture loaded.':'Compare both images and save.');
 }catch(err){msg('Capture failed. Check camera and try again.')}finally{busy=false}
}
$('emptyBtn').onclick=()=>capture('empty');$('loadBtn').onclick=()=>capture('loaded');
$('saveBtn').onclick=async()=>{
 if(busy)return;let zone=$('zone').value;
 let required=zone==='dump'?['cab','bed']:['cross','cab','bed'];
 if(!images.empty||!images.loaded||required.some(k=>!boxes[k]||Math.min(...boxes[k].slice(2))<4)){
  msg('Capture both images and draw all required boxes.');return}
 busy=true;
 try{let r=await fetch('/zones',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({zone,boxes,width:E.width,height:E.height})});
 let v=await r.json();if(!r.ok)throw Error(v.error);saved[zone]=structuredClone(boxes);
 msg('Saved. Sample distance '+v.distance.toFixed(3)+'. Choose the next zone.');
 }catch(err){msg(err.message)}finally{busy=false}
};
fetch('/zones').then(r=>r.json()).then(v=>{saved=v;reset()}).catch(reset);
</script></body></html>"""

def start_feed_server(previews, lock, store, config, config_path, token=None):
    from urllib.parse import urlsplit, parse_qs
    import shutil
    captures = {}
    edit_lock = threading.Lock()

    def zone_boxes():
        result = {}
        for level in LEVELS:
            spec = config["levels"][level]
            b = {}
            if "roi" in spec:
                b["cross"] = spec["roi"]
            if "cab_roi" in spec:
                b["cab"] = spec["cab_roi"]
            if spec.get("bed"):
                b["bed"] = spec["bed"]["roi"]
            result[level] = b
        dump = config.get("dump_zone", {})
        result["dump"] = {}
        if dump.get("marker"):
            result["dump"]["cab"] = dump["marker"]["roi"]
        if dump.get("bed"):
            result["dump"]["bed"] = dump["bed"]["roi"]
        return result

    def save_zones(data):
        if not isinstance(data, dict):
            raise ValueError("Expected zone settings.")
        if "thresholds" in data:
            values = data["thresholds"]
            if not isinstance(values, dict) or set(values) != set(LEVELS):
                raise ValueError("Supply thresholds for all three levels.")
            thresholds = {k:load_threshold(values[k]) for k in LEVELS}
            updated = json.loads(json.dumps(config))
            for k,value in thresholds.items():
                updated["levels"][k]["threshold"] = value
            persist_zones(updated)
            return {"saved": True, "thresholds": thresholds}
        if "level" in data:
            level = data["level"]
            if level not in LEVELS or not isinstance(data.get("zone"), dict):
                raise ValueError("Select a level and draw its rectangle.")
            box = validate_zone(data["zone"])
            with lock:
                raw = previews.get("raw")
                if not raw or time.monotonic()-raw[0] > 3 or list(raw[1].shape[1::-1]) != box["size"]:
                    raise ValueError("Camera unavailable or resolution changed. Reload the editor.")
            updated = json.loads(json.dumps(config))
            updated["levels"][level].update(box)
            persist_zones(updated)
            return {"saved": True, "level": level, "roi": box["roi"]}

        zone = data.get("zone")
        if zone not in (*LEVELS, "dump") or not all(k in captures for k in ("empty", "loaded")):
            raise ValueError("Capture empty and loaded images first.")
        empty, loaded = captures["empty"], captures["loaded"]
        height, width = empty.shape[:2]
        if loaded.shape[:2] != empty.shape[:2] or [data.get("width"), data.get("height")] != [width, height]:
            raise ValueError("Resolution changed. Capture both images again.")
        def box(key):
            b = data.get("boxes", {}).get(key)
            if not isinstance(b, list) or len(b) != 4 or any(type(n) is not int for n in b):
                raise ValueError("Draw the " + key + " box.")
            x,y,w,h = b
            if min(w,h) < 4 or min(x,y) < 0 or x+w > width or y+h > height:
                raise ValueError("Invalid " + key + " box.")
            return b
        cab = box("cab")
        x,y,w,h = cab
        hsv = cv2.cvtColor(empty[y:y+h,x:x+w], cv2.COLOR_BGR2HSV)
        hues = hsv[:,:,0][(hsv[:,:,1] >= 80) & (hsv[:,:,2] >= 60)]
        if not len(hues):
            raise ValueError("Select a bright, saturated cab color patch.")
        hue = int(np.bincount(hues, minlength=180).argmax())
        roi = box("bed")
        ef, lf = bed_feature(empty, roi), bed_feature(loaded, roi)
        distance = float(cv2.compareHist(ef, lf, cv2.HISTCMP_BHATTACHARYYA))
        if distance < .12:
            raise ValueError(f"Samples too similar ({distance:.3f}). Recapture or redraw the bed.")
        bed = {"roi": roi, "size": [width,height], "empty": ef.tolist(),
               "loaded": lf.tolist(), "margin": .08, "max_distance": .65}
        marker = {"roi": cab, "size": [width,height], "hue": hue,
                  "hue_tolerance": 12, "min_saturation": 80, "min_value": 60, "min_area": 30}
        updated = json.loads(json.dumps(config))
        if zone == "dump":
            updated["dump_zone"] = {"enabled": True, "marker": marker, "bed": bed}
        else:
            cross = box("cross")
            spec = updated["levels"][zone]
            spec.update(marker)
            spec.update(roi=cross, cab_roi=cab, bed=bed)
        persist_zones(updated)
        captures.clear()
        return {"distance": distance}

    def persist_zones(updated):
        backup = config_path.with_suffix(config_path.suffix + ".before-zone-editor")
        if not backup.exists():
            shutil.copy2(config_path, backup)
        temp = config_path.with_suffix(config_path.suffix + ".tmp")
        # Runtime revision is not part of the saved configuration.
        updated.pop("_revision", None)
        payload = json.dumps(updated, indent=2) + "\n"
        temp.write_text(payload)
        try:
            temp.replace(config_path)
        except OSError as exc:
            if exc.errno != 16:
                raise
            config_path.write_text(payload)
            temp.unlink(missing_ok=True)
        updated["_revision"] = config.get("_revision", 0) + 1
        config.update(updated)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def reply(self, code, body, mime="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass
        def local(self):
            return self.client_address[0] in ("127.0.0.1", "::1")
        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/":
                body = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>TruckWatch · Lap Detection</title>
<style>
:root{color-scheme:dark;--panel:rgba(15,23,42,.38);--panel-2:rgba(15,23,42,.48);--line:rgba(255,255,255,.18);--muted:rgba(255,255,255,.78);--green:#22c55e;--red:#ef4444;font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#ffffff}
*{box-sizing:border-box}
html,body{margin:0;background:transparent !important;text-shadow:0 1px 3px rgba(0,0,0,.85)}
a,button{cursor:pointer;text-decoration:none}
.topbar{border-bottom:1px solid var(--line);padding:12px 20px;display:flex;align-items:center;justify-content:space-between;gap:12px;background:rgba(15,23,42,.35);backdrop-filter:blur(14px) saturate(160%);-webkit-backdrop-filter:blur(14px) saturate(160%);position:sticky;top:0;z-index:10;flex-wrap:wrap}
.brand{display:inline-flex;align-items:center;gap:8px;background:#ffffff;color:#090a0c;padding:7px 14px;border-radius:8px;font-size:14px;font-weight:850;letter-spacing:.7px;text-transform:uppercase;text-shadow:none}
.brand span{font-size:12px;color:#4b5563;font-weight:700;margin-left:4px}
.topright{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.btn{border:1px solid rgba(255,255,255,.25);border-radius:8px;padding:8px 14px;background:rgba(15,23,42,.48);backdrop-filter:blur(10px);color:#ffffff;font-size:13px;font-weight:750;letter-spacing:.4px;text-transform:uppercase}
.btn:hover{background:rgba(255,255,255,.15);border-color:rgba(255,255,255,.4)}
.btn.primary{background:#ffffff;color:#090a0c;border-color:#ffffff;text-shadow:none}
.pill{font-size:12px;font-weight:800;padding:7px 12px;border-radius:8px;border:1px solid var(--line);background:var(--panel);backdrop-filter:blur(10px);text-transform:uppercase}
.pill.live{border-color:rgba(34,197,94,.45);background:rgba(16,185,129,.18);color:#bbf7d0}
.pill.off{border-color:rgba(239,68,68,.5);background:rgba(239,68,68,.2);color:#fecaca}
main{max-width:1500px;margin:auto;padding:14px 20px 24px}
.grid{display:grid;grid-template-columns:1.55fr 1fr;gap:14px;align-items:start}
.card{background:var(--panel);backdrop-filter:blur(16px) saturate(180%);-webkit-backdrop-filter:blur(16px) saturate(180%);border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:0 10px 30px -5px rgba(0,0,0,.3)}
.card-head{padding:11px 16px;display:flex;align-items:center;justify-content:space-between;gap:10px;border-bottom:1px solid var(--line);background:var(--panel-2)}
.card-head h2{margin:0;font-size:14.5px;font-weight:800;letter-spacing:.5px;text-transform:uppercase}
.badge{font-size:11.5px;font-weight:800;padding:4px 9px;border-radius:6px;background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.22);text-transform:uppercase}
.feed{position:relative;aspect-ratio:16/9;background:rgba(0,0,0,.35);display:grid;place-items:center;overflow:hidden}
.feed img{position:absolute;inset:0;width:100%;height:100%;object-fit:contain}
.empty{text-align:center;color:var(--muted);padding:20px;font-size:14px;font-weight:600}
.empty b{display:block;font-size:28px;margin-bottom:6px;opacity:.65}
table{width:100%;border-collapse:collapse}
th{text-align:left;padding:11px 16px;font-size:12.5px;font-weight:800;color:var(--muted);background:rgba(255,255,255,.02);border-bottom:1px solid var(--line);text-transform:uppercase;letter-spacing:.5px}
td{padding:12px 16px;font-size:14.5px;font-weight:750;border-bottom:1px solid var(--line);font-variant-numeric:tabular-nums}
tr:last-child td{border-bottom:0}
.laps{font-size:18px;font-weight:850;color:#ffffff}
.state-tag{display:inline-block;padding:3px 9px;border-radius:6px;font-size:12px;font-weight:800;text-transform:uppercase;background:rgba(255,255,255,.14);border:1px solid rgba(255,255,255,.2)}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
</style></head><body>
<header class="topbar"><div class="brand">TruckWatch <span>Haulage · Laps</span></div><div class="topright"><span id="conn" class="pill off">● Connecting…</span><button id="reset-btn" class="btn" type="button">Reset Laps</button><a class="btn primary" href="/calibrate">Adjust Zones</a></div></header>
<main><div class="grid">
<section class="card"><div class="card-head"><h2>Live Truck Camera</h2><span class="badge" id="cam-badge">RTSP</span></div><div class="feed"><div id="empty" class="empty"><b>◎</b>Waiting for camera feed…</div><img id="feed" alt="Truck feed" hidden></div></section>
<section class="card"><div class="card-head"><h2>Level Status &amp; Laps</h2><span class="badge">LEVELS 1–3</span></div><table><thead><tr><th>Zone</th><th>Laps</th><th>State</th></tr></thead><tbody id="rows"><tr><td colspan="3" style="text-align:center;color:var(--muted)">Loading…</td></tr></tbody></table></section>
</div></main>
<script>
const $=id=>document.getElementById(id);
async function refresh(){
  try{
    const r=await fetch('/status',{cache:'no-store'});if(!r.ok)throw Error();
    const s=await r.json();
    $('conn').textContent='● Detector Online';$('conn').className='pill live';
    const tbody=$('rows');tbody.replaceChildren();
    for(const [k,v] of Object.entries(s.laps||{})){
      const tr=document.createElement('tr');
      const td1=document.createElement('td');td1.textContent='Level '+k;
      const td2=document.createElement('td');td2.className='laps';td2.textContent=v;
      const td3=document.createElement('td');const sp=document.createElement('span');sp.className='state-tag';sp.textContent=({LOADED:'Load truck',EMPTY:'Empty truck','SETUP REQUIRED':'Adjust zone'})[s.live?.[k]]||'';td3.appendChild(sp);
      tr.append(td1,td2,td3);tbody.appendChild(tr);
    }
  }catch{$('conn').textContent='● Detector Offline';$('conn').className='pill off';}
  try{
    const fr=await fetch('/frame.jpg?t='+Date.now(),{cache:'no-store'});if(!fr.ok)throw Error();
    const url=URL.createObjectURL(await fr.blob()),img=$('feed'),old=img.dataset.url;
    img.src=url;img.dataset.url=url;img.hidden=false;$('empty').hidden=true;
    $('cam-badge').textContent='LIVE';
    if(old)URL.revokeObjectURL(old);
  }catch{$('feed').hidden=true;$('empty').hidden=false;$('empty').innerHTML='<b>◎</b>Camera unavailable (check RTSP)';$('cam-badge').textContent='OFFLINE';}
}
$('reset-btn').onclick=async()=>{const b=$('reset-btn');b.disabled=true;try{const r=await fetch('/reset',{method:'POST'});if(r.ok)await refresh();}finally{b.disabled=false;}};
setInterval(refresh,600);refresh();
</script></body></html>"""
                self.reply(200, body.encode(), "text/html; charset=utf-8")
            elif url.path in ("/widget", "/widget/"):
                widget_body = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TruckWatch Widget</title><style>
*{box-sizing:border-box}
html,body{width:100%;height:100%;margin:0;padding:0;background:transparent !important;color:#f8fafc;font:20px/1.3 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;overflow:hidden;display:flex;align-items:center;justify-content:center}
.shell{width:100%;height:100%;display:flex;flex-direction:column;background:rgba(15,23,42,.62);backdrop-filter:blur(14px) saturate(160%);-webkit-backdrop-filter:blur(14px) saturate(160%);border:1px solid rgba(148,163,184,.38);border-radius:16px;overflow:hidden;box-shadow:0 10px 28px rgba(0,0,0,.45)}
.bar{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;border-bottom:1px solid rgba(255,255,255,.14);flex-shrink:0}
.tabs{display:flex;gap:8px}
.tab{border:1px solid rgba(255,255,255,.22);background:rgba(255,255,255,.08);color:#cbd5e1;border-radius:10px;padding:7px 14px;font-size:20px;font-weight:800;letter-spacing:.03em;cursor:pointer;text-transform:uppercase}
.tab.active{background:#f8fafc;color:#0f172a;border-color:#f8fafc}
.badge{padding:5px 12px;border-radius:999px;font-size:18px;font-weight:800;letter-spacing:.03em;text-transform:uppercase;background:rgba(34,197,94,.22);color:#86efac;border:1px solid rgba(34,197,94,.45);white-space:nowrap}
.badge.warn{background:rgba(239,68,68,.24);color:#fecaca;border-color:rgba(239,68,68,.55)}
.reset-btn{border:1px solid rgba(255,255,255,.28);background:rgba(239,68,68,.82);color:#ffffff;border-radius:10px;padding:6px 12px;font-size:18px;font-weight:800;cursor:pointer;white-space:nowrap}
.reset-btn:hover{filter:brightness(1.1)}
.reset-btn:disabled{opacity:.6;cursor:wait}
.body{flex:1;min-height:0;position:relative;display:flex;flex-direction:column}
.pane{flex:1;min-height:0;display:none;flex-direction:column}
.pane.active{display:flex}
.stream-wrap{flex:1;min-height:0;background:#090d16;display:flex;align-items:center;justify-content:center;position:relative}
.stream-wrap img{width:100%;height:100%;object-fit:contain;display:block}
.stream-msg{position:absolute;inset:auto 12px 12px 12px;text-align:center;font-size:20px;font-weight:700;color:#e2e8f0;text-shadow:0 1px 4px #000}
.stream-overlay{position:absolute;top:10px;left:10px;display:flex;flex-direction:column;align-items:flex-start;gap:6px;pointer-events:none}
.lvl-pill{padding:6px 12px;border-radius:10px;background:rgba(37,99,235,.88);border:1px solid #93c5fd;color:#ffffff;font-size:20px;font-weight:800;backdrop-filter:blur(8px);text-shadow:0 1px 2px rgba(0,0,0,.6)}
.lvl-pill.loaded{background:rgba(22,163,74,.92);border-color:#86efac;color:#ffffff}
.lvl-pill.empty{background:rgba(234,88,12,.92);border-color:#fed7aa;color:#ffffff}
.laps-pane{padding:12px 14px;overflow-y:auto}
.laps-table{width:100%;border-collapse:collapse;font-size:20px}
.laps-table th{text-align:left;padding:10px 12px;font-size:16px;font-weight:800;color:#94a3b8;text-transform:uppercase;border-bottom:1px solid rgba(255,255,255,.16)}
.laps-table td{padding:12px;font-size:22px;font-weight:700;color:#f8fafc;border-bottom:1px solid rgba(255,255,255,.1);font-variant-numeric:tabular-nums}
.laps-table td.count{font-size:28px;font-weight:800;color:#ffffff}
.state-tag{display:inline-block;padding:4px 10px;border-radius:8px;font-size:18px;font-weight:800;background:rgba(37,99,235,.88);border:1px solid #93c5fd;color:#ffffff}
.state-tag.loaded{background:rgba(22,163,74,.92);border-color:#86efac;color:#ffffff}
.state-tag.empty{background:rgba(234,88,12,.92);border-color:#fed7aa;color:#ffffff}
</style></head><body><main class="shell">
<header class="bar"><div class="tabs"><button class="tab" data-tab="stream">Live Stream</button><button class="tab" data-tab="laps">Lap Counts</button></div><div style="display:flex;align-items:center;gap:8px"><button id="reset-laps" class="reset-btn" type="button">RESET LAPS</button><span id="state-badge" class="badge warn">CONNECTING</span></div></header>
<div class="body">
  <section id="pane-stream" class="pane"><div class="stream-wrap"><img id="cam" alt="Truck detection live stream"><div id="stream-msg" class="stream-msg">Connecting to TruckWatch…</div><div id="stream-overlay" class="stream-overlay"></div></div></section>
  <section id="pane-laps" class="pane laps-pane">
    <table class="laps-table"><thead><tr><th>Level</th><th>Laps</th><th>State</th></tr></thead><tbody id="rows"><tr><td colspan="3">Loading…</td></tr></tbody></table>
  </section>
</div></main>
<script>
const $=id=>document.getElementById(id);
const params=new URLSearchParams(location.search);
let currentTab=(params.get("tab")==="laps"||params.get("tab")==="counts")?"laps":"stream";
function setTab(tab){
  currentTab=(tab==="laps"||tab==="counts")?"laps":"stream";
  document.querySelectorAll(".tab").forEach(b=>b.classList.toggle("active",b.dataset.tab===currentTab));
  $("pane-stream").classList.toggle("active",currentTab==="stream");
  $("pane-laps").classList.toggle("active",currentTab==="laps");
}
document.querySelectorAll(".tab").forEach(b=>{b.onclick=()=>setTab(b.dataset.tab);});
setTab(currentTab);
const basePath=location.pathname.replace(/\/widget\/?$/,"");
let frameLoading=false;
async function pollFrame(){
  if(currentTab==="stream"&&!frameLoading){
    frameLoading=true;
    try{
      const r=await fetch(basePath+"/frame.jpg?t="+Date.now(),{cache:"no-store"});
      if(!r.ok)throw new Error("Stream unavailable");
      const url=URL.createObjectURL(await r.blob());
      const img=$("cam"),prev=img.dataset.url;
      img.src=url;img.dataset.url=url;
      if(prev)URL.revokeObjectURL(prev);
      $("stream-msg").textContent="";
    }catch(_e){$("stream-msg").textContent="Waiting for camera stream…";}
    finally{frameLoading=false;}
  }
  setTimeout(pollFrame,180);
}
async function pollStatus(){
  try{
    const r=await fetch(basePath+"/status",{cache:"no-store"});
    if(!r.ok)throw new Error();
    const s=await r.json();
    const badge=$("state-badge");
    if(s.camera_online){badge.className="badge";badge.textContent="LIVE";}
    else{badge.className="badge warn";badge.textContent="CAMERA OFFLINE";}
    const tbody=$("rows"),overlay=$("stream-overlay");
    tbody.replaceChildren();overlay.replaceChildren();
    for(const [k,v] of Object.entries(s.laps||{})){
      const raw=s.live?.[k]||"";
      const label=({LOADED:"LOADED",EMPTY:"EMPTY","SETUP REQUIRED":"ADJUST ZONE"})[raw]||"WAITING";
      const cls=raw==="LOADED"?" loaded":(raw==="EMPTY"?" empty":"");
      const tr=document.createElement("tr");
      const td1=document.createElement("td");td1.textContent="Level "+k;
      const td2=document.createElement("td");td2.className="count";td2.textContent=v;
      const td3=document.createElement("td");
      const sp=document.createElement("span");sp.className="state-tag"+cls;sp.textContent=label;
      td3.appendChild(sp);
      tr.append(td1,td2,td3);tbody.appendChild(tr);
      const pill=document.createElement("span");pill.className="lvl-pill"+cls;
      pill.textContent="L"+k+": "+label+" ("+v+")";
      overlay.appendChild(pill);
    }
  }catch(_e){
    const badge=$("state-badge");badge.className="badge warn";badge.textContent="OFFLINE";
  }
  setTimeout(pollStatus,600);
}
$("reset-laps").onclick=async()=>{
  const b=$("reset-laps");b.disabled=true;
  try{const r=await fetch(basePath+"/reset",{method:"POST"});if(r.ok)await pollStatus();}
  finally{b.disabled=false;}
};
pollFrame();pollStatus();
</script></body></html>"""
                self.reply(200, widget_body.encode("utf-8"), "text/html; charset=utf-8")
            elif url.path == "/status":
                with lock:
                    raw = previews.get("raw")
                    age = time.monotonic()-raw[0] if raw else None
                    online = age is not None and age < 2
                    live = previews.get("live", {}).copy() if online else {}
                    results = previews.get("results", {}).copy() if online else {}
                self.reply(200, {"laps": store.snapshot(), "live": live, "camera_online": online,
                                 "results": results, "age": round(age,1) if age is not None else None})
            elif url.path == "/frame.jpg":
                with lock:
                    raw = previews.get("raw")
                    frame = previews.get("1-3") if raw and time.monotonic()-raw[0]<2 else None
                if frame is None:
                    self.reply(503, {"error": "Camera unavailable"})
                    return
                ok, jpeg = cv2.imencode(".jpg", frame)
                self.reply(200 if ok else 500, jpeg.tobytes() if ok else {"error": "Encoding failed"}, "image/jpeg" if ok else "application/json")
            elif url.path in ("/calibrate", "/zones", "/capture"):
                if url.path == "/calibrate":
                    self.reply(200, (EDITOR if url.query=="legacy=1" else ZONE_EDITOR).encode(), "text/html; charset=utf-8")
                elif url.path == "/zones":
                    with edit_lock:
                        boxes = zone_boxes()
                        boxes["zones"] = {k: {key: config["levels"][k].get(key) for key in ("roi", "size")}
                                          for k in LEVELS if config["levels"][k].get("roi")}
                        boxes["thresholds"] = {k: config["levels"][k].get("threshold", DEFAULT_LOAD_THRESHOLD) for k in LEVELS}
                        self.reply(200, boxes)
                else:
                    kind = parse_qs(url.query).get("kind", [""])[0]
                    if kind not in ("empty", "loaded", "live"):
                        self.reply(400, {"error": "Invalid capture type"})
                        return
                    with lock:
                        raw = previews.get("raw")
                        frame = raw[1].copy() if raw and time.monotonic()-raw[0] < 3 else None
                    if frame is None:
                        self.reply(503, {"error": "Camera unavailable"})
                        return
                    if kind != "live":
                        with edit_lock:
                            if kind == "empty":
                                captures.clear()
                            elif "empty" not in captures:
                                self.reply(400, {"error": "Capture empty first"})
                                return
                            captures[kind] = frame
                    ok, jpeg = cv2.imencode(".jpg", frame)
                    self.reply(200 if ok else 500, jpeg.tobytes() if ok else {"error": "Encoding failed"}, "image/jpeg" if ok else "application/json")
            else:
                self.reply(404, {"error": "Not found"})
        def do_POST(self):
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            if origin and host and origin != f"http://{host}":
                self.reply(403, {"error": "Invalid request origin."})
                return
            if self.path == "/reset":
                laps = store.reset()
                if token and config.get("api_url"):
                    try:
                        requests.post(
                            config["api_url"].rstrip("/") + "/reset",
                            json={"device_id": config["device_id"]},
                            headers={"X-Device-Token": token},
                            timeout=(2, 4),
                        )
                    except requests.RequestException:
                        pass
                self.reply(200, {"laps": laps})
                return
            if self.path != "/zones":
                self.reply(403, {"error": "Invalid request path."})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request size.")
                data = json.loads(self.rfile.read(length))
                with edit_lock:
                    result = save_zones(data)
                self.reply(200, result)
            except (ValueError, KeyError, TypeError, OSError, cv2.error) as exc:
                self.reply(400, {"error": str(exc)})
    server = ThreadingHTTPServer(("0.0.0.0", net.truck_port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def upload(config, token, totals, states=None):
    response = requests.post(
        config["api_url"],
        json={"device_id": config["device_id"], "laps": totals, **({"truck_states": states} if states is not None else {})},
        headers={"X-Device-Token": token},
        timeout=(3, 5),
    )
    response.raise_for_status()
    return {str(row["level"]): row["count"] for row in response.json()["laps"]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("truck_laps.json"))
    parser.add_argument("--calibrate", action="store_true")
    parser.add_argument("--calibrate-load", action="store_true")
    parser.add_argument("--calibrate-dump", action="store_true")
    parser.add_argument("--preview", action="store_true", help="Show the finish zones. Press Q to quit.")
    args = parser.parse_args()
    config = net.truck_config(json.loads(args.config.read_text()))
    if args.calibrate_load or args.calibrate_dump:
        calibrate_load(config, args.config, dump=args.calibrate_dump)
        return
    if args.calibrate:
        calibrate(config, args.config)
        return
    for level in LEVELS:
        spec = config.setdefault("levels", {}).setdefault(level, {})
        spec["threshold"] = load_threshold(spec.get("threshold", DEFAULT_LOAD_THRESHOLD))
    token = os.getenv("MINEOPS_DEVICE_TOKEN")
    if not token:
        parser.error("Set MINEOPS_DEVICE_TOKEN to the existing MineOps device token.")
    store = LapStore()
    # Reconcile existing server totals before any new crossings are counted.
    try:
        store.merge(upload(config, token, store.snapshot()))
    except (requests.RequestException, ValueError, KeyError) as exc:
        parser.error(f"Cannot synchronize with MineOps at startup: {exc}")

    stop = threading.Event()
    events = Queue(maxsize=1)
    previews = {}
    preview_lock = threading.Lock()
    workers = [threading.Thread(
        target=watch_camera, args=(config, store, stop, previews, preview_lock, events),
        daemon=True
    )]
    if events is not None:
        workers.append(threading.Thread(target=send_loading_events,
                                        args=(config, token, stop, events), daemon=True))
    last_upload = store.snapshot()
    last_states = store.state_snapshot()
    server = start_feed_server(previews, preview_lock, store, config, args.config.resolve(), token=token)
    for worker in workers:
        worker.start()
    next_upload = 0
    try:
        while True:
            now = time.monotonic()
            totals = store.snapshot()
            states = store.state_snapshot()
            if now >= next_upload and (totals != last_upload or states != last_states):
                next_upload = now + .25
                try:
                    store.merge(upload(config, token, totals, states))
                    last_upload = totals
                    last_states = states
                except (requests.RequestException, ValueError, KeyError) as exc:
                    print(f"MineOps upload will retry: {exc}", flush=True)
            if args.preview:
                with preview_lock:
                    frames = previews.copy()
                if "1-3" in frames:
                    cv2.imshow("Truck levels 1–3", frames["1-3"])
                if cv2.waitKey(1) & 0xFF == ord("q"):
                    break
            stop.wait(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        for worker in workers:
            worker.join(timeout=6)
        if previews is not None:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
