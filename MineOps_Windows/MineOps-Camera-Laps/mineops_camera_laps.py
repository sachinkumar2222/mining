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
        cmd = ["ffmpeg", "-loglevel", "error", "-fflags", "nobuffer", "-flags", "low_delay"]
        if transport in ("tcp", "udp"):
            cmd += ["-rtsp_transport", transport]
        cmd += ["-i", url, "-an", "-sn", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "-r", "15", "pipe:1"]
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


ZONE_EDITOR = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Haulage detection</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#141a20;color:#dce6ef;font:14px system-ui}main{max-width:1500px;margin:auto;padding:22px}h1,h2,p{margin:0}h1{font-size:27px;font-weight:550}h2{font-size:16px}p,small{color:#9eafbd;line-height:1.5}.tag{color:#e7b761;letter-spacing:2px;font-size:11px;margin-bottom:6px}.levels,.grid{display:grid;gap:14px;margin-top:18px}.levels{grid-template-columns:repeat(3,1fr)}.grid{grid-template-columns:minmax(0,2.5fr) minmax(240px,1fr)}.card{background:#202932;border:1px solid #36434f;border-radius:10px;padding:16px}.status{display:block;color:#e7b761;font-size:18px;margin:5px 0}.good{color:#64d69b}.count{font-size:24px;font-weight:600}.feed{background:#10151a;border-radius:6px;margin-top:12px;overflow:hidden;min-height:100px;display:grid;place-items:center}canvas{display:block;width:100%;height:auto;touch-action:none;cursor:crosshair}button,input,select{font:inherit;border:1px solid #475665;background:#29343e;color:#dce6ef;border-radius:7px;padding:9px 12px}button{cursor:pointer}button.active,.primary{background:#e7b761;color:#1a2026;border-color:#e7b761}.row{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}label{display:block;color:#a9b9c7;margin:14px 0 5px}input,select{width:100%}#message{margin-top:10px;color:#e7b761;min-height:20px}.hint{margin-top:10px}@media(max-width:760px){.grid,.levels{grid-template-columns:1fr}main{padding:12px}}\n</style>\n<main>\n<a style="float:right;color:#efbe69" href="./">Back to live view</a><div class="tag">MINEOPS · HAULAGE</div><h1>Haulage detection</h1>\n<p>Three levels, three independent load zones and counts.</p>\n<div class="levels" id="cards"></div>\n<div class="grid">\n<section class="card"><h2>Live truck camera</h2><div class="feed"><canvas id="view" width="1280" height="720"></canvas></div><p class="hint" id="feedmsg">Waiting for camera…</p></section>\n<section class="card"><h2>Zone setup</h2>\n<label for="level">Level</label><select id="level"><option value="1">Level 1</option><option value="2">Level 2</option><option value="3">Level 3</option></select>\n<p class="hint">Draw one box around a single lane. Fit one whole truck with a small margin. Keep other lanes and yellow objects outside.</p>\n<div class="row"><button id="move" class="active">Move</button><button id="zone">Draw zone</button></div>\n<button id="freeze">Freeze image</button>\n\n<div class="row"><button id="save" class="primary">Save selected level</button></div>\n<p id="message" role="status"></p><small>Only loaded trucks count. No sample captures required.</small>\n</section></div></main>\n<script>\nconst $=id=>document.getElementById(id);\nconst base=\'\';\nconst canvas=$(\'view\'),ctx=canvas.getContext(\'2d\'),raw=document.createElement(\'canvas\'),rc=raw.getContext(\'2d\');\nlet zones={\'1\':null,\'2\':null,\'3\':null},mode=\'move\',frozen=false,start=null,ready=false,level=\'1\',dirty={};\nfunction msg(s){$(\'message\').textContent=s}\nfunction modeTo(m){mode=m;$(\'move\').classList.toggle(\'active\',m===\'move\');$(\'zone\').classList.toggle(\'active\',m===\'zone\');}\nfunction freeze(v){frozen=v;$(\'freeze\').textContent=v?\'Resume live\':\'Freeze image\'}\nfunction render(){\n if(!ready)return;ctx.drawImage(raw,0,0);const z=zones[level];if(!z)return;\n for(const [rect,color] of [[z.roi,\'#ffb648\']]){\n if(rect){ctx.strokeStyle=color;ctx.lineWidth=Math.max(2,canvas.width/450);ctx.strokeRect(...rect)}}\n}\nfunction point(e){const r=canvas.getBoundingClientRect();return [Math.max(0,Math.min(canvas.width-1,Math.round((e.clientX-r.left)*canvas.width/r.width))),Math.max(0,Math.min(canvas.height-1,Math.round((e.clientY-r.top)*canvas.height/r.height)))]}\n$(\'level\').onchange=()=>{level=$(\'level\').value;modeTo(\'move\');render();msg(\'\')};\n$(\'move\').onclick=()=>modeTo(\'move\');\n$(\'zone\').onclick=()=>modeTo(\'zone\');$(\'freeze\').onclick=()=>freeze(!frozen);\nlet original=null;\ncanvas.onpointerdown=e=>{\n if(!ready||start)return;\n freeze(true); start=point(e); canvas.setPointerCapture(e.pointerId);\n original=zones[level];\n if(mode===\'move\'){\n  if(!original?.roi){modeTo(\'zone\');return}\n  const [x,y,w,h]=original.roi;\n  if(start[0]<x||start[1]<y||start[0]>x+w||start[1]>y+h){start=null;msg(\'Drag inside the amber box, or select Draw zone.\')}\n }\n};\nfunction moved(e){\n const [x,y,w,h]=original.roi,[px,py]=point(e);\n const dx=Math.max(-x,Math.min(raw.width-x-w,px-start[0])),dy=Math.max(-y,Math.min(raw.height-y-h,py-start[1]));\n const shift=([a,b,c,d])=>[a+dx,b+dy,c,d];\n return {...original,roi:shift(original.roi),sample:original.sample?shift(original.sample):null};\n}\nfunction rect(a,b){return [Math.min(a[0],b[0]),Math.min(a[1],b[1]),Math.abs(a[0]-b[0]),Math.abs(a[1]-b[1])]}\ncanvas.onpointermove=e=>{if(!start)return;if(mode==="move"){zones[level]=moved(e);render();return}render();const r=rect(start,point(e));ctx.strokeStyle=mode===\'zone\'?\'#ffb648\':\'#4ade80\';ctx.strokeRect(...r)};\ncanvas.onpointerup=e=>{\n if(!start)return;\n if(mode==="move"){zones[level]=moved(e);start=null;dirty[level]=true;render();msg(\'Position changed. Save selected level.\');return}\n const r=rect(start,point(e));start=null;\n if(r[2]<16||r[3]<16){msg(\'Draw a larger rectangle.\');render();return}\n zones[level]={roi:r,size:[raw.width,raw.height]};dirty[level]=true;render();msg("Save selected level.");\n\n\n\n\n\n\n\n\n\n\n\n\n\n\n\n};\ncanvas.onpointercancel=()=>{if(start)zones[level]=original;start=null;render()};\n$(\'save\').onclick=async()=>{\n const selected=level;const z=zones[level];if(!z?.roi){msg(\'Draw a zone first.\');return}\n\n try{const r=await fetch(\'zones\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify({level,zone:z})});\n const d=await r.json();if(!r.ok)throw Error(d.error||\'Save failed\');dirty[selected]=false;msg(\'Level \'+selected+\' saved.\');if(level===selected){freeze(false);modeTo(\'move\');}\n }catch(e){msg(e.message)}\n};\nfor(const k of [\'1\',\'2\',\'3\']){const c=document.createElement(\'section\');c.className=\'card\';c.innerHTML=\'<small>LEVEL \'+k+\'</small><b class="status" id="s\'+k+\'">Connecting</b><span class="count" id="c\'+k+\'">—</span> <small>laps</small>\';$(\'cards\').append(c)}\nasync function init(){try{const r=await fetch(\'zones\',{cache:\'no-store\'});if(!r.ok)throw Error();const c=await r.json();for(const k of [\'1\',\'2\',\'3\'])if(!dirty[k])zones[k]=c.zones?.[k]||null;render()}catch{setTimeout(init,3000)}}\nasync function poll(){try{const r=await fetch(\'status\',{cache:\'no-store\'});if(!r.ok)throw Error();const d=await r.json();for(const k of [\'1\',\'2\',\'3\']){const s={state:d.live[k],count:d.laps[k]};$(\'s\'+k).textContent=({"LOAD DETECTED":"Load truck","LOAD TRUCK":"Load truck","LOADED":"Load truck","EMPTY TRUCK":"Empty truck","EMPTY":"Empty truck"})[s.state]||\'\';$(\'s\'+k).classList.toggle(\'good\',s.state===\'LOADED\');$(\'c\'+k).textContent=s.count}}catch{}setTimeout(poll,700)}\nasync function imageLoop(){if(!frozen&&!start){try{const r=await fetch(\'capture?kind=live\',{cache:\'no-store\'});if(!r.ok)throw Error();const img=await createImageBitmap(await r.blob());\n if(frozen||start){img.close();setTimeout(imageLoop,250);return}\n if(raw.width!==img.width||raw.height!==img.height){raw.width=canvas.width=img.width;raw.height=canvas.height=img.height}\n rc.drawImage(img,0,0);img.close();ready=true;render();$(\'feedmsg\').textContent=\'Live image · amber = selected zone\';\n }catch{$(\'feedmsg\').textContent=\'Camera unavailable. Check logs/truck-laps.log.\'}}setTimeout(imageLoop,180)}\ninit();poll();imageLoop();\n</script></html>'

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

def classify(crop):
    # Yellow/orange body or pale glare on the toy. Only consider a dark
    # load if it lies between opposing sides of the truck, not beside it.
    b,g,r=np.moveaxis(crop.astype(np.int16),2,0)
    yellow=(r>115)&(g>65)&(g*10>=r*4)&(r*10>=g*8)&(r-b>45)&(g-b>18)
    if yellow.sum()<max(25,yellow.size*.022):return "UNDETECTED",0
    rim=yellow|((r>204)&(g>195)&(b>145))
    yy,xx=np.nonzero(rim)
    if min(np.ptp(xx),np.ptp(yy))<9:return "UNDETECTED",0
    if abs(float(xx.min()+xx.max())/r.shape[1]-1)>.32 or abs(float(yy.min()+yy.max())/r.shape[0]-1)>.32:return "PASSING",0
    # Fill the hull of the rim with directional projection bounds.
    Y,X=np.ogrid[:r.shape[0],:r.shape[1]]
    inside=np.ones_like(rim)
    for u,v in ((1,0),(0,1),(1,1),(1,-1),(2,1),(2,-1),(1,2),(1,-2)):
        p=u*xx+v*yy
        q=u*X+v*Y
        inside&=(q>=p.min()+1)&(q<=p.max()-1)
    pale=(r>228)&(g>220)&(b>170)
    boost=40 if pale.sum()>yellow.sum() else 0
    dark=inside&~rim&(r<152+boost)&(g<162+boost)&(b<170+boost)&(r-g<25)&(r-b<32)
    # Reject sparse specks or thin rail lines.
    m=np.pad(dark.astype(np.int32),2).cumsum(0).cumsum(1)
    dense=(m[4:,4:]-m[:-4,4:]-m[4:,:-4]+m[:-4,:-4])>=13
    score=float(dense.sum()/max(1,inside.sum()))
    if dense.sum()>=25 and score>=.085:return "LOADED",round(score,3)
    return "EMPTY",round(score,3)


def watch_camera(config, store, stop, previews, preview_lock, events):
    levels = config["levels"]
    gates = {level: Gate() for level in LEVELS}
    dump_gate = DumpGate()
    revision = None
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
                    for gate in gates.values():
                        gate.reset()
                    dump_gate.reset()
                dump = config.get("dump_zone", {})
                live = {}
                preview = frame.copy()
                for level in LEVELS:
                    spec = levels[level]
                    gate = gates[level]
                    if not spec.get("roi") or spec.get("size") != [frame.shape[1], frame.shape[0]]:
                        live[level] = "SETUP REQUIRED"
                        gate.reset()
                        continue
                    observation, _ = classify(finish_roi(frame, spec))
                    if gate.update(observation, now):
                        store.count_lap(level)
                    state = gate.display(now)
                    live[level] = state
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
        except (ValueError, cv2.error) as exc:
            print(f"Camera: {exc}", flush=True)
        finally:
            if cap is not None:
                cap.release()
            with preview_lock:
                raw = previews.get("raw")
                if not raw or time.monotonic() - raw[0] > 8:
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

def start_feed_server(previews, lock, store, config, config_path):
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
<header class="topbar"><div class="brand">TruckWatch <span>Haulage · Laps</span></div><div class="topright"><span id="conn" class="pill off">● Connecting…</span><a class="btn primary" href="/calibrate">Adjust Zones</a></div></header>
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
setInterval(refresh,600);refresh();
</script></body></html>"""
                self.reply(200, body.encode(), "text/html; charset=utf-8")
            elif url.path == "/status":
                with lock:
                    live = previews.get("live", {}).copy()
                self.reply(200, {"laps": store.snapshot(), "live": live})
            elif url.path == "/frame.jpg":
                with lock:
                    frame = previews.get("1-3")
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
            if self.path != "/zones" or (origin and host and origin != f"http://{host}"):
                self.reply(403, {"error": "Invalid request origin."})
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
        config.setdefault("levels", {}).setdefault(level, {})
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
    server = start_feed_server(previews, preview_lock, store, config, args.config.resolve())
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
                for level, frame in frames.items():
                    cv2.imshow(f"Truck level {level}", frame)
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
