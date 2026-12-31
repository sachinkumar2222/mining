"""Run a trained stone detector against AMB82 RTSP, with a local browser dashboard."""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mineops_urls as net
import argparse

import csv

from contextlib import contextmanager

from datetime import datetime, timezone, timedelta

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import io

import hashlib

import json

import os

from pathlib import Path

import shutil

import sqlite3

import subprocess

import threading

import time

import traceback

from urllib.parse import urlparse

from urllib.request import urlopen

from uuid import uuid4



# Must precede OpenCV import. A bounded latest-frame reader avoids an inference backlog.

os.environ.setdefault('OPENCV_FFMPEG_CAPTURE_OPTIONS', 'rtsp_transport;tcp')

import cv2

import numpy as np

from detection_core import Presence, crop_bounds



BASE = Path(__file__).resolve().parent





@contextmanager

def database(path):

    connection = sqlite3.connect(path)

    try:

        with connection:

            yield connection

    finally:

        connection.close()





class Camera:

    def __init__(self, source, stop, open_timeout=15000, snapshot_timeout=10, snapshot_interval=.5):

        self.source, self.stop = source, stop

        self.open_timeout = open_timeout
        self.snapshot_timeout = snapshot_timeout
        self.snapshot_interval = snapshot_interval

        self.lock = threading.Lock()

        self.frame, self.received, self.sequence = None, 0.0, 0

        self.online = False



    def snapshot(self):

        with self.lock:

            return self.frame, self.received, self.sequence, self.online



    def run(self):

        while not self.stop.is_set():

            cap = None

            try:

                if self.source.startswith(('http://','https://')):
                    last_snapshot_sequence = None

                    while not self.stop.is_set():

                        with urlopen(self.source, timeout=self.snapshot_timeout) as response:

                            if response.headers.get_content_type()!='image/jpeg':

                                raise RuntimeError('Snapshot endpoint did not return image/jpeg')

                            snapshot_sequence=response.headers.get('X-Frame-Sequence')
                            payload=response.read(8_000_001)

                        if len(payload)>8_000_000:

                            raise RuntimeError('Snapshot exceeds 8 MB')

                        if snapshot_sequence is not None and snapshot_sequence == last_snapshot_sequence:
                            self.stop.wait(self.snapshot_interval)
                            continue
                        frame=cv2.imdecode(np.frombuffer(payload,np.uint8),cv2.IMREAD_COLOR)

                        if frame is None:

                            raise RuntimeError('Snapshot JPEG could not be decoded')

                        last_snapshot_sequence = snapshot_sequence
                        with self.lock:

                            self.frame,self.received=frame,time.monotonic()

                            self.sequence+=1

                            self.online=True

                        self.stop.wait(self.snapshot_interval)

                    break

                if shutil.which('ffmpeg') and str(self.source).lower().startswith(('rtsp://', 'rtsps://')):
                    cmd = ['ffmpeg', '-loglevel', 'error', '-fflags', 'nobuffer', '-flags', 'low_delay',
                           '-rtsp_transport', 'tcp', '-i', self.source, '-an', '-sn',
                           '-f', 'image2pipe', '-vcodec', 'mjpeg', '-q:v', '3', '-r', '15', 'pipe:1']
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                    class _FFCap:
                        def __init__(self, p):
                            self.p = p
                            self.buf = bytearray()
                        def isOpened(self):
                            return self.p is not None and self.p.poll() is None
                        def read(self):
                            while self.isOpened():
                                s = self.buf.find(b'\xff\xd8')
                                if s != -1:
                                    e = self.buf.find(b'\xff\xd9', s + 2)
                                    if e != -1:
                                        jpg = bytes(self.buf[s:e + 2])
                                        del self.buf[:e + 2]
                                        fr = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
                                        if fr is not None:
                                            return True, fr
                                        continue
                                    if s > 0:
                                        del self.buf[:s]
                                elif len(self.buf) > 262144:
                                    self.buf.clear()
                                chunk = self.p.stdout.read(32768)
                                if not chunk:
                                    return False, None
                                self.buf.extend(chunk)
                            return False, None
                        def release(self):
                            if self.p is not None:
                                try:
                                    self.p.terminate()
                                    self.p.wait(timeout=2)
                                except Exception:
                                    self.p.kill()
                                self.p = None
                    cap = _FFCap(proc)
                else:
                    cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG,

                        [cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, self.open_timeout, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 10000])

                if not cap.isOpened():
                    raise RuntimeError('RTSP connection failed')

                while not self.stop.is_set():

                    okay, frame = cap.read()

                    if not okay:

                        raise RuntimeError('RTSP stream interrupted')

                    with self.lock:

                        self.frame, self.received = frame, time.monotonic()

                        self.sequence += 1

                        self.online = True

            except Exception as exc:

                print(f'Camera: {exc}. Retrying...')

            finally:

                with self.lock:

                    self.online = False

                if cap is not None:

                    cap.release()

            self.stop.wait(1)






WHITE_STONE_THRESHOLD = .90


def validate_stone_outline(points):
    if not isinstance(points, list) or not 3 <= len(points) <= 512:
        raise ValueError('Draw an enclosed area with 3 to 512 points.')
    for point in points:
        if (not isinstance(point, list) or len(point) != 2 or
                any(type(value) not in (float, int) or not 0 <= value <= 1 for value in point)):
            raise ValueError('Outline coordinates must be inside the camera frame.')
    pixels = np.rint(np.asarray(points) * (1280, 720)).astype(np.int32)
    mask = np.zeros((720, 1280), dtype=np.uint8)
    cv2.fillPoly(mask, [pixels], 255)
    if cv2.countNonZero(mask) < 32:
        raise ValueError('Draw a larger inspection area.')
    return points


def stone_outline_pixels(points, width, height):
    return np.rint(np.asarray(points) * (width - 1, height - 1)).astype(np.int32)


def outline_bounds(points):
    xs, ys = zip(*points)
    return [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]

def white_stone_boxes(view, x0, y0, width, height, outline=None):
    if outline is None:
        outline = [(478/1280, 515/720), (870/1280, 405/720),
                   (874/1280, 422/720), (482/1280, 529/720)]
    polygon = stone_outline_pixels(outline, width, height) - (x0, y0)
    mask = np.zeros(view.shape[:2], dtype=np.uint8)
    cv2.fillPoly(mask, [polygon.astype(np.int32)], 255)
    bright = view.min(axis=2)
    spread = view.max(axis=2) - bright
    local = cv2.GaussianBlur(bright, (0, 0), 4)
    contrast = bright.astype(np.int16) - local
    candidates = ((mask > 0) & (bright >= 115) & (spread <= 48) &
                  (contrast >= 18)).astype(np.uint8)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(candidates, connectivity=8)
    area_scale = width * height / (1280 * 720)
    detections = []
    for label, (x, y, w, h, area) in enumerate(stats[1:], start=1):
        if not (max(2, 4 * area_scale) <= area <= 100 * area_scale and w >= 2 and h >= 2):
            continue
        region = np.s_[y:y+h, x:x+w]
        peak = int(bright[region][labels[region] == label].max())
        if peak / 255 >= WHITE_STONE_THRESHOLD:
            detections.append(((int(x), int(y), int(x+w), int(y+h)), None))
    return detections


class Detector:

    def __init__(self, args):

        self.args, self.stop = args, threading.Event()

        if args.white_belt:
            self.model = None
        elif args.model.suffix.lower()=='.weights':

            from darknet_model import DarknetModel

            self.model = DarknetModel(args.model, getattr(args,'cfg',None), getattr(args,'names',None))

        else:

            from ultralytics import YOLO

            self.model = YOLO(str(args.model))

        names = self.model.names if self.model is not None else ['stone']

        items = names.items() if isinstance(names, dict) else enumerate(names)

        self.stone_ids = [int(i) for i, name in items if str(name).lower().strip() == 'stone']

        if not self.stone_ids:

            raise ValueError('The model has no stone class. Use your trained best.pt, not generic pretrained weights.')

        self.camera = Camera(getattr(args,'snapshot_url',None) or args.rtsp, self.stop, getattr(args,'open_timeout',15000), getattr(args,'snapshot_timeout',10), getattr(args,'snapshot_interval',.5))

        self.lock = threading.Lock()

        self.roi = [0.0, 0.0, 1.0, 1.0]

        self.stone_outline = None
        if args.roi_file.exists():

            saved_area = json.loads(args.roi_file.read_text())
            self.roi = saved_area['roi']
            if saved_area.get('outline') is not None:
                self.stone_outline = validate_stone_outline(saved_area['outline'])

            crop_bounds(self.roi, 1280, 720)

        self.revision = 0

        self.annotated, self.jpeg = None, None

        self.status = {'state':'unknown', 'message':'Connecting to camera', 'confidence':None,

                       'last_result':None, 'event_id':None, 'inference_ms':None, 'roi':self.roi}

        args.output.mkdir(parents=True, exist_ok=True)

        self.db = args.output/'events.sqlite3'

        with database(self.db) as conn:

            conn.execute('CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, utc TEXT NOT NULL, confidence REAL NOT NULL, image TEXT NOT NULL, roi TEXT NOT NULL)')

            existing={row[1] for row in conn.execute('PRAGMA table_info(events)')}

            for name,kind in [('raw_image','TEXT'),('receipt_to_detection_ms','REAL'),('confirmation_ms','REAL'),('inference_ms','REAL'),('boxes','TEXT'),('frame_width','INTEGER'),('frame_height','INTEGER'),('source_mode','TEXT')]:

                if name not in existing:conn.execute(f'ALTER TABLE events ADD COLUMN {name} {kind}')

            conn.execute('CREATE TABLE IF NOT EXISTS feedback (id TEXT PRIMARY KEY, utc TEXT NOT NULL, kind TEXT NOT NULL, event_id TEXT, image TEXT NOT NULL, roi TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)')

        (args.output/'feedback').mkdir(exist_ok=True)



    def set_roi(self, roi, outline=None):
        crop_bounds(roi, 1280, 720)
        with self.lock:
            self.args.roi_file.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({'roi': list(roi), 'outline': outline}, indent=2)
            temp = self.args.roi_file.with_suffix('.tmp')
            temp.write_text(payload)
            try:
                temp.replace(self.args.roi_file)
            except OSError as exc:
                if exc.errno != 16:
                    raise
                self.args.roi_file.write_text(payload)
                temp.unlink(missing_ok=True)
            self.roi = list(roi)
            self.stone_outline = outline
            self.revision += 1
            self.status.update(state='unknown', message='Capture area changed; waiting for fresh detections',
                               last_result=None, roi=self.roi)



    def events(self):

        with database(self.db) as conn:

            conn.row_factory = sqlite3.Row

            return [dict(row) for row in conn.execute('SELECT * FROM events ORDER BY utc DESC LIMIT 1000')]


    def event_summary(self):

        ist = timezone(timedelta(hours=5, minutes=30))

        today = datetime.now(ist).date()

        start_utc = datetime.combine(today, datetime.min.time(), tzinfo=ist).astimezone(timezone.utc).isoformat()

        end_utc = (datetime.combine(today, datetime.min.time(), tzinfo=ist) + timedelta(days=1)).astimezone(timezone.utc).isoformat()

        with database(self.db) as conn:

            count, latest, today_count = conn.execute(
                'SELECT COUNT(*), MAX(utc), SUM(CASE WHEN utc>=? AND utc<? THEN 1 ELSE 0 END) FROM events',
                (start_utc, end_utc)
            ).fetchone()

            conn.row_factory = sqlite3.Row

            events = [dict(row) for row in conn.execute('SELECT * FROM events ORDER BY utc DESC LIMIT 100')]

            state = self.current_status()

            return {'event_count': count, 'today_count': today_count or 0, 'latest_at': latest,
                    'latest_event': events[0] if events else None, 'events': events,
                    **{key: state.get(key) for key in ('state', 'message', 'confidence', 'inference_ms',
                       'frame_age_seconds', 'source_mode', 'source_host', 'transport', 'camera_online',
                       'model_name', 'device', 'confidence_threshold', 'confirmation_frames',
                       'clear_seconds', 'white_threshold', 'roi_pixels', 'roi_warning')}}



    def feedback(self):

        with database(self.db) as conn:

            conn.row_factory=sqlite3.Row

            return [dict(row) for row in conn.execute('SELECT * FROM feedback ORDER BY utc DESC LIMIT 1000')]



    def record_feedback(self, kind, event_id=None):

        if kind not in ('false_alarm','missed_stone'):

            raise ValueError('Choose false_alarm or missed_stone')

        if kind=='false_alarm':

            with database(self.db) as conn:

                conn.row_factory=sqlite3.Row

                row=conn.execute('SELECT * FROM events WHERE id=?',(event_id,)).fetchone()

            if not row:raise ValueError('Detection event not found')

            if not row['raw_image']:

                raise ValueError('This older event has no original frame. Use a new detection event for retraining feedback.')

            original=cv2.imread(str(self.args.output/row['raw_image']))

            roi=json.loads(row['roi'])

            if original is None:raise ValueError('Original event picture is unavailable')

        else:

            original,received,_,online=self.camera.snapshot()

            if original is None or not online or time.monotonic()-received>self.args.stale:

                raise ValueError('No fresh camera image available. Reconnect before saving a missed stone.')

            with self.lock:roi=list(self.roi)

        x0,y0,x1,y1=crop_bounds(roi,original.shape[1],original.shape[0])

        crop=original[y0:y1,x0:x1]

        okay,payload=cv2.imencode('.jpg',crop,[cv2.IMWRITE_JPEG_QUALITY,95])

        if not okay:raise ValueError('Could not encode the feedback picture')

        digest=hashlib.sha256(payload.tobytes()+kind.encode()).hexdigest()

        with database(self.db) as conn:

            old=conn.execute('SELECT id FROM feedback WHERE digest=?',(digest,)).fetchone()

            if old:return {'saved':False,'id':old[0],'message':'This feedback image is already saved.'}

            identity=uuid4().hex

            name=f'feedback/{identity}.jpg'

            (self.args.output/name).write_bytes(payload.tobytes())

            conn.execute('INSERT INTO feedback VALUES (?,?,?,?,?,?,?)',(identity,datetime.now(timezone.utc).isoformat(),kind,event_id,name,json.dumps(roi),digest))

        return {'saved':True,'id':identity,'message':'Original image saved for human review and labeling. No automatic training was started.'}



    def current_status(self):

        with self.lock:

            state = dict(self.status)

        camera_frame, received, _, online = self.camera.snapshot()

        now = time.monotonic()

        if not online or now-received > self.args.stale or state['last_result'] is None or now-state['last_result'] > self.args.stale:

            state.update(state='unknown', message='Camera or inference unavailable / delayed', confidence=None)

        state['frame_age_seconds'] = round(now-received, 2) if received else None
        state['roi_pixels']=None
        state['roi_warning']=''
        if camera_frame is not None:
            rx0,ry0,rx1,ry1=crop_bounds(state['roi'],camera_frame.shape[1],camera_frame.shape[0])
            width,height=rx1-rx0,ry1-ry0
            state['roi_pixels']=[width,height]
            if width<160 or height<100:
                state['roi_warning']='Inspection area is very tight. Include surrounding conveyor for more consistent detection.'


        snapshot_url=getattr(self.args,'snapshot_url',None)

        source=snapshot_url or self.args.rtsp

        parsed=urlparse(source)

        state['source_mode']='HTTP snapshots' if snapshot_url else 'RTSP stream'

        state['source_host']=parsed.hostname or 'Camera'

        state['transport']='HTTP JPEG' if snapshot_url else getattr(self.args,'transport','tcp').upper()

        state['camera_online']=bool(online and now-received <= self.args.stale)

        state['model_name']='White belt marks (OpenCV)' if self.args.white_belt else self.args.model.name

        state['device']='CPU  ·  OpenCV' if self.args.model.suffix.lower()=='.weights' else self.args.device

        state['confidence_threshold']=0.925 if self.args.white_belt else self.args.confidence

        state['confirmation_frames']=self.args.confirm_frames

        state['clear_seconds']=self.args.clear_seconds

        state.pop('last_result', None)

        state['white_threshold'] = WHITE_STONE_THRESHOLD if self.args.white_belt else None
        return state



    def infer(self):

        presence = Presence(self.args.confirm_frames, self.args.clear_seconds)

        last_seq, seen_revision = -1, -1

        candidate_received = None

        while not self.stop.is_set():

            frame, received, sequence, online = self.camera.snapshot()

            with self.lock:

                roi, revision = list(self.roi), self.revision
                outline = self.stone_outline

            if revision != seen_revision:

                presence.reset()

                seen_revision = revision

            if frame is None or not online or time.monotonic()-received > self.args.stale:

                presence.reset()

                with self.lock:

                    self.status.update(state='unknown', message='Camera unavailable; reconnecting', last_result=None)

                self.stop.wait(.1)

                continue

            if sequence == last_seq:

                self.stop.wait(.02)

                continue

            last_seq = sequence

            try:

                x0,y0,x1,y1 = crop_bounds(roi, frame.shape[1], frame.shape[0])

                view = frame[y0:y1,x0:x1]

                started = time.monotonic()

                if self.args.white_belt:
                    detections = white_stone_boxes(view, x0, y0, frame.shape[1], frame.shape[0], outline)
                else:
                    result = self.model.predict(view, conf=self.args.confidence, classes=self.stone_ids,
                                                imgsz=self.args.imgsz, device=self.args.device, verbose=False)[0]
                    boxes = result.boxes
                    detections = list(zip(boxes.xyxy.cpu().tolist(), boxes.conf.cpu().tolist())) if boxes is not None else []
                now = time.monotonic()

                _, latest_received, _, latest_online = self.camera.snapshot()

                if not latest_online or now-received > self.args.stale or now-latest_received > self.args.stale:

                    presence.reset()

                    with self.lock:

                        self.status.update(state='unknown', message='Inference too slow or stream delayed; lower image size or use GPU', last_result=None)

                    continue

                with self.lock:

                    if revision != self.revision:

                        presence.reset()

                        continue

                count = len(detections)
                valid_scores = [float(score) for _, score in detections if score is not None]
                confidence = max(valid_scores) if valid_scores else None

                if count and presence.hits==0:candidate_received=received

                if not count:candidate_received=None

                state, event = presence.observe(count > 0, now)

                positions=[]

                annotated = frame.copy()


                if count:

                    for box, score in detections:

                        a,b,c,d = [round(v) for v in box]

                        positions.append({'x1':a+x0,'y1':b+y0,'x2':c+x0,'y2':d+y0,'center_x':round((a+c)/2+x0),'center_y':round((b+d)/2+y0),'confidence':float(score) if score is not None else None})

                        cv2.rectangle(annotated,(a+x0,b+y0),(c+x0,d+y0),(0,0,255),2)

                        cv2.putText(annotated,'stone' if self.args.white_belt else f'stone {score:.2f}',(a+x0,max(20,b+y0-5)),cv2.FONT_HERSHEY_SIMPLEX,.6,(0,0,255),2)

                event_id = None

                if event:

                    event_id = uuid4().hex

                    stamp = datetime.now(timezone.utc).isoformat()

                    name = f'{event_id}.jpg'

                    if not cv2.imwrite(str(self.args.output/name),annotated):

                        raise OSError('Could not save event image')

                    raw_name=f'{event_id}.raw.jpg'

                    if not cv2.imwrite(str(self.args.output/raw_name),frame,[cv2.IMWRITE_JPEG_QUALITY,95]):

                        raise OSError('Could not save original event image')

                    with database(self.db) as conn:

                        conn.execute('INSERT INTO events(id,utc,confidence,image,roi,raw_image,receipt_to_detection_ms,confirmation_ms,inference_ms,boxes,frame_width,frame_height,source_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',

                            (event_id,stamp,confidence if confidence is not None else 0.0,name,json.dumps(roi),raw_name,round((now-received)*1000,1),round((now-(candidate_received or received))*1000,1),round((now-started)*1000,1),json.dumps(positions),frame.shape[1],frame.shape[0],'HTTP snapshots' if getattr(self.args,'snapshot_url',None) else 'RTSP stream'))

                    print(f'WHITE BELT MARK: event {event_id}' if self.args.white_belt else f'STONE PRESENT: confidence {confidence:.2f}; event {event_id}')

                okay, encoded = cv2.imencode('.jpg',annotated,[cv2.IMWRITE_JPEG_QUALITY,85])

                with self.lock:

                    if revision != self.revision:

                        continue

                    self.annotated = annotated

                    self.jpeg = encoded.tobytes() if okay else None

                    self.status.update(state=state,message='Oversize stone detected' if state=='present' else 'Normal stone present' if state=='absent' else 'Confirming camera observations',

                        confidence=confidence,last_result=now,inference_ms=round((now-started)*1000),roi=roi)

                    if event_id:

                        self.status['event_id']=event_id

            except Exception as exc:

                presence.reset()

                with self.lock:

                    self.status.update(state='unknown',message=f'Detection error: {exc}',last_result=None)

                print(f'Detection error: {exc}', flush=True)

                traceback.print_exc()

                self.stop.wait(1)





WIDGET_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>StoneWatch Widget</title><style>
*{box-sizing:border-box}
html,body{width:100%;height:100%;margin:0;padding:0;background:transparent !important;color:#f8fafc;font:20px/1.3 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;overflow:hidden;display:flex;align-items:center;justify-content:center}
.shell{width:72%;height:72%;min-width:440px;min-height:320px;display:flex;flex-direction:column;background:rgba(15,23,42,.62);backdrop-filter:blur(14px) saturate(160%);-webkit-backdrop-filter:blur(14px) saturate(160%);border:1px solid rgba(148,163,184,.38);border-radius:16px;overflow:hidden;box-shadow:0 10px 28px rgba(0,0,0,.45)}
.bar{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;border-bottom:1px solid rgba(255,255,255,.14);flex-shrink:0}
.tabs{display:flex;gap:8px}
.tab{border:1px solid rgba(255,255,255,.22);background:rgba(255,255,255,.08);color:#cbd5e1;border-radius:10px;padding:7px 14px;font-size:20px;font-weight:800;letter-spacing:.03em;cursor:pointer;text-transform:uppercase}
.tab.active{background:#f8fafc;color:#0f172a;border-color:#f8fafc}
.badge{padding:5px 12px;border-radius:999px;font-size:18px;font-weight:800;letter-spacing:.03em;text-transform:uppercase;background:rgba(34,197,94,.22);color:#86efac;border:1px solid rgba(34,197,94,.45);white-space:nowrap}
.badge.alert{background:rgba(239,68,68,.28);color:#fecaca;border-color:rgba(239,68,68,.65)}
.badge.warn{background:rgba(245,158,11,.22);color:#fde68a;border-color:rgba(245,158,11,.45)}
.body{flex:1;min-height:0;position:relative;display:flex;flex-direction:column}
.pane{flex:1;min-height:0;display:none;flex-direction:column}
.pane.active{display:flex}
.stream-wrap{flex:1;min-height:0;background:#090d16;display:flex;align-items:center;justify-content:center;position:relative}
.stream-wrap img{width:100%;height:100%;object-fit:contain;display:block}
.stream-msg{position:absolute;inset:auto 12px 12px 12px;text-align:center;font-size:20px;font-weight:700;color:#e2e8f0;text-shadow:0 1px 4px #000}
.alerts-pane{padding:10px 12px;overflow:hidden}
.list{flex:1;min-height:0;overflow-y:auto;display:flex;flex-direction:column;gap:8px;padding-right:2px}
.hist-table{width:100%;border-collapse:collapse;font-size:20px}
.hist-table th{text-align:left;padding:8px 10px;font-size:15px;font-weight:800;color:#94a3b8;text-transform:uppercase;border-bottom:1px solid rgba(255,255,255,.16);position:sticky;top:0;background:rgba(15,23,42,.92)}
.hist-table td{padding:9px 10px;font-size:20px;font-weight:600;color:#f8fafc;border-bottom:1px solid rgba(255,255,255,.1);white-space:nowrap}
.hist-table td.id{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#cbd5e1}
.inspect-btn{border:0;border-radius:999px;background:#f8fafc;color:#0f172a;padding:6px 14px;font-size:16px;font-weight:800;cursor:pointer;white-space:nowrap}
.inspect-btn:hover{filter:brightness(.92)}
.modal{position:absolute;inset:0;z-index:20;background:rgba(9,13,22,.94);display:none;flex-direction:column;padding:12px 14px;gap:8px}
.modal.open{display:flex}
.modal-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-shrink:0}
.modal-head strong{font-size:20px;font-weight:800;letter-spacing:.03em;color:#f8fafc}
.close-btn{border:1px solid rgba(255,255,255,.25);background:rgba(255,255,255,.1);color:#f8fafc;border-radius:8px;width:34px;height:34px;font-size:20px;font-weight:800;cursor:pointer;line-height:1}
.modal-img{flex:1;min-height:0;width:100%;object-fit:contain;border-radius:10px;background:#000}
.modal-meta{font-size:16px;color:#cbd5e1;flex-shrink:0}
.empty{margin:auto;color:#cbd5e1;font-size:20px;text-align:center}
</style></head><body><main class="shell">
<header class="bar"><div class="tabs"><button class="tab" data-tab="stream">Live Stream</button><button class="tab" data-tab="history" id="hist-tab">Detection History</button></div><span id="state-badge" class="badge warn">CONNECTING</span></header>
<div class="body">
  <section id="pane-stream" class="pane"><div class="stream-wrap"><img id="cam" alt="Stone detection live stream"><div id="stream-msg" class="stream-msg">Connecting to StoneWatch…</div></div></section>
  <section id="pane-history" class="pane alerts-pane">
    <div id="hist-list" class="list"><div class="empty">Loading history…</div></div>
  </section>
  <div id="inspect-modal" class="modal">
    <div class="modal-head"><strong id="inspect-title">DETECTION</strong><button id="inspect-close" class="close-btn" type="button">×</button></div>
    <img id="inspect-img" class="modal-img" alt="Detection capture">
    <div id="inspect-meta" class="modal-meta"></div>
  </div>
</div></main>
<script>
const $=id=>document.getElementById(id);
const params=new URLSearchParams(location.search);
let currentTab=(params.get("tab")==="history"||params.get("tab")==="alerts")?"history":"stream";
function setTab(tab){
  currentTab=(tab==="history"||tab==="alerts")?"history":"stream";
  document.querySelectorAll(".tab").forEach(b=>b.classList.toggle("active",b.dataset.tab===currentTab));
  $("pane-stream").classList.toggle("active",currentTab==="stream");
  $("pane-history").classList.toggle("active",currentTab==="history");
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
  setTimeout(pollFrame,160);
}
function fmtIst(utc){
  try{return new Date(utc).toLocaleString("en-IN",{timeZone:"Asia/Kolkata",day:"2-digit",month:"short",hour:"2-digit",minute:"2-digit",second:"2-digit",hour12:false});}catch{return utc||"";}
}
let latestEvents=[];
function openInspect(idx){
  const e=latestEvents[idx];if(!e||!e.image)return;
  $("inspect-title").textContent="DETECTION "+String(e.id||"").slice(0,8).toUpperCase();
  $("inspect-img").src=basePath+"/evidence/"+encodeURIComponent(e.image);
  $("inspect-meta").textContent=fmtIst(e.utc)+" IST · confidence "+Math.round(Number(e.confidence||0)*100)+"% · receipt to detection "+(e.receipt_to_detection_ms??"—")+" ms · confirmation "+(e.confirmation_ms??"—")+" ms";
  $("inspect-modal").classList.add("open");
}
$("inspect-close").onclick=()=>{$("inspect-modal").classList.remove("open");};
async function pollInfo(){
  try{
    const [stR,evR]=await Promise.all([
      fetch(basePath+"/status",{cache:"no-store"}),
      fetch(basePath+"/events",{cache:"no-store"})
    ]);
    if(stR.ok){
      const st=await stR.json();
      const badge=$("state-badge");
      if(st.state==="present"||st.state==="stone"){
        badge.className="badge alert";badge.textContent="STONE DETECTED";
      }else if(st.state==="unknown"){
        badge.className="badge warn";badge.textContent="OFFLINE / STALE";
      }else{
        badge.className="badge";badge.textContent="PROCESSING · LIVE";
      }
    }
    if(evR.ok){
      const evs=await evR.json();
      latestEvents=evs.slice(0,50);
      $("hist-tab").textContent="Detection History ("+evs.length+")";
      const list=$("hist-list");
      if(!evs.length){list.innerHTML='<div class="empty">No detection history yet.</div>';}
      else{
        list.innerHTML='<table class="hist-table"><thead><tr><th>ID</th><th>Time · IST</th><th>Observation</th><th>Conf</th><th>Evidence</th></tr></thead><tbody>'+
          latestEvents.map((e,i)=>'<tr><td class="id">'+String(e.id||"").slice(0,8).toUpperCase()+'</td><td>'+fmtIst(e.utc)+'</td><td>Stone appearance</td><td>'+Math.round(Number(e.confidence||0)*100)+'%</td><td><button class="inspect-btn" type="button" onclick="openInspect('+i+')">INSPECT CAPTURE</button></td></tr>').join("")+
          '</tbody></table>';
      }
    }
  }catch(_e){}
  setTimeout(pollInfo,1200);
}
pollFrame();pollInfo();
</script></body></html>""".encode("utf-8")


def server_for(detector):

    class Handler(BaseHTTPRequestHandler):

        def send(self, data, kind='application/json', status=200):

            self.send_response(status)

            self.send_header('Content-Type',kind)

            self.send_header('Content-Length',str(len(data)))

            self.send_header('Cache-Control','no-store')

            self.send_header('X-Content-Type-Options','nosniff')

            self.end_headers()

            try:

                self.wfile.write(data)

            except (BrokenPipeError,ConnectionResetError):

                pass



        def do_GET(self):

            path=urlparse(self.path).path

            if path=='/':

                self.send((BASE/'dashboard.html').read_bytes(),'text/html; charset=utf-8')

            elif path in ('/widget', '/widget/'):

                self.send(WIDGET_HTML,'text/html; charset=utf-8')

            elif path=='/stone-edit-frame.jpg':
                frame, received, _, online = detector.camera.snapshot()
                if frame is None or not online or time.monotonic()-received > detector.args.stale:
                    return self.send(b'No current camera frame', 'text/plain', 503)
                ok, encoded = cv2.imencode('.jpg', frame)
                self.send(encoded.tobytes(), 'image/jpeg') if ok else self.send(b'JPEG encoding failed', 'text/plain', 503)
            elif path=='/stone-area':
                with detector.lock:
                    points = detector.stone_outline
                    x, y, w, h = detector.roi
                self.send(json.dumps(points or [[x,y],[x+w,y],[x+w,y+h],[x,y+h]]).encode())
            elif path=='/status':

                self.send(json.dumps(detector.current_status(),allow_nan=False).encode())

            elif path=='/events':

                self.send(json.dumps(detector.events()).encode())

            elif path=='/stats':

                self.send(json.dumps(detector.event_summary(),allow_nan=False).encode())

            elif path=='/feedback':

                self.send(json.dumps(detector.feedback()).encode())

            elif path=='/events.csv':

                output=io.StringIO();writer=csv.writer(output);writer.writerow(['id','utc','confidence','image','roi','receipt_to_detection_ms','confirmation_ms','inference_ms','boxes','source_mode'])

                for row in detector.events():writer.writerow([row[k] for k in ['id','utc','confidence','image','roi','receipt_to_detection_ms','confirmation_ms','inference_ms','boxes','source_mode']])

                self.send(output.getvalue().encode(),'text/csv')

            elif path=='/frame.jpg':

                with detector.lock:data=detector.jpeg

                self.send(data or b'No processed image yet','image/jpeg' if data else 'text/plain',200 if data else 503)

            elif path.startswith('/evidence/'):

                name=path.rsplit('/',1)[-1]

                if len(name)!=36 or not name.endswith('.jpg') or any(c not in '0123456789abcdef' for c in name[:-4]):

                    return self.send(b'Not found','text/plain',404)

                file=detector.args.output/name

                self.send(file.read_bytes(),'image/jpeg') if file.exists() else self.send(b'Not found','text/plain',404)

            else:self.send(b'Not found','text/plain',404)



        def do_POST(self):

            expected=f'http://{self.headers.get("Host","")}'

            if self.headers.get('Origin')!=expected:

                return self.send(b'{"error":"Request origin is not allowed"}',status=403)

            path = urlparse(self.path).path
            if path not in ('/feedback', '/stone-area'):

                return self.send(b'{"error":"Not found"}',status=404)

            try:

                length=int(self.headers.get('Content-Length','0'))

                limit = 32768 if path == '/stone-area' else 4096
                if not 0 < length <= limit: raise ValueError('Invalid request length')

                body=json.loads(self.rfile.read(length))

                if path == '/stone-area':
                    if not detector.args.white_belt:
                        raise ValueError('Start MineOps in white-belt mode to save this area.')
                    outline = validate_stone_outline(body)
                    detector.set_roi(outline_bounds(outline), outline)
                    return self.send(b'{"saved":true}')
                result=detector.record_feedback(body.get('kind'),body.get('event_id'))

                self.send(json.dumps(result).encode())

            except (ValueError,OSError,sqlite3.Error) as exc:

                self.send(json.dumps({'error':str(exc)}).encode(),status=400)



        def log_message(self,*args):pass

    return ThreadingHTTPServer((os.environ.get('MINEOPS_BIND_HOST','127.0.0.1'),detector.args.port),Handler)





def preview(detector):

    window='Stone detector - drag box to move, corners to resize'

    drag=None;start=None;original=None;display_shape=None

    def mouse(event,x,y,flags,param):

        nonlocal drag,start,original

        frame,_,_,_=detector.camera.snapshot()

        if event==cv2.EVENT_LBUTTONUP and drag:

            drag=None

            with detector.lock: saved_roi=list(detector.roi)

            detector.set_roi(saved_roi)

            return

        if frame is None or y<55:return

        ih,iw=frame.shape[:2];scale=iw/960

        px=max(0,min(iw-1,round(x*scale)));py=max(0,min(ih-1,round((y-55)*scale)))

        with detector.lock:roi=list(detector.roi)

        x0,y0,x1,y1=crop_bounds(roi,iw,ih)

        if event==cv2.EVENT_LBUTTONDOWN:

            for name,(cx,cy) in {'tl':(x0,y0),'tr':(x1,y0),'bl':(x0,y1),'br':(x1,y1)}.items():

                if abs(cx-px)<16*scale and abs(cy-py)<16*scale:drag=name;break

            else:

                if x0<=px<=x1 and y0<=py<=y1:drag='move'

            start=(px,py);original=(x0,y0,x1,y1)

        elif event==cv2.EVENT_MOUSEMOVE and drag and original:

            left,top,right,bottom=original;dx,dy=px-start[0],py-start[1]

            if drag=='move':

                w,h=right-left,bottom-top;left=max(0,min(iw-w,left+dx));top=max(0,min(ih-h,top+dy));right,bottom=left+w,top+h

            else:

                if 'l' in drag:left=max(0,min(right-24,left+dx))

                if 'r' in drag:right=min(iw,max(left+24,right+dx))

                if 't' in drag:top=max(0,min(bottom-24,top+dy))

                if 'b' in drag:bottom=min(ih,max(top+24,bottom+dy))

            # In-memory updates invalidate current inference. Persist on release.

            with detector.lock:

                detector.roi=[left/iw,top/ih,(right-left)/iw,(bottom-top)/ih]

                detector.revision+=1

                detector.status['last_result']=None

        elif event==cv2.EVENT_LBUTTONUP and drag:

            drag=None

            detector.set_roi(roi)

    cv2.namedWindow(window,cv2.WINDOW_AUTOSIZE)

    cv2.setMouseCallback(window,mouse)

    try:

        while not detector.stop.is_set():

            frame,_,_,_=detector.camera.snapshot()

            if frame is None:

                canvas=np.zeros((595,960,3),np.uint8)

            else:

                ih,iw=frame.shape[:2];height=round(ih*960/iw)

                canvas=np.zeros((height+55,960,3),np.uint8)

                with detector.lock:roi=list(detector.roi)

                x0,y0,x1,y1=crop_bounds(roi,iw,ih)

                picture=cv2.resize(frame,(960,height))

                scale=960/iw

                a,b,c,d=[round(v*scale) for v in (x0,y0,x1,y1)]

                cv2.rectangle(picture,(a,b),(c,d),(0,255,255),2)

                for cx,cy in [(a,b),(c,b),(a,d),(c,d)]:cv2.rectangle(picture,(cx-6,cy-6),(cx+6,cy+6),(0,255,255),-1)

                canvas[55:]=picture

            state=detector.current_status()

            cv2.putText(canvas,f"{state['state'].upper()} | R: centered box | F: full frame | Q: stop",(12,34),cv2.FONT_HERSHEY_SIMPLEX,.65,(0,255,255),1)

            cv2.imshow(window,canvas)

            key=cv2.waitKey(20)&255

            if key in (ord('q'),27) or cv2.getWindowProperty(window,cv2.WND_PROP_VISIBLE)<1:break

            if key==ord('r'):detector.set_roi([.2,.2,.6,.6])

            if key==ord('f'):detector.set_roi([0,0,1,1])

    finally:cv2.destroyAllWindows()





def main():

    parser=argparse.ArgumentParser(description=__doc__)

    parser.add_argument('--rtsp',default=net.cams['stone'])

    parser.add_argument('--transport',choices=['tcp','udp'],default='tcp')

    parser.add_argument('--open-timeout',type=int,default=15000,help='RTSP open timeout in milliseconds')

    parser.add_argument('--snapshot-url',help='Optional HTTP JPEG source instead of RTSP')
    parser.add_argument('--snapshot-timeout',type=float,default=10,help='HTTP snapshot timeout in seconds')
    parser.add_argument('--snapshot-interval',type=float,default=.5,help='Pause between snapshot downloads in seconds')

    parser.add_argument('--model',type=Path,default=BASE/'stone-yolov4-tiny.weights' if (BASE/'stone-yolov4-tiny.weights').is_file() else BASE/'best.pt')

    parser.add_argument('--cfg',type=Path,help='Darknet cfg; defaults to the weights file with .cfg extension')

    parser.add_argument('--names',type=Path,help='Darknet class names; defaults to obj.names beside weights')

    parser.add_argument('--output',type=Path,default=BASE/'events')

    parser.add_argument('--roi-file',type=Path,default=BASE/'roi.json')

    parser.add_argument('--confidence',type=float,default=.5)

    parser.add_argument('--confirm-frames',type=int,default=2)

    parser.add_argument('--clear-seconds',type=float,default=1.0)

    parser.add_argument('--stale',type=float,default=3.0)

    parser.add_argument('--imgsz',type=int,default=416)

    parser.add_argument('--device',default='cpu',help='cpu, or 0 for a supported NVIDIA GPU')

    parser.add_argument('--port',type=int,default=net.stone_port)

    parser.add_argument('--white-belt',action='store_true')
    parser.add_argument('--headless',action='store_true')

    args=parser.parse_args()

    if not args.white_belt and not args.model.is_file():parser.error(f'Trained model missing: {args.model}. Run the new Colab notebook and copy best.pt here.')

    if not 0<args.confidence<1 or args.confirm_frames<1 or args.clear_seconds<0 or args.stale<=0 or args.imgsz<32 or args.imgsz%32 or not 1<=args.port<=65535:parser.error('Invalid detection settings')

    if args.snapshot_timeout<=0 or args.snapshot_interval<.1:parser.error('Snapshot timeout must be positive and interval at least 0.1 seconds')
    if args.open_timeout < 1000:parser.error('--open-timeout must be at least 1000 milliseconds')

    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS']=f'rtsp_transport;{args.transport}'

    if args.snapshot_url and urlparse(args.snapshot_url).scheme not in ('http','https'):

        parser.error('--snapshot-url must be an HTTP or HTTPS URL')

    detector=Detector(args)

    server=server_for(detector)

    for task in (detector.camera.run,detector.infer,server.serve_forever):threading.Thread(target=task,daemon=True).start()

    print(f'Dashboard: http://127.0.0.1:{args.port} — click Enable buzzer in the browser')

    print('Model detects stones, not weight. Events count confirmed appearances, not individual stones.')

    try:

        if args.headless:

            while not detector.stop.wait(.5):pass

        else:preview(detector)

    except KeyboardInterrupt:pass

    finally:

        detector.stop.set();server.shutdown();server.server_close()





if __name__=='__main__':main()

