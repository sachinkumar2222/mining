"""UPDATED DASHBOARD: AI Overview, Power Consumption, event widgets, polished controls.

Standalone MineOps dashboard and controller HTTP API.

Install Flask, Flask-SQLAlchemy, requests and waitress.
Run python app_mineops_fresh.py from any working directory.
The app creates its own database and credentials beside this file.
"""

import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mineops_urls as net
import argparse
import csv
import io
import logging
import os
import secrets
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()
IST = ZoneInfo("Asia/Kolkata")


def fresh_credentials(path):
    """Create private credentials once and reuse them on subsequent starts."""
    try:
        with path.open(encoding="utf-8") as stored:
            return json.load(stored), False
    except FileNotFoundError:
        pass
    settings = {
        "admin_password": secrets.token_urlsafe(18),
        "device_token": secrets.token_urlsafe(32),
        "secret_key": secrets.token_urlsafe(48),
    }
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        with path.open(encoding="utf-8") as stored:
            return json.load(stored), False
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(settings, output, indent=2)
        output.write("\n")
    return settings, True


def create_app(test_config=None, *, data_dir=None):
    data_dir = Path(data_dir or Path(__file__).resolve().parent / "mineops_data").resolve()
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    credentials, created = fresh_credentials(data_dir / "credentials.json")
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=credentials["secret_key"],
        SQLALCHEMY_DATABASE_URI=f"sqlite:///{data_dir / 'mineops.sqlite3'}",
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        ADMIN_USERNAME="admin",
        ADMIN_PASSWORD=credentials["admin_password"],
        DEMO_MODE=False,
        TONNES_PER_LAP=float(os.getenv("MINEOPS_TONNES_PER_LAP", "25")),
        DEVICE_TOKENS={
            "ESP32_01": credentials["device_token"],
            "STONE_CAM_01": os.getenv("MINEOPS_STONE_DEVICE_TOKEN") or credentials["device_token"],
        },
        THINGSBOARD_URL=os.getenv("MINEOPS_THINGSBOARD_URL", "").rstrip("/"),
        THINGSBOARD_DEVICE_TOKEN=os.getenv("MINEOPS_THINGSBOARD_TOKEN", ""),
        STONE_DETECTOR_URL=net.stone.rstrip("/"),
    )
    if test_config:
        app.config.update(test_config)
    if not 0 < app.config["TONNES_PER_LAP"] <= 1_000_000:
        raise ValueError("MINEOPS_TONNES_PER_LAP must be greater than 0 and at most 1000000.")
    app.extensions["fresh_credentials_created"] = created
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    db.init_app(app)

    app.register_blueprint(api)
    app.add_url_rule("/", view_func=web_dashboard)
    app.add_url_rule("/streams", view_func=streams_page)
    app.register_error_handler(404, lambda _error: (jsonify(error="Not found"), 404))
    app.register_error_handler(500, lambda _error: (jsonify(error="Internal server error"), 500))

    with app.app_context():
        db.create_all()


        for key, value in CONTROL_SETTING_DEFAULTS.items():
            if not db.session.get(Setting, key):
                db.session.add(Setting(key=key, value=str(value).lower() if isinstance(value, bool) else str(value)))

        # Apply the requested one-second boost to the previous factory default once.
        boost = db.session.get(Setting, "heap_startup_seconds")
        if not db.session.get(Setting, "production_update_v1"):
            if boost and boost.value == "10":
                boost.value = "1"
            db.session.add(Setting(key="production_update_v1", value="1"))
        if not db.session.get(Setting, "stockpile_range_8_30_v1"):
            for key in ("heap_min_height_cm", "heap_max_height_cm"):
                db.session.get(Setting, key).value = str(CONTROL_SETTING_DEFAULTS[key])
            ref = db.session.get(Setting, "heap_empty_reference_cm")
            if 0 < float(ref.value) < 30:
                ref.value = "0"
            db.session.add(Setting(key="stockpile_range_8_30_v1", value="1"))
        if not db.session.get(Setting, "demo_mode"):
            db.session.add(Setting(key="demo_mode", value=str(app.config["DEMO_MODE"]).lower()))
        if not db.session.get(Workfront, "WF-01"):
            db.session.add(Workfront(id="WF-01", name="North workfront", status="AVAILABLE", updated_at=now_ist()))
        db.session.commit()
        sequences = {device.id: device.last_sequence for device in Device.query.all()}
        app.extensions["live_telemetry"] = LiveTelemetry(
            app, sequences, archive_telemetry, publish_queued_telemetry
        )

    return app


def now_ist():
    return datetime.now(IST).isoformat(timespec="seconds")





class Device(db.Model):
    id = db.Column(db.String(80), primary_key=True)
    last_seen = db.Column(db.String(40))
    firmware = db.Column(db.String(80))
    status = db.Column(db.String(20), nullable=False, default="OFFLINE")
    last_sequence = db.Column(db.Integer, nullable=False, default=-1)


class SensorReading(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    device_id = db.Column(db.String(80), db.ForeignKey("device.id"), nullable=False, index=True)
    sensor_id = db.Column(db.String(100), nullable=False, index=True)
    equipment = db.Column(db.String(40), nullable=False)
    values_json = db.Column(db.JSON, nullable=False)
    units_json = db.Column(db.JSON, nullable=False, default=dict)
    quality = db.Column(db.String(20), nullable=False)
    timestamp = db.Column(db.String(40), nullable=False, index=True)
    created_at = db.Column(db.String(40), nullable=False)


class Command(db.Model):
    id = db.Column(db.String(36), primary_key=True)
    device_id = db.Column(db.String(80), nullable=False, index=True)
    equipment = db.Column(db.String(40), nullable=False)
    action = db.Column(db.String(30), nullable=False)
    parameters = db.Column(db.JSON, nullable=False, default=dict)
    status = db.Column(db.String(20), nullable=False, default="PENDING")
    created_at = db.Column(db.String(40), nullable=False)
    expires_at = db.Column(db.String(40), nullable=False, index=True)
    acknowledged_at = db.Column(db.String(40))
    result = db.Column(db.JSON)


class ProductionTarget(db.Model):
    production_date = db.Column(db.String(10), primary_key=True)
    tonnes = db.Column(db.Float, nullable=False)
    updated_at = db.Column(db.String(40), nullable=False)


class DailyLapProduction(db.Model):
    production_date = db.Column(db.String(10), primary_key=True)
    laps = db.Column(db.Integer, nullable=False)
    tonnes = db.Column(db.Float, nullable=False)


class ProductionSignalDay(db.Model):
    production_date = db.Column(db.String(10), primary_key=True)
    rotations = db.Column(db.Float, nullable=False, default=0)
    last_at = db.Column(db.String(40))
    last_rpm = db.Column(db.Float)
    rpm_source = db.Column(db.String(20))
    heap_percent = db.Column(db.Float)
    heap_alert = db.Column(db.Boolean, nullable=False, default=False)


class TruckDumpEvent(db.Model):
    id = db.Column(db.String(80), primary_key=True)
    timestamp = db.Column(db.String(40), nullable=False)


class Workfront(db.Model):
    id = db.Column(db.String(40), primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    status = db.Column(db.String(20), nullable=False)
    updated_at = db.Column(db.String(40), nullable=False)


class OperationalDelay(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False)
    description = db.Column(db.String(300), nullable=False)
    started_at = db.Column(db.String(40), nullable=False)
    ended_at = db.Column(db.String(40))
    status = db.Column(db.String(20), nullable=False, default="OPEN")


class Event(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False)
    message = db.Column(db.String(300), nullable=False)
    timestamp = db.Column(db.String(40), nullable=False, index=True)


class TruckLap(db.Model):
    level = db.Column(db.Integer, primary_key=True)
    count = db.Column(db.Integer, nullable=False)
    updated_at = db.Column(db.String(40), nullable=False)


class TruckLapRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    level = db.Column(db.Integer, nullable=False, index=True)
    lap_number = db.Column(db.Integer, nullable=False)
    detected_at = db.Column(db.String(40), nullable=False, index=True)
    __table_args__ = (db.UniqueConstraint("level", "lap_number", name="uq_truck_lap_record"),)


class TruckTrip(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    truck_id = db.Column(db.String(40), nullable=False, default="TRUCK-01")
    started_at = db.Column(db.String(40), nullable=False)
    ended_at = db.Column(db.String(40))
    tonnes = db.Column(db.Float, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="IN_PROGRESS")


class Setting(db.Model):
    key = db.Column(db.String(80), primary_key=True)
    value = db.Column(db.String(300), nullable=False)


import base64
import hashlib
import hmac
import json
import time
from functools import wraps

from flask import current_app, g, jsonify, request


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def issue_token(identity, scope, lifetime=3600):
    payload = _b64(json.dumps({"sub": identity, "scope": scope, "exp": int(time.time()) + lifetime}).encode())
    signature = hmac.new(current_app.config["SECRET_KEY"].encode(), payload.encode(), hashlib.sha256).digest()
    return payload + "." + _b64(signature)


def _read_token(token):
    try:
        payload, signature = token.split(".", 1)
        expected = _b64(hmac.new(current_app.config["SECRET_KEY"].encode(), payload.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded)
        return claims if claims.get("exp", 0) > time.time() else None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None


def require_scope(scope):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            header = request.headers.get("Authorization", "")
            token = header[7:] if header.startswith("Bearer ") else ""
            claims = _read_token(token) if token else None
            if not claims or claims.get("scope") != scope:
                return jsonify(error="Unauthorized"), 401
            g.identity = claims["sub"]
            return fn(*args, **kwargs)

        return wrapped
    return decorator


def device_token_matches(device_id, provided):
    configured = current_app.config["DEVICE_TOKENS"]
    if isinstance(configured, dict):
        expected = configured.get(device_id)
    else:
        entries = [item.split(":", 1) for item in configured.split(",") if ":" in item]
        expected = next((token for identifier, token in entries if identifier == device_id), None)
    return bool(expected and provided and hmac.compare_digest(str(expected), str(provided)))


from queue import Full, Queue
from threading import RLock, Thread
from time import sleep



class LiveTelemetry:
    """Process-local latest-value cache; with separate archive and cloud delivery queues."""

    def __init__(self, app, sequences, archive, publish):
        self._lock = RLock()
        self._sequences = sequences
        self._app = app
        self._archive = archive
        self._publish = publish
        self.archive_queue = Queue(maxsize=300)
        self.cloud_queue = Queue(maxsize=300)
        self._workers_started = False
        self._devices = {}
        self._readings = {}
        self._thingsboard = {"status": "disabled", "updated_at": None, "error": None}

    def accept(self, payload, readings):
        device_id, sequence, firmware = (payload[key] for key in ("device_id", "sequence", "firmware"))
        with self._lock:
            last_sequence = self._sequences.get(device_id, -1)
            if sequence <= last_sequence:
                return None, last_sequence + 1

            if not self._workers_started:
                for queue, send, label in (
                    (self.archive_queue, self._archive, "archive"),
                    (self.cloud_queue, self._publish, "ThingsBoard"),
                ):
                    Thread(target=self._deliver, args=(queue, send, label), daemon=True).start()
                self._workers_started = True
            received_at = now_ist()
            self._sequences[device_id] = sequence
            self._devices[device_id] = {
                "device_id": device_id,
                "last_seen": received_at,
                "firmware": firmware,
            }
            for item in readings:
                sensor_id, equipment, values, units, timestamp = item
                self._readings[sensor_id] = {
                    "sensor_id": sensor_id,
                    "device_id": device_id,
                    "equipment": equipment,
                    "timestamp": timestamp,
                    "values": values,
                    "units": units,
                    "quality": "FAULT" if values.get("sensor_fault") is True else "GOOD",
                    "received_at": received_at,
                }
            archive = self._enqueue(self.archive_queue, (payload, received_at), "archive")
            cloud = "disabled"
            if self._app.config.get("THINGSBOARD_URL") or self._app.config.get("THINGSBOARD_DEVICE_TOKEN"):
                cloud = self._enqueue(self.cloud_queue, (payload,), "ThingsBoard")
            return {"archive": archive, "thingsboard": cloud}, None

    def _enqueue(self, queue, item, label):
        try:
            queue.put_nowait(item)
            return "queued"
        except Full:
            self._app.logger.warning("%s telemetry queue is full. Sample dropped.", label)
            return "dropped"

    def _deliver(self, queue, send, label):
        while True:
            args = queue.get()
            try:
                for delay in (0, 1, 3):
                    if delay:
                        sleep(delay)
                    try:
                        with self._app.app_context():
                            send(*args)
                        break
                    except Exception as exc:
                        self._app.logger.warning("%s delivery failed (%s)", label, type(exc).__name__)
                else:
                    self._app.logger.error("%s delivery dropped after three attempts", label)
            finally:
                queue.task_done()

    def latest(self, sensor_id):
        with self._lock:
            reading = self._readings.get(sensor_id)
            return dict(reading) if reading else None

    def latest_readings(self, equipment=None):
        with self._lock:
            readings = [
                dict(reading)
                for reading in self._readings.values()
                if equipment is None or reading["equipment"] == equipment
            ]
        return readings

    def devices(self):
        with self._lock:
            return [dict(device) for device in self._devices.values()]

    def record_thingsboard_result(self, status, error_message=None):
        with self._lock:
            self._thingsboard = {
                "status": status,
                "updated_at": now_ist(),
                "error": error_message,
            }

    def thingsboard_status(self):
        with self._lock:
            return dict(self._thingsboard)


import logging
import re
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import desc, text
from sqlalchemy.exc import SQLAlchemyError





api = Blueprint("api", __name__, url_prefix="/api")
IST = ZoneInfo("Asia/Kolkata")
SENSOR_PATTERN = re.compile(r"^[A-Z0-9_-]{1,100}$")
ALLOWED_EQUIPMENT = {"conveyor", "heap", "stacker", "stone", "truck"}
ALLOWED_COMMANDS = {
    "conveyor": {"start", "stop"},
    "heap": {"start", "stop"},
    "stacker": {"start", "stop"},
    "stone": {"start", "stop"},
    "controller": {"restart"},
}
LIMITS = {"conveyor": 10, "heap": 15, "stacker": 10, "stone": 10, "controller": 30}
logger = logging.getLogger(__name__)
CONTROL_SETTING_DEFAULTS = {
    "idle_stop_enabled": True,
    "idle_stop_minutes": 5,
    "motor1_reverse": False,
    "motor2_reverse": True,
    "extractor_pwm": 20,
    "truck_pwm": 20,
    "conveyor_pwm": 20,
    "motor3_reverse": True,
    "heap_reverse": False,
    "heap_run_pwm": 20,
    "heap_startup_pwm": 40,
    "heap_startup_seconds": 1,
    "heap_empty_reference_cm": 0.0,
    "heap_min_height_cm": 8.0,
    "heap_max_height_cm": 30.0,
}
EVENT_WIDGET_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MineOps Event Widget</title><style>
*{box-sizing:border-box}
html,body{width:100%;height:100%;margin:0;padding:0;background:transparent !important;color:#ffffff;font:12px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;overflow:hidden;display:flex;align-items:center;justify-content:center}
::-webkit-scrollbar{display:none}
.widget{width:310px;height:212px;max-width:100%;margin:0;background:rgba(15,23,42,.38);backdrop-filter:blur(16px) saturate(180%);-webkit-backdrop-filter:blur(16px) saturate(180%);border:1px solid rgba(148,163,184,.38);border-radius:18px;overflow:hidden;box-shadow:0 10px 30px -5px rgba(0,0,0,.35),inset 0 0 20px rgba(56,189,248,.12);display:flex;flex-direction:column;user-select:none}
header{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;border-bottom:1px solid rgba(255,255,255,.14);flex-shrink:0}
h1{font-size:18px;font-weight:800;letter-spacing:.05em;text-transform:uppercase;margin:0;color:#e0f2fe;text-shadow:0 1px 4px rgba(0,0,0,.95),0 0 6px rgba(0,0,0,.7)}
.status{font-size:10px;font-weight:700;color:#e2e8f0;white-space:nowrap;text-shadow:0 1px 3px rgba(0,0,0,.85)}
.list{padding:4px 12px 8px;flex:1;overflow-y:auto;scrollbar-width:none}
.event{display:grid;grid-template-columns:68px 1fr;gap:4px 8px;align-items:start;padding:7px 0;border-bottom:1px solid rgba(255,255,255,.12)}
.event:last-child{border-bottom:0}
.tag{font-size:10px;font-weight:700;letter-spacing:.05em;text-transform:uppercase;color:#ffffff;background:rgba(255,255,255,.18);border:1px solid rgba(255,255,255,.25);border-radius:9999px;padding:2px 8px;text-align:center;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.message{font-size:13px;font-weight:600;line-height:1.3;color:#ffffff;text-shadow:0 1px 3px rgba(0,0,0,.85);overflow-wrap:anywhere;max-height:34px;overflow:hidden}
.time{grid-column:2;font-size:10px;color:rgba(255,255,255,.72);text-shadow:0 1px 2px rgba(0,0,0,.8)}
.empty{padding:26px 8px;color:rgba(255,255,255,.78);text-align:center;font-size:13px;text-shadow:0 1px 3px rgba(0,0,0,.85)}
@media(max-width:310px){.widget{width:100%}}
</style></head><body><main class="widget"><header><h1>MineOps · Event Feed</h1><span id="status" class="status" hidden></span></header><section id="events" class="list"><div class="empty">Loading events…</div></section></main>
<script>
"use strict";
const key=new URL(location.href).searchParams.get("key")||"";
const root=document.getElementById("events"),status=document.getElementById("status");
function addText(parent,tag,className,value){const node=document.createElement(tag);node.className=className;node.textContent=value;parent.appendChild(node);return node;}
async function refresh(){
  try{
    const response=await fetch("/api/embed/events/data?key="+encodeURIComponent(key),{cache:"no-store"});
    if(!response.ok)throw new Error("Event link invalid or service unavailable");
    const data=await response.json();root.replaceChildren();
    if(!data.events.length)addText(root,"div","empty","No events have been recorded yet.");
    for(const event of data.events){
      const row=document.createElement("article");row.className="event";
      addText(row,"span","tag",event.category||"EVENT");
      addText(row,"span","message",event.message||"");
      addText(row,"time","time",event.timestamp?new Date(event.timestamp).toLocaleString():"");
      root.appendChild(row);
    }
    status.textContent="Live · refreshed "+new Date().toLocaleTimeString();
    if(window.parent!==window)window.parent.postMessage({type:"mineops-event-widget",status:"connected",count:data.events.length},"*");
  }catch(error){
    status.textContent=error.message;
    if(window.parent!==window)window.parent.postMessage({type:"mineops-event-widget",status:"error",message:error.message},"*");
  }
}
refresh();setInterval(refresh,5000);
</script></body></html>"""


def error(message, status):
    return jsonify(error=message), status


def today_ist():
    return datetime.now(IST).date().isoformat()


def _live_telemetry():
    return current_app.extensions["live_telemetry"]


def _latest_heap_height_reading():
    readings = _live_telemetry().latest_readings()
    if not readings:
        return None

    def is_number(value):
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    def newest(samples):
        return max(samples, key=lambda item: item.get("timestamp", "")) if samples else None

    # Overview retains one latest sample per sensor. Prefer a numeric height
    # from those same samples, regardless of the device's sensor ID spelling.
    heights = [item for item in readings
               if is_number(item.get("values", {}).get("height_cm"))]
    if heights:
        identified = [item for item in heights
                      if any(tag in item.get("sensor_id", "").upper()
                             for tag in ("HEAP", "ULTRASONIC", "STOCKPILE"))]
        return newest(identified or heights)

    # ToF firmware can report distance before a calibrated heap height is available.
    distances = [item for item in readings
                 if is_number(item.get("values", {}).get("distance_cm"))]
    identified = [item for item in distances
                  if any(tag in item.get("sensor_id", "").upper()
                         for tag in ("HEAP", "ULTRASONIC", "STOCKPILE"))]
    return newest(identified or distances)


def heap_level(v, limits):
    import math
    if v.get("sensor_fault"):
        return None
    h = v.get("height_cm") if v.get("height_valid") is not False else None
    if h is None:
        h = v.get("distance_cm")
        if h == 0:
            return None
    if type(h) not in (float, int) or not math.isfinite(h) or h < 0:
        return None
    low, high = limits["heap_min_height_cm"], limits["heap_max_height_cm"]
    if high <= low:
        return None
    return max(0.0, min(100.0, round((h-low)*100/(high-low), 6)))


def heap_notice(pct):
    if pct is None:
        return ""
    if pct == 0:
        return "Minimum heap height reached"
    if pct < 10:
        return "Warning: heap level below 10%"
    if pct == 100:
        return "Maximum heap height reached"
    return ""


def _reading_payload(reading):
    last = _parse_datetime(reading["timestamp"])
    age = datetime.now(IST) - last if last else None
    state = "ONLINE" if age is not None and timedelta(seconds=-5) <= age <= timedelta(seconds=10) else "STALE"
    values, units = reading["values"], reading["units"]
    if any(tag in reading["sensor_id"].upper() for tag in ("HEAP_HEIGHT", "ULTRASONIC", "STOCKPILE")):
        pct = heap_level(values, control_settings_payload()) if state == "ONLINE" else None
        values = dict(values, heap_percent=pct, heap_warning=heap_notice(pct))
        units = dict(units or {}, heap_percent="%")
    return {
        "sensor_id": reading["sensor_id"], "device_id": reading["device_id"],
        "equipment": reading["equipment"], "timestamp": reading["timestamp"],
        "values": values, "units": units,
        "quality": reading["quality"], "communication_state": state,
    }


def _parse_datetime(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=IST) if parsed.tzinfo is None else parsed
    except (TypeError, ValueError):
        return None


PRODUCTION_DEFAULTS = {"extractor_rpm_at_100_pwm": 100.0, "extractor_target_rotations": 0.0,
                       "heap_max_cm": 9.0, "heap_target_percent": 60.0}


def production_config():
    row = db.session.get(Setting, "production_signal_config")
    stored = json.loads(row.value) if row else {}
    cfg = PRODUCTION_DEFAULTS | {k: v for k, v in stored.items() if k in PRODUCTION_DEFAULTS}
    cfg["heap_max_cm"] = control_settings_payload()["heap_max_height_cm"]
    return cfg


def record_production_signals(readings, received_at):
    values = {r["sensor_id"]: r["values"] for r in readings}
    motor = values.get("MOTOR_02", {})
    height = values.get("HEAP_HEIGHT_01", {})
    cfg = production_config()
    rpm, source = None, None
    measured = motor.get("rpm")
    pwm = motor.get("pwm_percent")
    if motor.get("sensor_fault"):
        pass
    elif motor.get("commanded_on") is False:
        rpm, source = 0.0, "PWM estimate"
    elif motor.get("commanded_on") is True and type(pwm) in (int, float) and 0 <= pwm <= 100:
        rpm, source = cfg["extractor_rpm_at_100_pwm"] * pwm / 100.0, "PWM estimate"
    elif type(measured) in (int, float) and 0 <= measured <= 100000:
        rpm, source = float(measured), "measured"
    date = received_at[:10]
    row = db.session.get(ProductionSignalDay, date)
    if not row:
        row = ProductionSignalDay(production_date=date, rotations=0, heap_alert=False)
        db.session.add(row)
    previous = _parse_datetime(row.last_at)
    now = _parse_datetime(received_at)
    if previous and row.last_rpm is not None:
        dt = (now - previous).total_seconds()
        if 0 < dt <= 3:
            row.rotations += row.last_rpm * dt / 60
    row.last_at, row.last_rpm, row.rpm_source = received_at, rpm, source
    pct = heap_level(height, control_settings_payload())
    message = heap_notice(pct)
    if message and message != heap_notice(row.heap_percent):
        db.session.add(Event(category="HEAP", message=message, timestamp=received_at))
    row.heap_percent = pct
    row.heap_alert = bool(message)


def _production_summary(production_date=None):
    date = production_date or today_ist()
    target = db.session.get(ProductionTarget, date)
    daily = db.session.get(DailyLapProduction, date)
    actual = round(daily.tonnes, 2) if daily else 0
    target_tonnes = target.tonnes if target else 1000.0
    signal = db.session.get(ProductionSignalDay, date)
    cfg = production_config()
    fresh = (signal and _parse_datetime(signal.last_at) and
             0 <= (datetime.now(IST) - _parse_datetime(signal.last_at)).total_seconds() <= 10)
    heap_pct = signal.heap_percent if signal and (date != today_ist() or fresh) else None
    rotations = round(signal.rotations, 2) if signal and signal.rpm_source else None
    lap_pct = min(100, actual / target_tonnes * 100) if target_tonnes else None
    rotation_pct = (min(100, rotations / cfg["extractor_target_rotations"] * 100)
                    if rotations is not None and cfg["extractor_target_rotations"] > 0 else None)
    heap_score = (min(100, heap_pct / cfg["heap_target_percent"] * 100)
                  if heap_pct is not None else None)
    scores = [lap_pct, rotation_pct, heap_score]
    performance = round(sum(scores) / 3, 1) if all(v is not None for v in scores) else None
    return {"signals": {"extractor_rotations": rotations, "rpm": signal.last_rpm if signal and fresh else None,
                         "rpm_source": signal.rpm_source if signal else None,
                         "heap_percent": heap_pct, "lap_score": lap_pct,
                         "extractor_score": rotation_pct, "heap_score": heap_score,
                         "performance_percent": performance},
            "production_date": date, "actual_tonnes": actual, "target_tonnes": target_tonnes,
            "lap_count": daily.laps if daily else 0,
            "tonnes_per_lap": current_app.config["TONNES_PER_LAP"],
            "achievement_percent": round(actual / target_tonnes * 100, 2) if target_tonnes else 0}


def _open_trip():
    return TruckTrip.query.filter_by(status="IN_PROGRESS").order_by(desc(TruckTrip.id)).first()


def _record_proximity_transition(sensor_id, value, timestamp, previous):
    was_detected = previous["values"].get("detected") is True if previous else False
    if not value or was_detected:
        return False
    if sensor_id == "PROXIMITY_01" and not _open_trip():
        trip = TruckTrip(truck_id="TRUCK-01", started_at=timestamp)
        db.session.add(trip)
        db.session.add(Event(category="TRUCK", message="Truck arrival detected", timestamp=timestamp))
        return True
    elif sensor_id == "PROXIMITY_02":
        trip = _open_trip()
        if trip:
            trip.ended_at = timestamp
            trip.status = "COMPLETED"
            trip.tonnes = 25.0
            db.session.add(Event(category="TRUCK", message=f"Truck trip completed: {trip.tonnes:.1f} tonnes", timestamp=timestamp))
            return True
    return False


@api.get("/health")
def health():
    return jsonify(status="ok", service="open-cast-mining-api", timestamp=now_ist())


@api.post("/auth/login")
def login():
    data = request.get_json(silent=True) or {}
    if data.get("username") != current_app.config["ADMIN_USERNAME"] or data.get("password") != current_app.config["ADMIN_PASSWORD"]:
        return error("Invalid username or password", 401)
    return jsonify(access_token=issue_token(data["username"], "user", lifetime=2592000), token_type="Bearer", expires_in=2592000)


@api.get("/dashboard")
@require_scope("user")
def dashboard():
    latest = {
        reading["sensor_id"]: _reading_payload(reading)
        for reading in _live_telemetry().latest_readings()
    }
    devices = _live_telemetry().devices()
    laps = []
    try:
        production = _production_summary()
        open_delays = OperationalDelay.query.filter_by(status="OPEN").count()
        laps = truck_lap_totals()
        archive_available = True
    except SQLAlchemyError:
        db.session.rollback()
        production = {"production_date": today_ist(), "actual_tonnes": 0,
                      "target_tonnes": 0, "achievement_percent": 0}
        open_delays = 0
        archive_available = False
    heap_reading = _latest_heap_height_reading()
    heap_payload = _reading_payload(heap_reading) if heap_reading else None
    return jsonify(production=production, sensors=list(latest.values()),
                   devices=[_device_payload(device) for device in devices],
                   open_delays=open_delays, archive_available=archive_available,
                   laps=laps, conveyor=latest.get("INA219_01"), heap=heap_payload)


@api.get("/heap/reading")
@require_scope("user")
def heap_height_reading():
    reading = _latest_heap_height_reading()
    return jsonify(sensor=_reading_payload(reading) if reading else None)


def _device_payload(device):
    last = _parse_datetime(device["last_seen"])
    status = "ONLINE" if last and datetime.now(IST) - last <= timedelta(seconds=10) else "OFFLINE"
    return {"device_id": device["device_id"], "status": status,
            "last_seen": device["last_seen"], "firmware": device["firmware"]}


@api.get("/devices")
@require_scope("user")
def devices():
    return jsonify(devices=[_device_payload(device) for device in _live_telemetry().devices()])


@api.post("/device/telemetry")
def telemetry():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Expected a JSON object", 400)
    try:
        device_id, sequence, timestamp, firmware, prepared = _validate_telemetry(data)
    except ValueError as exc:
        return error(str(exc), 400)
    if not device_token_matches(device_id, request.headers.get("X-Device-Token")):
        return error("Invalid device credentials", 401)
    payload = _normalized_telemetry(device_id, sequence, timestamp, firmware, prepared)
    delivery, next_sequence = _live_telemetry().accept(payload, prepared)
    if delivery is None:
        return jsonify(error="Duplicate or out-of-order telemetry sequence",
                       next_sequence=next_sequence), 409, {"X-Next-Sequence": str(next_sequence)}
    return jsonify(accepted=True, device_id=device_id, sequence=sequence,
                   readings=len(prepared), delivery=delivery,
                   operational_records={"status": delivery["archive"]},
                   thingsboard={"status": delivery["thingsboard"]}), 201


def archive_telemetry(payload, received_at):
    device_id = payload["device_id"]
    sequence = payload["sequence"]
    device = db.session.get(Device, device_id)
    if device is not None and sequence <= device.last_sequence:
        return
    if device is None:
        device = Device(id=device_id)
        db.session.add(device)
    device.last_seen = received_at
    device.status = "ONLINE"
    device.firmware = payload["firmware"]
    device.last_sequence = sequence
    timestamp = payload["timestamp"]
    if device_id == "ESP32_01":
        record_production_signals(payload["readings"], received_at)
    for reading in payload["readings"]:
        sensor_id = reading["sensor_id"]
        values = reading["values"]
        if sensor_id in {"PROXIMITY_01", "PROXIMITY_02"}:
            previous = SensorReading.query.filter_by(device_id=device_id, sensor_id=sensor_id).order_by(desc(SensorReading.id)).first()
            prior = {"values": previous.values_json} if previous else None
            _record_proximity_transition(sensor_id, values.get("detected"), timestamp, prior)
        db.session.add(SensorReading(
            device_id=device_id, sensor_id=sensor_id, equipment=reading["equipment"],
            values_json=values, units_json=reading["units"],
            quality="FAULT" if values.get("sensor_fault") is True else "GOOD",
            timestamp=timestamp, created_at=received_at,
        ))
    db.session.commit()


def publish_queued_telemetry(payload):
    result = _publish_thingsboard(payload)
    if result["status"] == "error":
        raise RuntimeError("ThingsBoard delivery failed")


def _validate_telemetry(data):
    device_id = data.get("device_id")
    if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", device_id):
        raise ValueError("Invalid device_id")
    sequence = data.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
        raise ValueError("sequence must be a non-negative integer")
    readings = data.get("readings")
    if not isinstance(readings, list) or not 1 <= len(readings) <= 50:
        raise ValueError("readings must contain between 1 and 50 sensor readings")
    timestamp = data.get("timestamp", now_ist())
    parsed_timestamp = _parse_datetime(timestamp)
    if not parsed_timestamp or abs((datetime.now(IST) - parsed_timestamp).total_seconds()) > 86400:
        raise ValueError("timestamp must be valid and within 24 hours of server time")
    timestamp = parsed_timestamp.astimezone(IST).isoformat(timespec="seconds")
    prepared = []
    seen = set()
    for reading in readings:
        if not isinstance(reading, dict):
            raise ValueError("Each reading must be an object")
        sensor_id = reading.get("sensor_id")
        equipment = reading.get("equipment")
        values = reading.get("values")
        units = reading.get("units", {})
        if not isinstance(sensor_id, str) or not SENSOR_PATTERN.fullmatch(sensor_id) or sensor_id in seen:
            raise ValueError("Invalid or duplicate sensor_id in readings")
        if not isinstance(equipment, str) or equipment not in ALLOWED_EQUIPMENT or not isinstance(values, dict) or not values or not isinstance(units, dict):
            raise ValueError(f"Invalid reading data for {sensor_id}")
        if any(not isinstance(key, str) or not isinstance(value, (bool, int, float, str))
               for key, value in values.items()):
            raise ValueError(f"Invalid measurement value for {sensor_id}")
        if any(isinstance(value, float) and not (-1e7 < value < 1e7)
               for value in values.values()):
            raise ValueError(f"Measurement out of range for {sensor_id}")
        seen.add(sensor_id)
        prepared.append((sensor_id, equipment, values, units, timestamp))
    return device_id, sequence, timestamp, str(data.get("firmware", ""))[:80], prepared


def _normalized_telemetry(device_id, sequence, timestamp, firmware, prepared):
    return {
        "device_id": device_id,
        "sequence": sequence,
        "timestamp": timestamp,
        "firmware": firmware,
        "readings": [
            {"sensor_id": sensor_id, "equipment": equipment, "values": values, "units": units}
            for sensor_id, equipment, values, units, _reading_timestamp in prepared
        ],
    }


def _publish_thingsboard(payload):
    config = current_app.config
    base_url = config.get("THINGSBOARD_URL", "")
    access_token = config.get("THINGSBOARD_DEVICE_TOKEN", "")
    if not base_url and not access_token:
        _live_telemetry().record_thingsboard_result("disabled")
        return {"status": "disabled"}
    try:
        publish_telemetry(base_url, access_token, payload)
    except ThingsBoardNotConfigured as exc:
        message = str(exc)
        _live_telemetry().record_thingsboard_result("error", message)
        logger.error("ThingsBoard integration is not configured: %s", message)
        return {"status": "error", "error": message}
    except requests.RequestException as exc:
        message = f"ThingsBoard delivery failed ({type(exc).__name__})."
        _live_telemetry().record_thingsboard_result("error", message)
        logger.error("ThingsBoard delivery failed: %s", type(exc).__name__)
        return {"status": "error", "error": message}
    _live_telemetry().record_thingsboard_result("connected")
    return {"status": "delivered"}


@api.post("/integrations/thingsboard/telemetry")
def thingsboard_telemetry():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Expected a JSON object", 400)
    try:
        device_id, _sequence, _timestamp, _firmware, _prepared = _validate_telemetry(data)
    except ValueError as exc:
        return error(str(exc), 400)
    if not device_token_matches(device_id, request.headers.get("X-Device-Token")):
        return error("Invalid device credentials", 401)
    result = _publish_thingsboard(_normalized_telemetry(
        device_id, _sequence, _timestamp, _firmware, _prepared,
    ))
    if result["status"] != "delivered":
        return jsonify(accepted=False, thingsboard=result), 502
    return jsonify(accepted=True, thingsboard=result), 200


@api.get("/integrations/thingsboard/status")
@require_scope("user")
def thingsboard_status():
    configured = bool(current_app.config.get("THINGSBOARD_URL")
                      and current_app.config.get("THINGSBOARD_DEVICE_TOKEN"))
    return jsonify(configured=configured, thingsboard=_live_telemetry().thingsboard_status())


@api.get("/device/<device_id>/commands")
def device_commands(device_id):
    if not device_token_matches(device_id, request.headers.get("X-Device-Token")):
        return error("Invalid device credentials", 401)
    now = now_ist()
    expired = Command.query.filter_by(device_id=device_id, status="PENDING").filter(Command.expires_at <= now).all()
    for command in expired:
        command.status = "EXPIRED"
    db.session.commit()
    _queue_idle_stop_if_due(device_id)
    pending = Command.query.filter_by(device_id=device_id, status="PENDING").filter(Command.expires_at > now).order_by(Command.created_at, Command.id).all()
    commands = []
    changed = False
    for command in pending:
        dependency_id = (command.parameters or {}).get("requires_command_id")
        if dependency_id:
            prerequisite = db.session.get(Command, dependency_id)
            if not prerequisite or prerequisite.status in {"FAILED", "EXPIRED"}:
                command.status = "FAILED"
                command.acknowledged_at = now_ist()
                command.result = {"message": "Prerequisite motor command failed; dependent command was not sent."}
                db.session.add(Event(category="COMMAND", message=f"{command.equipment} {command.action}: FAILED because prerequisite did not succeed", timestamp=command.acknowledged_at))
                changed = True
                continue
            if prerequisite.status != "SUCCEEDED":
                continue
        commands.append(_command_payload(command))
    if changed:
        db.session.commit()
    return jsonify(commands=commands, config=control_settings_payload())


def control_settings_payload():
    stored = {row.key: row.value for row in Setting.query.all()}
    result = {}
    for key, default in CONTROL_SETTING_DEFAULTS.items():
        value = stored.get(key, str(default).lower() if isinstance(default, bool) else str(default))
        if isinstance(default, bool):
            result[key] = str(value).strip().lower() in ("1", "true", "yes", "on")
        elif isinstance(default, float):
            try:
                result[key] = float(value)
            except (TypeError, ValueError):
                result[key] = default
        elif isinstance(default, int):
            try:
                result[key] = int(value)
            except (TypeError, ValueError):
                result[key] = default
    return result


def _record_dashboard_activity():
    row = db.session.get(Setting, "dashboard_last_activity")
    stamp = now_ist()
    if row:
        row.value = stamp
    else:
        db.session.add(Setting(key="dashboard_last_activity", value=stamp))
    db.session.commit()


def _queue_idle_stop_if_due(device_id):
    config = control_settings_payload()
    if not config["idle_stop_enabled"]:
        return
    activity = db.session.get(Setting, "dashboard_last_activity")
    if not activity:
        return
    try:
        last_activity = datetime.fromisoformat(activity.value)
        if last_activity.tzinfo is None:
            last_activity = last_activity.replace(tzinfo=IST)
    except (TypeError, ValueError):
        return
    now = datetime.now(IST)
    if (now - last_activity.astimezone(IST)).total_seconds() < config["idle_stop_minutes"] * 60:
        return
    fired = db.session.get(Setting, "idle_stop_last_fired")
    if fired and fired.value == activity.value:
        idle_commands = [row for row in Command.query.filter_by(
            device_id=device_id, action="stop").filter(Command.created_at >= activity.value).all()
            if (row.parameters or {}).get("source") == "idle_timeout"]
        if all(any(row.equipment == equipment and row.status == "SUCCEEDED" for row in idle_commands)
               for equipment in ("conveyor", "stacker", "stone", "heap")):
            return
        if any(row.status == "PENDING" and row.expires_at > now.isoformat(timespec="seconds")
               for row in idle_commands):
            return
    stamp = now.isoformat(timespec="seconds")
    for equipment in ("conveyor", "stacker", "stone", "heap"):
        command = Command(
            id=str(uuid.uuid4()), device_id=device_id, equipment=equipment, action="stop",
            parameters={"source": "idle_timeout"}, status="PENDING", created_at=stamp,
            expires_at=(now + timedelta(seconds=LIMITS[equipment])).isoformat(timespec="seconds"),
        )
        db.session.add(command)
        db.session.add(Event(category="COMMAND", message=f"Idle timeout queued {equipment} stop", timestamp=stamp))
    if fired:
        fired.value = activity.value
    else:
        db.session.add(Setting(key="idle_stop_last_fired", value=activity.value))
    db.session.commit()


def _command_payload(command):
    return {"command_id": command.id, "equipment": command.equipment, "action": command.action,
            "parameters": command.parameters, "expires_at": command.expires_at,
            "status": command.status}


@api.post("/device/<device_id>/command-result")
def command_result(device_id):
    if not device_token_matches(device_id, request.headers.get("X-Device-Token")):
        return error("Invalid device credentials", 401)
    data = request.get_json(silent=True) or {}
    command = db.session.get(Command, data.get("command_id"))
    if not command or command.device_id != device_id:
        return error("Command not found for device", 404)
    if command.status != "PENDING":
        return error("Command has already been acknowledged or expired", 409)
    if command.expires_at <= now_ist():
        command.status = "EXPIRED"
        db.session.commit()
        return error("Command has expired", 409)
    success = data.get("success")
    if not isinstance(success, bool):
        return error("success must be a boolean", 400)
    result = data.get("result", {})
    if not isinstance(result, dict):
        return error("result must be an object", 400)
    command.status = "SUCCEEDED" if success else "FAILED"
    command.acknowledged_at = now_ist()
    command.result = {"message": str(result.get("message", ""))[:300]}
    db.session.add(Event(category="COMMAND", message=f"{command.equipment} {command.action}: {command.status}", timestamp=command.acknowledged_at))
    db.session.commit()
    return jsonify(command_id=command.id, status=command.status, acknowledged_at=command.acknowledged_at)


def _new_command(equipment, action, device_id, parameters=None, *, expires_after=None):
    stamp = now_ist()
    command = Command(
        id=str(uuid.uuid4()), device_id=device_id, equipment=equipment, action=action,
        parameters=parameters or {}, status="PENDING", created_at=stamp,
        expires_at=(datetime.now(IST) + timedelta(seconds=expires_after or LIMITS[equipment])).isoformat(timespec="seconds"),
    )
    db.session.add(command)
    db.session.add(Event(category="COMMAND", message=f"{equipment} {action} queued for device acknowledgment", timestamp=stamp))
    return command


def _queue_command(equipment):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Expected a JSON object", 400)
    action = data.get("action")
    if action not in ALLOWED_COMMANDS[equipment]:
        return error(f"Unsupported {equipment} action", 400)
    params = data.get("parameters", {})
    if not isinstance(params, dict):
        return error("parameters must be an object", 400)
    device_id = data.get("device_id", "ESP32_01")
    if not isinstance(device_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", device_id):
        return error("Invalid device_id", 400)

    # Coal conveyor and heap share one control.
    # Start the heap first; stop the heap first. The controller receives the
    # dependent command after the prerequisite is acknowledged.
    prerequisite = None
    if equipment == "stone" and action == "start":
        prerequisite = _new_command("heap", "start", device_id)
    elif equipment == "stone" and action == "stop":
        prerequisite = _new_command("heap", "stop", device_id)
    elif equipment == "heap" and action == "stop":
        prerequisite = _new_command("stone", "stop", device_id)

    command_params = dict(params)
    if prerequisite:
        command_params["requires_command_id"] = prerequisite.id
        wait_seconds = LIMITS[prerequisite.equipment] + LIMITS[equipment] + 10
    else:
        wait_seconds = LIMITS[equipment]
    command = _new_command(equipment, action, device_id, command_params, expires_after=wait_seconds)
    db.session.commit()
    return jsonify(_command_payload(command) | {"status": command.status}), 202



@api.get("/conveyor")
@require_scope("user")
def conveyor():
    return _equipment("conveyor")


@api.post("/conveyor/command")
@require_scope("user")
def conveyor_command():
    return _queue_command("conveyor")


@api.get("/stone")
@require_scope("user")
def stone():
    return _equipment("stone")


@api.post("/stone/command")
@require_scope("user")
def stone_command():
    return _queue_command("stone")


@api.get("/heap")
@require_scope("user")
def heap():
    return _equipment("heap")


@api.post("/heap/command")
@require_scope("user")
def heap_command():
    return error("Heap drive shares coal-conveyor control; use /stone/command to operate both together.", 409)


@api.get("/stacker")
@require_scope("user")
def stacker():
    return _equipment("stacker")


@api.post("/stacker/command")
@require_scope("user")
def stacker_command():
    return _queue_command("stacker")


@api.post("/controller/command")
@require_scope("user")
def controller_command():
    return _queue_command("controller")


def _equipment(name):
    latest = [_reading_payload(reading) for reading in _live_telemetry().latest_readings(name)]
    return jsonify(equipment=name, sensors=latest,
                   pending_commands=[_command_payload(command) for command in Command.query.filter_by(equipment=name, status="PENDING").all()])


@api.get("/sensors/<sensor_type>/<sensor_number>")
@require_scope("user")
def sensor(sensor_type, sensor_number):
    sensor_id = f"{sensor_type.upper()}_{sensor_number.zfill(2)}"
    reading = _live_telemetry().latest(sensor_id)
    if not reading:
        return error("Sensor has no readings yet", 404)
    return jsonify(_reading_payload(reading))


@api.post("/device/truck-dump")
def receive_truck_dump():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("device_id"), str):
        return error("Expected device_id and event_id.", 400)
    device_id, event_id = data["device_id"], data.get("event_id")
    if not device_token_matches(device_id, request.headers.get("X-Device-Token")):
        return error("Invalid device credentials.", 401)
    if not isinstance(event_id, str) or not re.fullmatch(r"[a-f0-9]{32}", event_id):
        return error("Invalid event_id.", 400)
    # A retry must never queue a second pause for the same dump.
    db.session.execute(text("BEGIN IMMEDIATE"))
    if db.session.get(TruckDumpEvent, event_id):
        db.session.commit()
        return jsonify(accepted=True, duplicate=True)
    db.session.add(TruckDumpEvent(id=event_id, timestamp=now_ist()))
    _new_command("conveyor", "loading_pause", device_id, expires_after=4)
    db.session.add(Event(category="TRUCK", message="Dump detected. Truck pause requested for 3 seconds.",
                         timestamp=now_ist()))
    db.session.commit()
    return jsonify(accepted=True)


@api.post("/device/truck-shared-laps")
def receive_shared_load_laps():
    data=request.get_json(silent=True)
    if not isinstance(data,dict) or not isinstance(data.get("device_id"),str):
        return error("Invalid device payload.",400)
    if not device_token_matches(data["device_id"],request.headers.get("X-Device-Token")):
        return error("Invalid device credentials.",401)
    count=data.get("count")
    state=data.get("state")
    if type(count)!=int or not 0<=count<=0xFFFFFFFF or state not in ("LOAD DETECTED","UNDETECTED","OFFLINE","SETUP REQUIRED"):
        return error("Invalid load count or state.",400)
    db.session.execute(text("BEGIN IMMEDIATE"))
    at=now_ist()
    saved=db.session.get(TruckLap,0)
    if saved is None:
        saved=TruckLap(level=0,count=0,updated_at=at)
        db.session.add(saved)
    delta=max(0,count-saved.count)
    if delta>10000:
        db.session.rollback()
        return error("Count increase too large; inspect the local counter.",400)
    for n in range(saved.count+1,count+1):
        db.session.add(TruckLapRecord(level=0,lap_number=n,detected_at=at))
    if delta:
        saved.count=count
        saved.updated_at=at
        date=at[:10]
        tonnes=delta*current_app.config["TONNES_PER_LAP"]
        daily=db.session.get(DailyLapProduction,date)
        if daily is None:
            db.session.add(DailyLapProduction(production_date=date,laps=delta,tonnes=tonnes))
        else:
            daily.laps+=delta
            daily.tonnes+=tonnes
    setting=db.session.get(Setting,"shared_load_state")
    payload=json.dumps({"state":state,"at":at})
    if setting: setting.value=payload
    else: db.session.add(Setting(key="shared_load_state",value=payload))
    result=saved.count
    db.session.commit()
    return jsonify(count=result)

@api.post("/device/truck-laps")
def receive_truck_laps():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("device_id"), str):
        return error("Expected a JSON object with device_id.", 400)
    if not device_token_matches(data["device_id"], request.headers.get("X-Device-Token")):
        return error("Invalid device credentials.", 401)
    counts = data.get("laps")
    if (not isinstance(counts, dict) or set(counts) != {"1", "2", "3"}
            or any(type(count) is not int or not 0 <= count <= 0xFFFFFFFF
                   for count in counts.values())):
        return error("laps must contain nonnegative integer counts for levels 1, 2 and 3.", 400)

    states = data.get("truck_states")
    if states is not None:
        if (not isinstance(states, dict) or set(states) - {"1", "2", "3"}
                or any(not isinstance(v, dict) or v.get("state") not in ("LOADED", "EMPTY", "UNKNOWN", "LOAD DETECTED", "UNDETECTED", "OFFLINE", "SETUP REQUIRED")
                       or not isinstance(v.get("at"), str) or len(v["at"]) > 40 for v in states.values())):
            return error("Invalid truck_states.", 400)

    # Serialize the read and update so concurrent retries cannot credit the same laps.
    db.session.rollback()
    db.session.execute(text("BEGIN IMMEDIATE"))
    updated_at = now_ist()
    new_laps = 0
    for level in (1, 2, 3):
        count = counts[str(level)]
        saved = db.session.get(TruckLap, level)
        if saved is None:
            db.session.add(TruckLap(level=level, count=count, updated_at=updated_at))
            new_laps += count
        elif count > saved.count:
            for lap_number in range(saved.count + 1, count + 1):
                db.session.add(TruckLapRecord(level=level, lap_number=lap_number, detected_at=updated_at))
            new_laps += count - saved.count
            saved.count = count
            saved.updated_at = updated_at
    if states is not None:
        row = db.session.get(Setting, "truck_load_states")
        payload = json.dumps(states)
        if row:
            row.value = payload
        else:
            db.session.add(Setting(key="truck_load_states", value=payload))
    if new_laps:
        date = updated_at[:10]
        tonnes = new_laps * current_app.config["TONNES_PER_LAP"]
        daily = db.session.get(DailyLapProduction, date)
        if daily is None:
            db.session.add(DailyLapProduction(production_date=date, laps=new_laps, tonnes=tonnes))
        else:
            daily.laps += new_laps
            daily.tonnes += tonnes
    db.session.commit()
    return jsonify(laps=truck_lap_totals())


@api.post("/device/truck-laps/reset")
def reset_device_truck_laps():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("device_id"), str):
        return error("Expected a JSON object with device_id.", 400)
    if not device_token_matches(data["device_id"], request.headers.get("X-Device-Token")):
        return error("Invalid device credentials.", 401)
    updated_at = now_ist()
    for level in (1, 2, 3):
        saved = db.session.get(TruckLap, level)
        if saved is None:
            db.session.add(TruckLap(level=level, count=0, updated_at=updated_at))
        else:
            saved.count = 0
            saved.updated_at = updated_at
    daily = db.session.get(DailyLapProduction, today_ist())
    if daily is not None:
        daily.laps = 0
        daily.tonnes = 0.0
        daily.updated_at = updated_at
    db.session.commit()
    return jsonify(laps=truck_lap_totals())


def truck_lap_totals():
    saved = {row.level: row for row in TruckLap.query.all()}
    return [
        {"level": level, "count": saved[level].count if level in saved else 0,
         "updated_at": saved[level].updated_at if level in saved else None}
        for level in (1, 2, 3)
    ]


@api.get("/trucks")
@require_scope("user")
def trucks():
    trips = TruckTrip.query.order_by(desc(TruckTrip.id)).limit(25).all()
    state_row = db.session.get(Setting, "truck_load_states")
    shared_row = db.session.get(Setting, "shared_load_state")
    states = json.loads(state_row.value) if state_row else {}
    if shared_row: states["shared"]=json.loads(shared_row.value)
    return jsonify(laps=truck_lap_totals(),
                   truck_states=states,
                   active_trips=TruckTrip.query.filter_by(status="IN_PROGRESS").count(),
                   completed_trips=TruckTrip.query.filter_by(status="COMPLETED").count(),
                   lap_records=[{"id": row.id, "level": row.level, "lap_number": row.lap_number,
                                 "detected_at": row.detected_at}
                                for row in TruckLapRecord.query.order_by(desc(TruckLapRecord.id)).limit(100).all()],
                   trips=[_trip_payload(trip) for trip in trips])


@api.get("/lap-detection/config")
@require_scope("user")
def lap_detection_config():
    service = net.truck.rstrip("/")
    try:
        response = requests.get(service + "/api/config", timeout=(0.5, 2))
        response.raise_for_status()
        return jsonify(response.json())
    except (requests.RequestException, ValueError) as exc:
        return jsonify(error="Lap detector is unavailable: " + str(exc)), 502


@api.post("/lap-detection/config")
@require_scope("user")
def save_lap_detection_config():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("A JSON detection region is required.", 400)
    service = net.truck.rstrip("/")
    try:
        response = requests.post(service + "/api/config", json=data, timeout=(0.5, 2))
        if not response.ok:
            try:
                message = response.json().get("error", "Could not save the detection region.")
            except ValueError:
                message = "Could not save the detection region."
            status = response.status_code if 400 <= response.status_code < 500 else 502
            return error(message, status)
        return jsonify(response.json())
    except (requests.RequestException, ValueError) as exc:
        return error("Lap detector is unavailable: " + str(exc), 502)


@api.get("/lap-detection/frame.jpg")
@require_scope("user")
def lap_detection_frame():
    service = net.truck.rstrip("/")
    try:
        response = requests.get(service + "/api/frame.jpg", timeout=(0.5, 2))
        if not response.ok:
            return Response(response.content, status=response.status_code,
                            mimetype="application/json", headers={"Cache-Control": "no-store"})
        return Response(response.content, mimetype="image/jpeg",
                        headers={"Cache-Control": "no-store"})
    except requests.RequestException as exc:
        return jsonify(error="Lap detector camera frame is unavailable: " + str(exc)), 502


def _trip_payload(trip):
    return {"id": trip.id, "truck_id": trip.truck_id, "started_at": trip.started_at,
            "ended_at": trip.ended_at, "tonnes": trip.tonnes, "status": trip.status}


@api.get("/trucks/trips")
@require_scope("user")
def truck_trips():
    return jsonify(trips=[_trip_payload(trip) for trip in TruckTrip.query.order_by(desc(TruckTrip.id)).limit(500).all()])


@api.get("/production")
@require_scope("user")
def production():
    return jsonify(_production_summary(request.args.get("date")))


@api.get("/production/config")
@require_scope("user")
def get_production_config():
    return jsonify(config=production_config())


@api.put("/production/config")
@require_scope("user")
def put_production_config():
    data = request.get_json(silent=True)
    bounds = {"extractor_rpm_at_100_pwm": (0, 100000), "extractor_target_rotations": (0, 1000000000),
              "heap_max_cm": (0.1, 10000), "heap_target_percent": (1, 100)}
    if not isinstance(data, dict) or set(data) != set(bounds):
        return error("Provide all production settings.", 400)
    for key, (lo, hi) in bounds.items():
        if type(data[key]) not in (int, float) or not lo <= data[key] <= hi:
            return error(f"Invalid {key}.", 400)
    settings = control_settings_payload()
    if data["heap_max_cm"] <= settings["heap_min_height_cm"] or (
            0 < settings["heap_empty_reference_cm"] < data["heap_max_cm"]):
        return error("Heap maximum conflicts with the control limits.", 400)
    maximum = db.session.get(Setting, "heap_max_height_cm")
    if maximum:
        maximum.value = str(data["heap_max_cm"])
    else:
        db.session.add(Setting(key="heap_max_height_cm", value=str(data["heap_max_cm"])))
    row = db.session.get(Setting, "production_signal_config")
    if row:
        row.value = json.dumps(data)
    else:
        db.session.add(Setting(key="production_signal_config", value=json.dumps(data)))
    db.session.commit()
    return jsonify(config=data)


@api.get("/production/target")
@require_scope("user")
def production_target():
    target = db.session.get(ProductionTarget, today_ist())
    return jsonify(production_date=today_ist(), target_tonnes=target.tonnes if target else 1000.0)


@api.put("/production/target")
@require_scope("user")
def update_production_target():
    data = request.get_json(silent=True) or {}
    tonnes = data.get("target_tonnes")
    date = data.get("production_date", today_ist())
    if not isinstance(tonnes, (int, float)) or isinstance(tonnes, bool) or not 1 <= tonnes <= 1_000_000:
        return error("target_tonnes must be between 1 and 1000000", 400)
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return error("production_date must use YYYY-MM-DD", 400)
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return error("production_date is not a valid date", 400)
    target = db.session.get(ProductionTarget, date) or ProductionTarget(production_date=date, tonnes=tonnes, updated_at=now_ist())
    target.tonnes, target.updated_at = float(tonnes), now_ist()
    db.session.add(target)
    db.session.commit()
    return jsonify(_production_summary(date)), 200


@api.get("/workfront")
@require_scope("user")
def workfront():
    return jsonify(workfronts=[{"id": item.id, "name": item.name, "status": item.status, "updated_at": item.updated_at}
                               for item in Workfront.query.order_by(Workfront.id).all()])


@api.post("/workfront/status")
@require_scope("user")
def update_workfront():
    data = request.get_json(silent=True) or {}
    status = data.get("status")
    if status not in {"AVAILABLE", "RESTRICTED", "UNAVAILABLE"}:
        return error("status must be AVAILABLE, RESTRICTED, or UNAVAILABLE", 400)
    item = db.session.get(Workfront, data.get("workfront_id", "WF-01"))
    if not item:
        return error("Workfront not found", 404)
    item.status, item.updated_at = status, now_ist()
    db.session.add(Event(category="WORKFRONT", message=f"{item.name} set to {status}", timestamp=item.updated_at))
    db.session.commit()
    return jsonify(id=item.id, name=item.name, status=item.status, updated_at=item.updated_at)


@api.get("/delays")
@require_scope("user")
def delays():
    items = OperationalDelay.query.order_by(desc(OperationalDelay.id)).limit(200).all()
    return jsonify(delays=[{"id": item.id, "category": item.category, "description": item.description,
                            "started_at": item.started_at, "ended_at": item.ended_at, "status": item.status} for item in items])


@api.post("/delays")
@require_scope("user")
def create_delay():
    data = request.get_json(silent=True) or {}
    if data.get("action") == "close":
        item = db.session.get(OperationalDelay, data.get("id"))
        if not item or item.status != "OPEN":
            return error("Open delay not found", 404)
        item.ended_at, item.status = now_ist(), "CLOSED"
        db.session.commit()
        return jsonify(id=item.id, category=item.category, description=item.description, started_at=item.started_at,
                       ended_at=item.ended_at, status=item.status)
    category, description = data.get("category"), data.get("description")
    if category not in {"EQUIPMENT", "WEATHER", "SAFETY", "LOGISTICS", "OTHER"}:
        return error("Invalid delay category", 400)
    if not isinstance(description, str) or not description.strip() or len(description) > 300:
        return error("description is required (maximum 300 characters)", 400)
    item = OperationalDelay(category=category, description=description.strip(), started_at=now_ist(), status="OPEN")
    db.session.add(item)
    db.session.commit()
    return jsonify(id=item.id, category=item.category, description=item.description, started_at=item.started_at,
                   ended_at=item.ended_at, status=item.status), 201


@api.get("/events")
@require_scope("user")
def events():
    rows = Event.query.filter(Event.category != "TELEMETRY").order_by(desc(Event.id)).limit(100).all()
    return jsonify(events=[{"id": row.id, "category": row.category, "message": row.message, "timestamp": row.timestamp} for row in rows])


def _event_embed_key(create=False):
    row = db.session.get(Setting, "event_embed_key")
    if not row and create:
        row = Setting(key="event_embed_key", value=secrets.token_urlsafe(32))
        db.session.add(row)
        db.session.commit()
    return row.value if row else None


def _valid_event_embed_key(value):
    expected = _event_embed_key()
    return bool(expected and value and secrets.compare_digest(str(value), expected))


@api.get("/embed/events")
def embedded_events_widget():
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Event widget link is invalid or revoked", 404)
    response = Response(EVENT_WIDGET_HTML, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "frame-ancestors *"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@api.get("/embed/events/data")
def embedded_events_data():
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Event widget link is invalid or revoked", 404)
    rows = Event.query.filter(Event.category != "TELEMETRY").order_by(desc(Event.id)).limit(20).all()
    response = jsonify(events=[{"id": row.id, "category": row.category,
                                "message": row.message, "timestamp": row.timestamp} for row in rows])
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


# Standalone widgets can be opened directly or placed in an iframe.
EMBED_WIDGETS = {
    "truck-logistics": "Truck logistics",
    "coal-conveyor": "Coal conveyor + heap",
    "coal-extractor": "Coal extractor",
    "truck-lap-detection": "Truck lap detection",
    "haulage-records": "Haulage records",
    "lap-detection": "Truck lap detection",
    "truck-stopping": "Truck logistics and trip tracking",
    "stone-detection": "Stone detection",
    "coal-extraction": "Coal extraction conveyor",
    "events": "MineOps events",
    "ultrasonic-reading": "Heap height",
    "daily-target": "Daily production target",
    "production-summary": "Production summary",
}
EMBED_WIDGET_EQUIPMENT = {
    "truck-logistics": "conveyor", "truck-stopping": "conveyor",
    "coal-conveyor": "stone", "coal-extractor": "stacker",
    "coal-extraction": "stacker",
}

EMBED_WIDGET_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MineOps Widget</title><style>
*{box-sizing:border-box}
html,body{width:100%;height:100%;margin:0;padding:0;background:transparent !important;color:#ffffff;font:11px/1.35 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;overflow:hidden;display:flex;align-items:center;justify-content:center}
::-webkit-scrollbar{display:none}
main{width:310px;height:212px;max-width:100%;margin:0;background:rgba(15,23,42,.38);backdrop-filter:blur(16px) saturate(180%);-webkit-backdrop-filter:blur(16px) saturate(180%);border:1px solid rgba(148,163,184,.38);border-radius:18px;overflow:hidden;box-shadow:0 10px 30px -5px rgba(0,0,0,.35),inset 0 0 20px rgba(56,189,248,.12);display:flex;flex-direction:column;user-select:none}
header{height:44px;display:flex;align-items:center;justify-content:space-between;gap:8px;padding:8px 14px;border-bottom:1px solid rgba(255,255,255,.14);flex-shrink:0}
h1{font-size:18px;font-weight:800;letter-spacing:.05em;text-transform:uppercase;margin:0;color:#e0f2fe;text-shadow:0 1px 4px rgba(0,0,0,.95),0 0 6px rgba(0,0,0,.7);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.status{font-size:10px;font-weight:700;color:rgba(255,255,255,.8);white-space:nowrap;text-shadow:0 1px 3px rgba(0,0,0,.85)}
section{flex:1;padding:10px 12px;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;overflow:hidden}
.item{padding:7px 9px;border:1px solid rgba(255,255,255,.22);border-radius:12px;overflow:hidden;background:rgba(255,255,255,.10)}
.label{display:block;font-size:11px;font-weight:700;color:rgba(255,255,255,.82);text-transform:uppercase;letter-spacing:.04em;text-shadow:0 1px 2px rgba(0,0,0,.8);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.value{display:block;margin-top:2px;font-weight:800;font-size:22px;line-height:1.15;color:#ffffff;font-variant-numeric:tabular-nums;text-shadow:0 1px 4px rgba(0,0,0,.9);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.empty{margin:auto;padding:18px;color:rgba(255,255,255,.8);text-align:center;font-size:13px;text-shadow:0 1px 3px rgba(0,0,0,.85)}
.actions{display:flex;gap:8px;margin:0 0 7px}
.actions button{border:1px solid rgba(255,255,255,.28);border-radius:10px;padding:7px 14px;color:#fff;font-size:13px;font-weight:800;letter-spacing:.05em;cursor:pointer;box-shadow:0 4px 12px rgba(0,0,0,.35);text-shadow:0 1px 2px rgba(0,0,0,.7);transition:transform .12s ease,filter .15s ease}
.actions button:hover:not(:disabled){filter:brightness(1.1)}
.actions button:active:not(:disabled){transform:scale(.94)}
.actions .on{background:#22c55e}
.actions .off{background:#ef4444}
.actions button:disabled{opacity:.5;cursor:wait}
.details{font-size:11px;font-weight:600;line-height:1.3;color:rgba(255,255,255,.88);padding:5px 9px;border-radius:10px;background:rgba(255,255,255,.08);border:1px solid rgba(255,255,255,.16);max-height:36px;overflow:hidden;overflow-wrap:anywhere;text-shadow:0 1px 2px rgba(0,0,0,.85)}
.height-only{flex:1;display:flex;align-items:baseline;justify-content:center;gap:6px;color:#ffffff;padding-top:4px}
.height-only .num{font-size:36px;font-weight:800;line-height:1;color:#ffffff;font-variant-numeric:tabular-nums;text-shadow:0 1px 4px rgba(0,0,0,.95),0 0 6px rgba(0,0,0,.7)}
.height-only .unit{font-size:16px;font-weight:700;color:rgba(255,255,255,.88);text-shadow:0 1px 3px rgba(0,0,0,.85)}
.table-wrap{display:none}
main.control-widget{width:300px;height:106px;border-radius:14px;background:rgba(15,23,42,.46);backdrop-filter:blur(12px) saturate(160%);-webkit-backdrop-filter:blur(12px) saturate(160%);border:1px solid rgba(255,255,255,.22);box-shadow:0 4px 16px rgba(0,0,0,.35)}
main.control-widget header{display:none}
main.control-widget section{height:100%;padding:7px;display:flex;flex-direction:column;justify-content:space-between;gap:7px}
main.control-widget .actions{width:100%;flex:1;gap:6px;margin:0;align-items:stretch}
main.control-widget .actions button{flex:1;height:100%;padding:0 10px;border-radius:10px;font-size:20px;font-weight:800;letter-spacing:.05em;color:#ffffff;background:rgba(15,23,42,.55);border:1px solid rgba(255,255,255,.12);box-shadow:none;text-shadow:0 1px 2px rgba(0,0,0,.75);transition:background .15s ease,border-color .15s ease,transform .1s ease}
main.control-widget .actions button.on.active{background:#22c55e;border-color:rgba(255,255,255,.28);box-shadow:0 2px 10px rgba(34,197,94,.35)}
main.control-widget .actions button.off.active{background:#ef4444;border-color:rgba(255,255,255,.28);box-shadow:0 2px 10px rgba(239,68,68,.35)}
main.control-widget .actions button:hover:not(:disabled){border-color:rgba(255,255,255,.32);filter:brightness(1.08)}
main.control-widget .actions button:active:not(:disabled){transform:scale(.96)}
main.control-widget .pwm-row{display:flex;align-items:center;gap:8px;height:38px;padding:0 8px;border-radius:10px;background:rgba(15,23,42,.55);border:1px solid rgba(255,255,255,.14)}
main.control-widget .pwm-lbl{font-size:20px;font-weight:800;letter-spacing:.04em;color:#e0f2fe;white-space:nowrap}
main.control-widget .pwm-range{flex:1;min-width:0;height:6px;accent-color:#38bdf8;cursor:pointer;margin:0}
main.control-widget .pwm-val{font-size:20px;font-weight:800;color:#ffffff;min-width:56px;text-align:right;font-variant-numeric:tabular-nums}
main.height-widget{width:230px;height:112px;border-radius:18px;background:rgba(194,65,12,.30);border:1px solid rgba(251,146,60,.45);box-shadow:0 10px 30px -5px rgba(0,0,0,.35),inset 0 0 20px rgba(249,115,22,.2)}
main.height-widget header{height:38px;padding:7px 14px;border-bottom:1px solid rgba(255,255,255,.15)}
main.height-widget h1{font-size:18px;color:#fdba74}
main.height-widget section{height:72px;padding:6px 10px;justify-content:center}
main.height-widget .height-only{padding-top:0;align-items:baseline}
main.height-widget .height-only .num{font-size:36px}
main.height-widget .height-only .unit{font-size:15px}
main.target-widget{width:580px;height:178px;border-radius:16px;background:rgba(15,23,42,.56);backdrop-filter:blur(14px) saturate(160%);-webkit-backdrop-filter:blur(14px) saturate(160%);border:1px solid rgba(148,163,184,.38);box-shadow:0 10px 28px rgba(0,0,0,.4)}
main.target-widget header{height:48px;padding:8px 16px}
main.target-widget h1{font-size:22px;color:#e0f2fe}
main.target-widget .status{font-size:20px}
main.target-widget section{padding:12px 16px;justify-content:center}
.target-form{display:grid;grid-template-columns:1.15fr .85fr auto;gap:12px;align-items:end}
.target-field{display:flex;flex-direction:column;gap:6px;font-size:20px;font-weight:800;color:#e2e8f0;text-transform:uppercase;letter-spacing:.03em}
.target-field input{width:100%;height:46px;border-radius:10px;border:1px solid rgba(255,255,255,.22);background:rgba(15,23,42,.7);color:#ffffff;padding:0 10px;font-size:20px;font-weight:700;outline:none}
.target-save{height:46px;padding:0 18px;border-radius:10px;border:1px solid rgba(255,255,255,.25);background:#0ea5e9;color:#ffffff;font-size:20px;font-weight:800;cursor:pointer;white-space:nowrap}
.target-save:hover{filter:brightness(1.1)}
.target-save:disabled{opacity:.6;cursor:wait}
main.prod-widget{width:640px;height:286px;border-radius:16px;background:rgba(15,23,42,.56);backdrop-filter:blur(14px) saturate(160%);-webkit-backdrop-filter:blur(14px) saturate(160%);border:1px solid rgba(148,163,184,.38);box-shadow:0 10px 28px rgba(0,0,0,.4)}
main.prod-widget header{height:46px;padding:8px 16px}
main.prod-widget h1{font-size:20px;color:#e0f2fe}
main.prod-widget .status{font-size:16px}
main.prod-widget section{padding:12px 14px;justify-content:center}
.prod-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;width:100%}
.prod-card{padding:10px 14px;border-radius:12px;background:rgba(255,255,255,.09);border:1px solid rgba(255,255,255,.2);display:flex;flex-direction:column;gap:3px}
.prod-lbl{font-size:16px;font-weight:800;color:#cbd5e1;text-transform:uppercase;letter-spacing:.03em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.prod-val{font-size:28px;font-weight:800;color:#ffffff;line-height:1.15;font-variant-numeric:tabular-nums;text-shadow:0 1px 4px rgba(0,0,0,.9)}
.prod-sub{font-size:15px;font-weight:600;color:#94a3b8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
</style></head><body><main id="widget-shell"><header><h1 id="title">MineOps Widget</h1><span id="status" class="status" hidden></span></header><section id="content"><div class="empty">Loading…</div></section></main>
<script>
"use strict";
const key=new URL(location.href).searchParams.get("key")||"";
const widget=location.pathname.split("/").filter(Boolean).at(-1)||"events";
const controlledWidgets=new Set(["truck-logistics","truck-stopping","coal-conveyor","coal-extractor","coal-extraction"]);
const title=document.getElementById("title"),status=document.getElementById("status"),content=document.getElementById("content"),shell=document.getElementById("widget-shell");
function node(tag,cls,value){const n=document.createElement(tag);n.className=cls;n.textContent=value;return n;}
function compact(widget,d){
  const metrics=[];let detail="";
  if(widget==="events"){
    const e=d.recent_events?.[0];metrics.push(["Recent events",d.recent_events?.length||0],["Latest",e?.category||"—"]);detail=e?((e.message||"")+" · "+(e.timestamp||"")):"No events recorded";
  }else if(["truck-lap-detection","lap-detection"].includes(widget)){
    for(const level of d.levels||[])metrics.push(["Level "+level.level,level.count+" laps"]);
    const e=d.recent_lap_records?.[0];detail=e?"Latest pass · L"+e.level+" · lap "+e.lap_number+" · "+e.detected_at:"Waiting for lap detection";
  }else if(["haulage-records","truck-stopping","truck-logistics"].includes(widget)){
    metrics.push(["Active trips",d.active_trips||0],["Completed",d.completed_trips||0]);
    const e=d.recent_trips?.[0];detail=e?"Latest · "+(e.truck_id||"Truck")+" · "+(e.status||"—")+" · "+(e.started_at||""):"No haulage trips recorded";
  }else if(widget==="stone-detection"){
    const e=d.latest_event||{};metrics.push(["Detector",d.available===false?"OFFLINE":(d.state||d.status||"ONLINE")],["Events",d.event_count??d.count??"—"]);
    detail="Latest detection · "+(e.confidence!=null?Math.round(Number(e.confidence)*100)+"% confidence":(d.latest_at||"waiting"));
  }else if(widget==="controller"){
    const devices=d.devices||[];metrics.push(["ESP32",devices[0]?.status||"OFFLINE"],["Idle stop",d.settings?.idle_stop_enabled?d.settings.idle_stop_minutes+" min":"Disabled"]);detail=devices[0]?.last_seen?"Last seen · "+devices[0].last_seen:"No controller report";
  }else{
    const sensors=d.sensors||d.logistics_motor?.sensors||[],s=sensors[0],pending=d.pending_commands||d.logistics_motor?.pending_commands||[];
    metrics.push(["Drive",pending[0]?pending[0].action.toUpperCase():(s?.communication_state||"WAITING")]);
    const values=s?.values||{};for(const [k,v] of Object.entries(values).slice(0,2))metrics.push([k.replaceAll("_"," "),v]);
    detail=s?"Updated · "+(s.timestamp||""):"Waiting for motor telemetry";
  }
  return {metrics:metrics.slice(0,4),detail};
}
let pwmDragging=false;
async function sendPwm(pwm){
  try{
    const response=await fetch("/api/embed/widget-pwm/"+encodeURIComponent(widget)+"?key="+encodeURIComponent(key),{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pwm})});
    if(!response.ok)throw new Error("PWM update failed");
    setTimeout(refresh,500);
  }catch(_err){}
}
async function refresh(){
  if(pwmDragging||shell.classList.contains("target-widget"))return;
  try{
    const response=await fetch("/api/embed/widget-data/"+encodeURIComponent(widget)+"?key="+encodeURIComponent(key),{cache:"no-store"});
    const data=await response.json();if(!response.ok)throw new Error(data.error||"Widget link unavailable");
    title.textContent=data.title;content.replaceChildren();
    const equipment={"truck-logistics":"conveyor","truck-stopping":"conveyor","coal-conveyor":"stone","coal-extractor":"stacker","coal-extraction":"stacker"};
    if(equipment[widget]){
      shell.classList.add("control-widget");
      const actions=node("div","actions","");
      const sensors=data.data?.sensors||data.data?.logistics_motor?.sensors||[];
      const pending=data.data?.pending_commands||data.data?.logistics_motor?.pending_commands||[];
      const motor=sensors.find(s=>String(s?.sensor_id||"").startsWith("MOTOR_"))||sensors[0];
      const commandedOn=motor?.values?.commanded_on;
      const rawState=(pending[0]?.action||(typeof commandedOn==="boolean"?commandedOn:motor?.values?.state??motor?.values?.motor_state??"")).toString().toLowerCase();
      const isOn=["start","on","running","active","1","true"].includes(rawState);
      const isOff=!isOn;
      const choices=[["start","ON",isOn],["stop","OFF",isOff]];
      for(const [action,label,active] of choices){const cls=(action==="stop"?"off":"on")+(active?" active":"");const button=node("button",cls,label);button.type="button";button.onclick=()=>{for(const b of actions.querySelectorAll("button"))b.classList.remove("active");button.classList.add("active");sendCommand(action,button);};actions.appendChild(button);}
      content.appendChild(actions);
      const pwmVal=Number(data.data?.pwm_percent??20);
      const pwmRow=node("div","pwm-row","");
      const pwmLbl=node("span","pwm-lbl","PWM");
      const slider=document.createElement("input");
      slider.type="range";slider.min="1";slider.max="100";slider.value=String(pwmVal);slider.className="pwm-range";
      const valText=node("span","pwm-val",pwmVal+"%");
      slider.onpointerdown=()=>{pwmDragging=true;};
      slider.oninput=()=>{valText.textContent=slider.value+"%";};
      slider.onchange=()=>{pwmDragging=false;valText.textContent=slider.value+"%";sendPwm(Number(slider.value));};
      slider.onpointerup=()=>{pwmDragging=false;};
      pwmRow.append(pwmLbl,slider,valText);
      content.appendChild(pwmRow);
      status.textContent="";
      if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"connected",count:0},"*");
      return;
    }
    if(widget==="production-summary"){
      shell.classList.add("prod-widget");
      const d=data.data||{},s=d.signals||{};
      const fmt=v=>typeof v==="number"&&Number.isFinite(v)?v.toLocaleString("en-IN",{maximumFractionDigits:2}):"—";
      const cards=[
        ["Extractor rotations",fmt(s.extractor_rotations),(typeof s.rpm==="number"?fmt(s.rpm)+" RPM":"0 RPM")+" · "+(s.rpm_source||"PWM estimate")],
        ["Target achieved",fmt(d.achievement_percent)+"%",d.production_date||"—"],
        ["Estimated production",fmt(d.actual_tonnes)+" t",fmt(d.lap_count)+" laps · "+fmt(d.tonnes_per_lap)+" t/lap"],
        ["Daily target",fmt(d.target_tonnes)+" t","Target"]
      ];
      const grid=node("div","prod-grid","");
      for(const [lbl,val,sub] of cards){
        const c=node("div","prod-card","");
        c.append(node("span","prod-lbl",lbl),node("span","prod-val",val),node("span","prod-sub",sub));
        grid.appendChild(c);
      }
      content.appendChild(grid);
      status.textContent="Live · "+new Date().toLocaleTimeString();status.hidden=false;
      if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"connected",count:4},"*");
      return;
    }
    if(widget==="daily-target"){
      shell.classList.add("target-widget");
      const form=document.createElement("form");form.className="target-form";
      const dWrap=node("label","target-field","Date");
      const dIn=document.createElement("input");dIn.type="date";dIn.value=data.data?.production_date||"";dIn.required=true;
      dWrap.appendChild(dIn);
      const tWrap=node("label","target-field","Target (t)");
      const tIn=document.createElement("input");tIn.type="number";tIn.min="1";tIn.max="1000000";tIn.step="any";tIn.value=data.data?.target_tonnes??1000;tIn.required=true;
      tWrap.appendChild(tIn);
      const btn=node("button","target-save","Save target");btn.type="submit";
      form.append(dWrap,tWrap,btn);
      form.onsubmit=async e=>{
        e.preventDefault();btn.disabled=true;status.hidden=false;status.textContent="Saving…";
        try{
          const r=await fetch("/api/embed/widget-target?key="+encodeURIComponent(key),{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({production_date:dIn.value,target_tonnes:Number(tIn.value)})});
          const res=await r.json();if(!r.ok)throw new Error(res.error||"Save failed");
          status.textContent="Saved · "+res.target_tonnes+" t";
        }catch(err){status.textContent=err.message;}
        finally{btn.disabled=false;}
      };
      dIn.onchange=async ()=>{
        const r=await fetch("/api/embed/widget-data/daily-target?key="+encodeURIComponent(key)+"&date="+encodeURIComponent(dIn.value),{cache:"no-store"});
        if(r.ok){const j=await r.json();tIn.value=j.data?.target_tonnes??1000;}
      };
      content.appendChild(form);
      status.textContent="";status.hidden=true;
      if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"connected",count:1},"*");
      return;
    }
    if(widget==="ultrasonic-reading"){
      shell.classList.add("height-widget");
      const values=data.data?.sensor?.values||{};
      const valid=typeof values.heap_percent==="number"&&Number.isFinite(values.heap_percent);
      const display=node("div","height-only","");
      display.append(node("span","num",valid?values.heap_percent.toFixed(2):"—"),node("span","unit","%"));
      content.appendChild(display);
      status.textContent="";status.hidden=true;
      if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"connected",count:1},"*");
      return;
    }
    const view=compact(widget,data.data),grid=node("div","grid","");
    for(const [label,value] of view.metrics){const card=node("div","item","");card.append(node("span","label",label),node("span","value",String(value??"—")));grid.appendChild(card);}
    content.appendChild(grid);content.appendChild(node("div","details",view.detail));status.textContent="Live · "+new Date().toLocaleTimeString();
    if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"connected",count:grid.children.length},"*");
  }catch(error){
    if(controlledWidgets.has(widget)){
      // Keep control widgets silent: no popup, alert banner, or inline error on ON/OFF.
      status.textContent="";status.hidden=true;
      return;
    }
    content.replaceChildren(node("div","empty",error.message));status.textContent="Unavailable";
    if(window.parent!==window)window.parent.postMessage({type:"mineops-widget",widget,status:"error",message:error.message},"*");
  }
}
async function sendCommand(action,button){
  button.disabled=true;
  try{let response=await fetch("/api/embed/widget-command/"+encodeURIComponent(widget)+"?key="+encodeURIComponent(key),{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action})});let data=await response.json();if(!response.ok)throw new Error(data.error||"Command failed");for(let i=0;i<22&&data.status==="PENDING";i++){await new Promise(resolve=>setTimeout(resolve,800));response=await fetch("/api/embed/widget-command-status/"+encodeURIComponent(data.command_id)+"?key="+encodeURIComponent(key),{cache:"no-store"});data=await response.json();if(!response.ok)throw new Error(data.error||"Could not read command status");}setTimeout(refresh,700);}
  catch(error){console.error("MineOps widget command failed",error);}finally{button.disabled=false;}
}
refresh();setInterval(refresh,5000);
</script></body></html>"""


@api.get("/embed/<widget>")
def embedded_readonly_widget(widget):
    if widget not in EMBED_WIDGETS:
        return error("Unknown widget", 404)
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget link is invalid or revoked", 404)
    response = Response(EMBED_WIDGET_HTML, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    response.headers["Content-Security-Policy"] = "frame-ancestors *"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@api.get("/embed/widget-data/<widget>")
def embedded_readonly_widget_data(widget):
    if widget not in EMBED_WIDGETS:
        return error("Unknown widget", 404)
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget link is invalid or revoked", 404)
    data = {}
    try:
        if widget == "events":
            rows = Event.query.filter(Event.category != "TELEMETRY").order_by(desc(Event.id)).limit(20).all()
            data = {"recent_events": [{"category": row.category, "message": row.message,
                                      "timestamp": row.timestamp} for row in rows]}
        elif widget in {"lap-detection", "truck-lap-detection"}:
            data = {"levels": truck_lap_totals(),
                    "recent_lap_records": [{"level": row.level, "lap_number": row.lap_number,
                                             "detected_at": row.detected_at}
                                            for row in TruckLapRecord.query.order_by(desc(TruckLapRecord.id)).limit(12).all()]}
        elif widget in {"truck-stopping", "truck-logistics", "haulage-records"}:
            trips = TruckTrip.query.order_by(desc(TruckTrip.id)).limit(10).all()
            data = {"active_trips": TruckTrip.query.filter_by(status="IN_PROGRESS").count(),
                    "completed_trips": TruckTrip.query.filter_by(status="COMPLETED").count(),
                    "lap_totals": truck_lap_totals(),
                    "recent_trips": [_trip_payload(row) for row in trips],
                    "pwm_percent": control_settings_payload()["truck_pwm"],
                    "logistics_motor": {
                        "sensors": [_reading_payload(item) for item in _live_telemetry().latest_readings("conveyor")],
                        "pending_commands": [_command_payload(item) for item in Command.query.filter_by(
                            equipment="conveyor", status="PENDING").all()]}}
        elif widget == "stone-detection":
            base = current_app.config.get("STONE_DETECTOR_URL", net.stone).rstrip("/")
            try:
                result = requests.get(base + "/stats", timeout=(0.4, 1.2))
                result.raise_for_status()
                data = result.json()
            except (requests.RequestException, ValueError):
                data = {"available": False, "status": "Detector offline"}
        elif widget in {"coal-conveyor", "coal-extractor", "coal-extraction"}:
            equipment = {"coal-conveyor": "stone", "coal-extractor": "stacker",
                         "coal-extraction": "stacker"}[widget]
            readings = _live_telemetry().latest_readings(equipment)
            data = {"equipment": equipment,
                    "pwm_percent": control_settings_payload()[
                        "conveyor_pwm" if equipment == "stone" else "extractor_pwm"
                    ],
                    "sensors": [_reading_payload(item) for item in readings],
                    "pending_commands": [_command_payload(item) for item in Command.query.filter_by(
                        equipment=equipment, status="PENDING").all()]}
        elif widget == "ultrasonic-reading":
            reading = _latest_heap_height_reading()
            data = {"sensor": _reading_payload(reading) if reading else None}
        elif widget == "daily-target":
            date = request.args.get("date") or today_ist()
            target = db.session.get(ProductionTarget, date)
            data = {"production_date": date,
                    "target_tonnes": target.tonnes if target else 1000.0}
        elif widget == "production-summary":
            data = _production_summary()
        elif widget == "controller":
            data = {"devices": [_device_payload(item) for item in _live_telemetry().devices()],
                    "settings": control_settings_payload()}
    except SQLAlchemyError:
        db.session.rollback()
        data = {"available": False, "status": "Data temporarily unavailable"}
    response = jsonify(title=EMBED_WIDGETS[widget], data=data)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@api.post("/embed/widget-command/<widget>")
def embedded_widget_command(widget):
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget control link is invalid or revoked", 404)
    equipment = EMBED_WIDGET_EQUIPMENT.get(widget)
    if not equipment:
        return error("This widget has no motor control", 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("action") not in ALLOWED_COMMANDS.get(equipment, set()):
        return error("Unsupported action for this widget", 400)
    _record_dashboard_activity()
    return _queue_command(equipment)


@api.post("/embed/widget-pwm/<widget>")
def embedded_widget_pwm(widget):
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget control link is invalid or revoked", 404)
    pwm_keys = {
        "truck-logistics": "truck_pwm", "truck-stopping": "truck_pwm",
        "coal-conveyor": "conveyor_pwm",
        "coal-extractor": "extractor_pwm", "coal-extraction": "extractor_pwm",
    }
    pwm_key = pwm_keys.get(widget)
    if not pwm_key:
        return error("This widget has no PWM control", 400)
    data = request.get_json(silent=True)
    pwm = data.get("pwm") if isinstance(data, dict) else None
    if isinstance(pwm, bool) or not isinstance(pwm, int) or not 1 <= pwm <= 100:
        return error("pwm must be an integer from 1 to 100", 400)
    row = db.session.get(Setting, pwm_key)
    if row:
        row.value = str(pwm)
    else:
        db.session.add(Setting(key=pwm_key, value=str(pwm)))
    db.session.commit()
    _record_dashboard_activity()
    return jsonify(widget=widget, pwm_key=pwm_key, pwm_percent=pwm)


@api.post("/embed/widget-target")
def embedded_widget_target():
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget control link is invalid or revoked", 404)
    data = request.get_json(silent=True) or {}
    tonnes = data.get("target_tonnes")
    date = data.get("production_date", today_ist())
    if not isinstance(tonnes, (int, float)) or isinstance(tonnes, bool) or not 1 <= tonnes <= 1_000_000:
        return error("target_tonnes must be between 1 and 1000000", 400)
    if not isinstance(date, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        return error("production_date must use YYYY-MM-DD", 400)
    try:
        datetime.strptime(date, "%Y-%m-%d")
    except ValueError:
        return error("production_date is not a valid date", 400)
    target = db.session.get(ProductionTarget, date) or ProductionTarget(
        production_date=date, tonnes=tonnes, updated_at=now_ist()
    )
    target.tonnes, target.updated_at = float(tonnes), now_ist()
    db.session.add(target)
    db.session.commit()
    return jsonify(_production_summary(date)), 200


@api.get("/embed/widget-command-status/<command_id>")
def embedded_widget_command_status(command_id):
    if not _valid_event_embed_key(request.args.get("key", "")):
        return error("Widget control link is invalid or revoked", 404)
    command = db.session.get(Command, command_id)
    if not command:
        return error("Command not found", 404)
    return jsonify(command_id=command.id, equipment=command.equipment,
                   action=command.action, status=command.status,
                   message=(command.result or {}).get("message", ""))


@api.get("/control/widget-links")
@require_scope("user")
def control_widget_links():
    key = _event_embed_key(create=True)
    root = request.url_root.rstrip("/")
    return jsonify(links={name: root + "/api/embed/" + name + "?key=" + key
                          for name in EMBED_WIDGETS},
                   data_links={name: root + "/api/embed/widget-data/" + name + "?key=" + key
                               for name in EMBED_WIDGETS})



HAUL_INSPECTION_HTML = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">\n<title>Haulage detection</title><style>\n*{box-sizing:border-box}body{margin:0;background:#11171d;color:#d9e3ee;font:14px system-ui}\nmain{max-width:1500px;margin:auto;padding:24px}h1,h2,p{margin:0}h1{font-size:27px;font-weight:550}\nh2{font-size:15px}p,small{color:#94a3b5;line-height:1.6}header,.head{display:flex;align-items:center;justify-content:space-between;gap:12px}\n.eyebrow{color:#d8b16d;font-size:11px;letter-spacing:2px;margin-bottom:8px}\na,button{color:#e2c389;background:#252e39;border:1px solid #435063;border-radius:7px;padding:9px 13px;text-decoration:none;font:inherit;cursor:pointer}\n.strip,.card{border:1px solid #34404d;border-radius:9px;background:#1c242d}.strip{padding:12px;margin:20px 0;color:#d8b16d}\n.stats,.grid{display:grid;gap:14px}.stats{grid-template-columns:repeat(3,1fr);margin-bottom:18px}.grid{grid-template-columns:1.7fr 1fr}\n.stat,.head,.meta{padding:15px}.head{border-bottom:1px solid #34404d}\n.stat b{display:block;font-size:25px;margin-top:5px;font-weight:550}\n.feed{aspect-ratio:16/9;background:#10151b;display:grid;place-items:center;position:relative}\n.feed img{width:100%;height:100%;object-fit:contain;position:absolute;inset:0}\n.meta{display:grid;gap:9px}.meta div{display:flex;justify-content:space-between;gap:10px;border-bottom:1px solid #34404d;padding-bottom:8px}\n@media(max-width:720px){.grid,.stats{grid-template-columns:1fr}header{align-items:flex-start;flex-direction:column}}\n</style><main><header><div><div class="eyebrow">MINEOPS · HAULAGE</div><h1>Truck detection control room</h1><p>Live crossing inspection and classification</p></div>\n<a href="calibrate">Adjust detection zones</a></header>\n<div class="strip" id="signal">Connecting to detector…</div><div class="stats" id="stats"></div>\n<div class="grid"><section class="card"><div class="head"><h2>Live inspection</h2><small>RTSP</small></div>\n<div class="feed"><p id="empty">Waiting for camera</p><img id="feed" hidden></div></section>\n<section class="card"><div class="head"><h2>Truck classification</h2></div><div class="meta" id="states">Waiting for detection</div></section></div>\n<section class="card" style="margin-top:18px"><div class="head"><h2>Detector details</h2></div>\n<div class="meta"><div><span>Processing</span><b>OpenCV</b></div><div><span>Calibration</span><a href="calibrate">Open zone editor</a></div></div></section></main>\n<script>\nconst $=id=>document.getElementById(id),base=location.pathname.replace(/\\/$/,\'\');\nfunction card(label,value){const c=document.createElement(\'div\');c.className=\'card stat\';const a=document.createElement(\'small\'),b=document.createElement(\'b\');a.textContent=label;b.textContent=value;c.append(a,b);return c}\nasync function loop(){\ntry{const r=await fetch(base+\'/status\',{cache:\'no-store\'});if(!r.ok)throw Error();\nconst d=await r.json(),live=d.live||d.states||{};\n$(\'signal\').textContent=\'● Detector connected · \'+new Date().toLocaleTimeString();\n$(\'stats\').replaceChildren(...Object.entries(d.laps||{}).map(([k,v])=>card(\'LEVEL \'+k+\' · LAPS\',v)));\n$(\'states\').replaceChildren(...Object.entries(live).map(([k,v])=>{\nconst row=document.createElement(\'div\'),a=document.createElement(\'span\'),b=document.createElement(\'b\');\na.textContent=\'Level \'+k;b.textContent=typeof v===\'string\'?v:(v.state||\'UNKNOWN\');row.append(a,b);return row;\n}));\n}catch{$(\'signal\').textContent=\'● Truck detector unavailable\';}\ntry{const r=await fetch(base+\'/frame.jpg\',{cache:\'no-store\'});if(!r.ok)throw Error();\nconst url=URL.createObjectURL(await r.blob()),img=$(\'feed\'),old=img.dataset.url;\nimg.src=url;img.dataset.url=url;img.hidden=false;$(\'empty\').hidden=true;if(old)URL.revokeObjectURL(old);\n}catch{$(\'feed\').hidden=true;$(\'empty\').hidden=false;}\nsetTimeout(loop,700);\n}loop();\n</script>'

VISUAL_INSPECTION_HTML = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">\n<title>MineOps Visual Editor</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#202126;color:#e6e7ea;font:14px system-ui}\nheader{height:48px;padding:0 18px;background:#17181c;display:flex;align-items:center;justify-content:space-between}\nmain{display:grid;grid-template-columns:minmax(0,1fr) 280px;min-height:calc(100vh - 48px)}\n.stage{background:#111216;display:flex;align-items:center;justify-content:center;position:relative;padding:12px;min-width:0}\ncanvas{width:100%;height:auto;touch-action:none;cursor:crosshair}\naside{background:#27282e;padding:16px;border-left:1px solid #41424a}\nh2,p{margin:0 0 12px}h2{font-size:16px}p,small{color:#a6a9b3;line-height:1.5}\nbutton,select,textarea,a{font:inherit;color:inherit;background:#34353d;border:1px solid #53545e;border-radius:5px;padding:8px}\nbutton,a{cursor:pointer}a{text-decoration:none}button.primary{background:#a2db44;border-color:#a2db44;color:#18200a;font-weight:650}\nlabel{display:block;margin:14px 0 6px}select,textarea,.wide{width:100%}textarea{min-height:135px;font:12px monospace}\n.tabs{display:flex;gap:6px;margin:12px 0}.tabs button{flex:1}.tabs .selected{border-color:#a2db44;color:#b9eb73}\n.live{position:absolute;right:22px;bottom:18px;background:#a22a31;color:white;padding:4px 8px;border-radius:3px;font-size:11px}\n#message{margin-top:14px;white-space:pre-wrap;color:#c5dba6}[hidden]{display:none!important}\n@media(max-width:760px){main{grid-template-columns:1fr}aside{border:0}}\n</style>\n<header><b>MineOps · Visual editor</b><a id="back">Back to viewer</a></header>\n<main><section class="stage"><canvas id="canvas" width="1280" height="720"></canvas><span id="live" class="live">CONNECTING</span></section>\n<aside><h2>Detection area</h2><p>Draw directly over the camera. Freeze the image for precise editing.</p>\n<div class="tabs"><button id="visual" class="selected">Visual mode</button><button id="text">Text mode</button></div>\n<div id="haulOptions" hidden><label>Crossing level</label><select id="level"><option>1</option><option>2</option><option>3</option></select></div>\n<div id="stoneOptions"><label>Shape</label><select id="shape"><option value="poly">Freehand</option><option value="rect">Rectangle</option></select></div>\n<label>Area coordinates</label><textarea id="coords" hidden spellcheck="false"></textarea>\n<button id="freeze" class="wide">Freeze image</button>\n<div class="tabs"><button id="reset">Reload saved</button><button id="clear">Clear</button></div>\n<button id="save" class="primary wide">Save area</button><p id="message">Loading saved area…</p><small id="hint"></small>\n<div id="calibration" hidden><label>Load classification</label><a id="full" class="wide">Open bed calibration</a></div>\n</aside></main>\n<script>\nconst $=id=>document.getElementById(id), canvas=$(\'canvas\'), ctx=canvas.getContext(\'2d\');\nconst base=location.pathname.replace(/\\/editor\\/?$/,\'\'), stone=base.endsWith(\'/stone\');\n$(\'back\').href=base+\'/\';$(\'haulOptions\').hidden=stone;$(\'stoneOptions\').hidden=!stone;\n$(\'calibration\').hidden=stone;$(\'full\').href=base+\'/calibrate\';\n$(\'hint\').textContent=stone?\'Normalized x/y coordinates, 0 to 1.\':\'Crossing coordinates use camera pixels. Bed calibration is separate.\';\nlet frame=null,points=[],mode=\'visual\',frozen=false,drag=null,shape=\'poly\';\nfunction message(s){$(\'message\').textContent=s}\nfunction rect(a,b){return [Math.min(a[0],b[0]),Math.min(a[1],b[1]),Math.abs(b[0]-a[0]),Math.abs(b[1]-a[1])]}\nfunction paint(){\n if(frame)ctx.drawImage(frame,0,0,canvas.width,canvas.height);else ctx.clearRect(0,0,canvas.width,canvas.height);\n if(!Array.isArray(points)||!points.length)return;\n ctx.strokeStyle=\'#a2db44\';ctx.fillStyle=\'#a2db4430\';ctx.lineWidth=Math.max(2,canvas.width/400);\n if(stone){\n  ctx.beginPath();points.forEach(([x,y],i)=>i?ctx.lineTo(x*canvas.width,y*canvas.height):ctx.moveTo(x*canvas.width,y*canvas.height));\n  if(points.length>=3){ctx.closePath();ctx.fill()}ctx.stroke();\n }else if(points.length===4){ctx.fillRect(...points);ctx.strokeRect(...points)}\n}\nfunction updateText(){if(mode===\'visual\')$(\'coords\').value=JSON.stringify(points)}\nfunction pos(e){const r=canvas.getBoundingClientRect();return [Math.max(0,Math.min(.999, (e.clientX-r.left)/r.width)),Math.max(0,Math.min(.999,(e.clientY-r.top)/r.height))]}\nfunction pixels(p){return [Math.round(p[0]*canvas.width),Math.round(p[1]*canvas.height)]}\ncanvas.onpointerdown=e=>{\n if(mode!==\'visual\'||!frame)return;\n canvas.setPointerCapture(e.pointerId);drag={id:e.pointerId,start:pos(e),last:pos(e)};\n shape=stone?$(\'shape\').value:\'rect\';points=shape===\'poly\'?[pos(e)]:[];paint();\n};\ncanvas.onpointermove=e=>{\n if(!drag||drag.id!==e.pointerId)return;\n const p=pos(e);\n if(shape===\'poly\'){if(points.length<511&&Math.hypot((p[0]-drag.last[0])*canvas.width,(p[1]-drag.last[1])*canvas.height)>2){points.push(p);drag.last=p}}\n else if(stone){const [x,y,w,h]=rect(drag.start,p);points=[[x,y],[x+w,y],[x+w,y+h],[x,y+h]]}\n else points=rect(pixels(drag.start),pixels(p));\n paint();updateText();\n};\ncanvas.onpointerup=e=>{if(!drag)return;canvas.onpointermove(e);drag=null;updateText();paint()};\ncanvas.onpointercancel=()=>{drag=null};\nfunction setMode(m){\n if(mode===\'text\'&&m===\'visual\'){try{points=JSON.parse($(\'coords\').value);if(!Array.isArray(points))throw Error()}catch{message(\'Invalid JSON coordinates.\');return}}\n mode=m;$(\'coords\').hidden=m!==\'text\';$(\'visual\').classList.toggle(\'selected\',m===\'visual\');$(\'text\').classList.toggle(\'selected\',m===\'text\');\n if(m===\'text\')$(\'coords\').value=JSON.stringify(points);paint();\n}\n$(\'visual\').onclick=()=>setMode(\'visual\');$(\'text\').onclick=()=>setMode(\'text\');\n$(\'freeze\').onclick=()=>{frozen=!frozen;$(\'freeze\').textContent=frozen?\'Resume live\':\'Freeze image\';$(\'live\').textContent=frozen?\'FROZEN\':\'LIVE\'};\nasync function load(){\n try{const r=await fetch(base+(stone?\'/stone-area\':\'/zones\'),{cache:\'no-store\'});if(!r.ok)throw Error(\'Saved area unavailable\');\n const saved=await r.json();points=stone?saved:(saved[$(\'level\').value]?.cross||[]);$(\'coords\').value=JSON.stringify(points);paint();message(\'Saved area loaded.\');\n }catch(e){message(e.message)}\n}\n$(\'reset\').onclick=load;$(\'level\').onchange=load;$(\'clear\').onclick=()=>{points=[];$(\'coords\').value=\'[]\';paint()};\n$(\'save\').onclick=async()=>{\n try{\n if(mode===\'text\')points=JSON.parse($(\'coords\').value);\n if(!Array.isArray(points)||(stone?points.length<3:points.length!==4))throw Error(\'Draw a valid area first.\');\n const body=stone?points:{zone:$(\'level\').value,cross:points,width:canvas.width,height:canvas.height};\n const r=await fetch(base+(stone?\'/stone-area\':\'/zones/positions\'),{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify(body)});\n const d=await r.json();if(!r.ok)throw Error(d.error||\'Save failed\');\n await load();message(\'Area saved.\');\n }catch(e){message(e.message)}\n};\nasync function loop(){\n try{\n  if(!frozen&&!drag){\n   const r=await fetch(base+(stone?\'/stone-edit-frame.jpg\':\'/raw.jpg\'),{cache:\'no-store\'});if(!r.ok)throw Error();\n   const im=await createImageBitmap(await r.blob());if(frame)frame.close();frame=im;\n   if(canvas.width!==im.width||canvas.height!==im.height){canvas.width=im.width;canvas.height=im.height}\n   $(\'live\').textContent=\'LIVE\';paint();\n  }\n }catch{if(!frame)$(\'live\').textContent=\'NO CAMERA\';}\n setTimeout(loop,400);\n}\nload();loop();\n</script>\n'

SHARED_EDITOR_HTML = '<!doctype html>\n<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n<title>Haulage Detection</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#141a20;color:#dce6ef;font:14px system-ui}main{max-width:1450px;margin:auto;padding:22px}h1,h2,p{margin:0}h1{font-size:27px;font-weight:550}h2{font-size:16px}p,small{color:#9eafbd;line-height:1.5}.tag{color:#e7b761;letter-spacing:2px;font-size:11px;margin-bottom:6px}.grid{display:grid;grid-template-columns:minmax(0,2.5fr) minmax(240px,1fr);gap:14px;margin-top:20px}.card{background:#202932;border:1px solid #36434f;border-radius:10px;padding:16px}.metrics{display:grid;grid-template-columns:2fr 1fr;gap:12px;margin-top:18px}.metric b{display:block;font-size:25px;margin-top:4px;color:#e7b761}.metric b.good{color:#64d69b}.feed{background:#10151a;border-radius:6px;margin-top:12px;min-height:120px;display:grid;place-items:center;overflow:hidden}canvas{display:block;width:100%;height:auto;touch-action:none;cursor:crosshair}button,input{font:inherit;border:1px solid #475665;background:#29343e;color:#dce6ef;border-radius:7px;padding:9px 12px}button{cursor:pointer}button.active,.primary{background:#e7b761;color:#1a2026;border-color:#e7b761}button:disabled{opacity:.5;cursor:default}.row{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}label{display:block;color:#a9b9c7;margin:14px 0 5px}input{width:100%}.hint{margin-top:10px}.swatch{display:inline-block;width:20px;height:20px;border:1px solid #80909e;border-radius:4px;vertical-align:middle;margin-right:5px}#message{min-height:22px;margin-top:10px;color:#e7b761}@media(max-width:760px){.grid,.metrics{grid-template-columns:1fr}main{padding:12px}}\n</style>\n<main>\n<div class="tag">MINEOPS · HAULAGE</div><h1>Haulage detection</h1>\n<p>One detection zone. Each new load detection adds one lap.</p>\n<div class="metrics">\n<section class="card metric"><small>LOAD STATUS</small><b id="state">Connecting</b></section>\n<section class="card metric"><small>LOAD COUNT</small><b id="count">—</b></section>\n</div>\n<div class="grid">\n<section class="card"><h2>Live truck camera</h2>\n<div class="feed"><canvas id="view" width="1280" height="720"></canvas></div>\n<p class="hint" id="feedmsg">Waiting for camera…</p>\n</section>\n<section class="card"><h2>Detection setup</h2>\n<p>Draw one area where the truck passes. With a loaded truck visible, pick a color on the load. No empty-truck samples are needed.</p>\n<div class="row"><button id="draw" class="active">Draw zone</button><button id="pick">Pick load color</button></div>\n<button id="freeze">Freeze image</button>\n<label>Selected load color</label><div><i class="swatch" id="swatch"></i><span id="colorname">Not selected</span></div>\n<label for="tol">Color tolerance</label><input id="tol" type="number" min="1" max="100" value="22">\n<label for="minimum">Minimum matching pixels</label><input id="minimum" type="number" min="1" value="50">\n<div class="row"><button class="primary" id="save">Save zone</button></div>\n<p id="message" role="status"></p>\n<small>Undetected loads do not change the count. A clear interval allows the next load to count.</small>\n</section>\n</div></main>\n<script>\nconst $=id=>document.getElementById(id);\nconst base=location.pathname.startsWith(\'/api/inspection/haul\')?\'/api/inspection/haul\':\'\';\nconst canvas=$(\'view\'),ctx=canvas.getContext(\'2d\'),raw=document.createElement(\'canvas\'),rc=raw.getContext(\'2d\',{willReadFrequently:true});\nlet roi=null,color=null,mode=\'draw\',frozen=false,start=null,ready=false,loadedConfig=false;\nfunction message(t){$(\'message\').textContent=t}\nfunction render(){\n if(!ready)return;\n ctx.drawImage(raw,0,0);\n if(roi){ctx.strokeStyle=\'#ffb648\';ctx.lineWidth=Math.max(2,canvas.width/450);ctx.strokeRect(...roi)}\n}\nfunction selectMode(m){mode=m;$(\'draw\').classList.toggle(\'active\',m===\'draw\');$(\'pick\').classList.toggle(\'active\',m===\'pick\')}\nfunction showColor(){if(color){$(\'swatch\').style.background=\'rgb(\'+color.join(\',\')+\')\';$(\'colorname\').textContent=\'Selected\'}else{$(\'swatch\').style.background=\'transparent\';$(\'colorname\').textContent=\'Not selected\'}}\n$(\'draw\').onclick=()=>selectMode(\'draw\');$(\'pick\').onclick=()=>selectMode(\'pick\');\n$(\'freeze\').onclick=()=>{frozen=!frozen;$(\'freeze\').textContent=frozen?\'Resume live\':\'Freeze image\'};\nfunction point(e){const r=canvas.getBoundingClientRect();return [Math.max(0,Math.min(canvas.width-1,Math.round((e.clientX-r.left)*canvas.width/r.width))),Math.max(0,Math.min(canvas.height-1,Math.round((e.clientY-r.top)*canvas.height/r.height)))]}\ncanvas.onpointerdown=e=>{\n if(!ready)return;const p=point(e);\n if(mode===\'pick\'){const d=rc.getImageData(p[0],p[1],1,1).data;color=Array.from(d).slice(0,3);showColor();message(\'Load color selected. Save when ready.\');return}\n start=p;canvas.setPointerCapture(e.pointerId);\n};\ncanvas.onpointermove=e=>{if(!start)return;const p=point(e);roi=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.abs(p[0]-start[0]),Math.abs(p[1]-start[1])];render()};\ncanvas.onpointerup=()=>{start=null;render()};canvas.onpointercancel=()=>{start=null;render()};\n$(\'save\').onclick=async()=>{\n if(!ready||!roi||!color||roi[2]<4||roi[3]<4){message(\'Draw a zone and select a load color first.\');return}\n try{\n const r=await fetch(base+\'/shared-config\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify({roi,color,size:[raw.width,raw.height],tolerance:Number($(\'tol\').value),min_pixels:Number($(\'minimum\').value)})});\n const d=await r.json();if(!r.ok)throw Error(d.error||\'Save failed\');message(\'Saved. Detection uses the new zone.\');frozen=false;$(\'freeze\').textContent=\'Freeze image\';selectMode(\'draw\');\n }catch(e){message(e.message)}\n};\nasync function init(){\n try{const r=await fetch(base+\'/shared-config\',{cache:\'no-store\'});if(!r.ok)throw Error();const c=await r.json();roi=c.roi;color=c.color;$(\'tol\').value=c.tolerance??22;$(\'minimum\').value=c.min_pixels??50;showColor();loadedConfig=true}catch{}\n if(!loadedConfig)setTimeout(init,3000);\n}\nasync function poll(){\n try{\n const r=await fetch(base+\'/status\',{cache:\'no-store\'});if(!r.ok)throw Error();const d=await r.json();\n $(\'state\').textContent=d.state;$(\'state\').classList.toggle(\'good\',d.state===\'LOAD DETECTED\');$(\'count\').textContent=d.count;\n }catch{$(\'state\').textContent=\'Unavailable\'}\n setTimeout(poll,700);\n}\nasync function imageLoop(){\n if(!frozen&&!start){\n try{const r=await fetch(base+\'/raw.jpg\',{cache:\'no-store\'});if(!r.ok)throw Error();const img=await createImageBitmap(await r.blob());\n if(raw.width!==img.width||raw.height!==img.height){raw.width=canvas.width=img.width;raw.height=canvas.height=img.height}\n rc.drawImage(img,0,0);img.close();ready=true;render();$(\'feedmsg\').textContent=\'Live image\';\n }catch{$(\'feedmsg\').textContent=\'Camera unavailable. Check truck RTSP and logs/truck-laps.log.\'}\n }\n setTimeout(imageLoop,500);\n}\ninit();poll();imageLoop();\n</script></html>\n'
HAUL_INSPECTION_HTML = SHARED_EDITOR_HTML

THREE_ZONE_LOAD_EDITOR = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">\n<title>Haulage detection</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#141a20;color:#dce6ef;font:14px system-ui}main{max-width:1500px;margin:auto;padding:22px}h1,h2,p{margin:0}h1{font-size:27px;font-weight:550}h2{font-size:16px}p,small{color:#9eafbd;line-height:1.5}.tag{color:#e7b761;letter-spacing:2px;font-size:11px;margin-bottom:6px}.levels,.grid{display:grid;gap:14px;margin-top:18px}.levels{grid-template-columns:repeat(3,1fr)}.grid{grid-template-columns:minmax(0,2.5fr) minmax(240px,1fr)}.card{background:#202932;border:1px solid #36434f;border-radius:10px;padding:16px}.status{display:block;color:#e7b761;font-size:18px;margin:5px 0}.good{color:#64d69b}.count{font-size:24px;font-weight:600}.feed{background:#10151a;border-radius:6px;margin-top:12px;overflow:hidden;min-height:100px;display:grid;place-items:center}canvas{display:block;width:100%;height:auto;touch-action:none;cursor:crosshair}button,input,select{font:inherit;border:1px solid #475665;background:#29343e;color:#dce6ef;border-radius:7px;padding:9px 12px}button{cursor:pointer}button.active,.primary{background:#e7b761;color:#1a2026;border-color:#e7b761}.row{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}label{display:block;color:#a9b9c7;margin:14px 0 5px}input,select{width:100%}#message{margin-top:10px;color:#e7b761;min-height:20px}.hint{margin-top:10px}@media(max-width:760px){.grid,.levels{grid-template-columns:1fr}main{padding:12px}}\n</style>\n<main>\n<div class="tag">MINEOPS · HAULAGE</div><h1>Haulage detection</h1>\n<p>Three levels, three independent load zones and counts.</p>\n<div class="levels" id="cards"></div>\n<div class="grid">\n<section class="card"><h2>Live truck camera</h2><div class="feed"><canvas id="view" width="1280" height="720"></canvas></div><p class="hint" id="feedmsg">Waiting for camera…</p></section>\n<section class="card"><h2>Zone setup</h2>\n<label for="level">Level</label><select id="level"><option value="1">Level 1</option><option value="2">Level 2</option><option value="3">Level 3</option></select>\n<p class="hint">Freeze a loaded truck at the crossing. Draw the detection zone, then draw a tight rectangle around the visible load inside it.</p>\n<div class="row"><button id="zone" class="active">Draw zone</button><button id="sample">Draw load sample</button></div>\n<button id="freeze">Freeze image</button>\n<label for="threshold">Match tolerance (lower is stricter)</label><input type="number" id="threshold" min="3" max="60" value="18">\n<div class="row"><button id="save" class="primary">Save selected level</button></div>\n<p id="message" role="status"></p><small>No empty-truck sample is required.</small>\n</section></div></main>\n<script>\nconst $=id=>document.getElementById(id);\nconst base=location.pathname.startsWith(\'/api/inspection/haul\')?\'/api/inspection/haul\':\'\';\nconst canvas=$(\'view\'),ctx=canvas.getContext(\'2d\'),raw=document.createElement(\'canvas\'),rc=raw.getContext(\'2d\');\nlet zones={\'1\':null,\'2\':null,\'3\':null},mode=\'zone\',frozen=false,start=null,ready=false,level=\'1\',dirty={};\nfunction msg(s){$(\'message\').textContent=s}\nfunction modeTo(m){mode=m;$(\'zone\').classList.toggle(\'active\',m===\'zone\');$(\'sample\').classList.toggle(\'active\',m===\'sample\')}\nfunction freeze(v){frozen=v;$(\'freeze\').textContent=v?\'Resume live\':\'Freeze image\'}\nfunction render(){\n if(!ready)return;ctx.drawImage(raw,0,0);const z=zones[level];if(!z)return;\n for(const [rect,color] of [[z.roi,\'#ffb648\'],[z.sample,\'#4ade80\']]){\n if(rect){ctx.strokeStyle=color;ctx.lineWidth=Math.max(2,canvas.width/450);ctx.strokeRect(...rect)}}\n}\nfunction point(e){const r=canvas.getBoundingClientRect();return [Math.max(0,Math.min(canvas.width-1,Math.round((e.clientX-r.left)*canvas.width/r.width))),Math.max(0,Math.min(canvas.height-1,Math.round((e.clientY-r.top)*canvas.height/r.height)))]}\n$(\'level\').onchange=()=>{level=$(\'level\').value;$(\'threshold\').value=zones[level]?.threshold??18;modeTo(\'zone\');render();msg(\'\')};\n$(\'zone\').onclick=()=>modeTo(\'zone\');$(\'sample\').onclick=()=>modeTo(\'sample\');$(\'freeze\').onclick=()=>freeze(!frozen);\ncanvas.onpointerdown=e=>{if(!ready)return;freeze(true);start=point(e);canvas.setPointerCapture(e.pointerId)};\nfunction rect(a,b){return [Math.min(a[0],b[0]),Math.min(a[1],b[1]),Math.abs(a[0]-b[0]),Math.abs(a[1]-b[1])]}\ncanvas.onpointermove=e=>{if(!start)return;render();const r=rect(start,point(e));ctx.strokeStyle=mode===\'zone\'?\'#ffb648\':\'#4ade80\';ctx.strokeRect(...r)};\ncanvas.onpointerup=e=>{\n if(!start)return;const r=rect(start,point(e));start=null;\n if(r[2]<8||r[3]<8){msg(\'Draw a larger rectangle.\');render();return}\n let z=zones[level]||{};\n if(mode===\'zone\'){z={roi:r,size:[raw.width,raw.height],threshold:Number($(\'threshold\').value)}}\n else{\n if(!z.roi){msg(\'Draw the zone first.\');render();return}\n const [x,y,w,h]=z.roi;\n if(r[0]<x||r[1]<y||r[0]+r[2]>x+w||r[1]+r[3]>y+h){msg(\'Draw the load sample inside the zone.\');render();return}\n const scale=Math.min(1,64/r[2],64/r[3]),tw=Math.round(r[2]*scale),th=Math.round(r[3]*scale);\n if(Math.min(tw,th)<8){msg(\'Choose a wider load sample.\');render();return}\n const t=document.createElement(\'canvas\');t.width=tw;t.height=th;\n t.getContext(\'2d\').drawImage(raw,...r,0,0,tw,th);\n z={...z,sample:r,template:t.toDataURL(\'image/png\').split(\',\')[1],threshold:Number($(\'threshold\').value)};\n }\n zones[level]=z;dirty[level]=true;render();msg(mode===\'zone\'?\'Zone drawn. Draw the load sample next.\':\'Load sample captured. Save this level.\');\n};\ncanvas.onpointercancel=()=>{start=null;render()};\n$(\'save\').onclick=async()=>{\n const z=zones[level];if(!z?.roi||!z?.template){msg(\'Draw both the zone and load sample first.\');return}\n z.threshold=Number($(\'threshold\').value);\n try{const r=await fetch(base+\'/shared-config\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify({level,zone:z})});\n const d=await r.json();if(!r.ok)throw Error(d.error||\'Save failed\');dirty[level]=false;msg(\'Level \'+level+\' saved.\');freeze(false);\n }catch(e){msg(e.message)}\n};\nfor(const k of [\'1\',\'2\',\'3\']){const c=document.createElement(\'section\');c.className=\'card\';c.innerHTML=\'<small>LEVEL \'+k+\'</small><b class="status" id="s\'+k+\'">Connecting</b><span class="count" id="c\'+k+\'">—</span> <small>laps</small>\';$(\'cards\').append(c)}\nasync function init(){try{const r=await fetch(base+\'/shared-config\',{cache:\'no-store\'});if(!r.ok)throw Error();const c=await r.json();for(const k of [\'1\',\'2\',\'3\'])if(!dirty[k])zones[k]=c.zones?.[k]||null;$(\'threshold\').value=zones[level]?.threshold??18;render()}catch{setTimeout(init,3000)}}\nasync function poll(){try{const r=await fetch(base+\'/status\',{cache:\'no-store\'});if(!r.ok)throw Error();const d=await r.json();for(const k of [\'1\',\'2\',\'3\']){const s=d.levels[k];$(\'s\'+k).textContent=({"LOAD DETECTED":"Load truck","LOAD TRUCK":"Load truck","LOADED":"Load truck","EMPTY TRUCK":"Empty truck","EMPTY":"Empty truck"})[s.state]||\'\';$(\'s\'+k).classList.toggle(\'good\',s.state===\'LOAD DETECTED\');$(\'c\'+k).textContent=s.count}}catch{}setTimeout(poll,700)}\nasync function imageLoop(){if(!frozen&&!start){try{const r=await fetch(base+\'/raw.jpg\',{cache:\'no-store\'});if(!r.ok)throw Error();const img=await createImageBitmap(await r.blob());\n if(raw.width!==img.width||raw.height!==img.height){raw.width=canvas.width=img.width;raw.height=canvas.height=img.height}\n rc.drawImage(img,0,0);img.close();ready=true;render();$(\'feedmsg\').textContent=\'Live image · amber = zone, green = load sample\';\n }catch{$(\'feedmsg\').textContent=\'Camera unavailable. Check logs/truck-laps.log.\'}}setTimeout(imageLoop,500)}\ninit();poll();imageLoop();\n</script></html>\n'
SHARED_EDITOR_HTML = THREE_ZONE_LOAD_EDITOR
HAUL_INSPECTION_HTML = THREE_ZONE_LOAD_EDITOR

@api.post("/inspection/session")
@require_scope("user")
def inspection_session():
    response=jsonify(ready=True)
    response.set_cookie("mineops_inspection", request.headers["Authorization"][7:],
                        httponly=True, secure=request.is_secure, samesite="Strict",
                        path="/api/inspection", max_age=2592000)
    response.headers["Cache-Control"]="no-store"
    return response

@api.route("/inspection/<kind>/", defaults={"tail": ""}, methods=["GET"])
@api.route("/inspection/<kind>/<path:tail>", methods=["GET", "POST"])
def inspection_proxy(kind, tail):
    claims=_read_token(request.cookies.get("mineops_inspection", ""))
    if not claims or claims.get("scope") != "user":
        return error("Sign in to MineOps and reopen the viewer.", 401)
    if kind not in ("stone", "haul"):
        return error("Unknown viewer", 404)
    if request.method == "POST" and request.headers.get("Origin") != request.host_url.rstrip("/"):
        return error("Invalid request origin", 403)
    if kind == "stone":
        base=current_app.config["STONE_DETECTOR_URL"].rstrip("/")
        gets={"", "status", "events", "stats", "events.csv", "feedback",
              "frame.jpg", "stone-edit-frame.jpg", "stone-area"}
        posts={"feedback", "stone-area"}
    else:
        base=net.truck.rstrip("/")
        gets={"", "calibrate", "status", "frame.jpg", "zones", "capture"}
        posts={"zones"}
    evidence=kind=="stone" and re.fullmatch(r"evidence/[0-9a-f]{32}(?:\.raw)?\.jpg", tail)
    if request.method=="GET" and tail not in gets and not evidence:
        return error("Unknown viewer resource", 404)
    if request.method=="POST" and tail not in posts:
        return error("Unknown viewer action", 404)
    try:
        upstream=requests.request(request.method, base+"/"+tail, params=request.args,
            json=request.get_json(silent=True) if request.method=="POST" else None,
            headers={"Origin":base}, timeout=(1,5), allow_redirects=False)
        body=upstream.content
        content_type=upstream.headers.get("Content-Type", "application/octet-stream")
        if upstream.ok and "text/html" in content_type:
            html=upstream.text
            prefix="/api/inspection/"+kind
            html=html.replace("'/", "'"+prefix+"/").replace('"/', '"'+prefix+'/')
            if kind=="stone":
                html=html.replace("</head>", "<style>.rail,.topbar{display:none!important}.page{margin-left:0!important}main{padding:20px!important}</style></head>", 1)
            body=html.encode("utf-8")
        return Response(body, status=upstream.status_code, content_type=content_type,
                        headers={"Cache-Control":"no-store", "X-Content-Type-Options":"nosniff"})
    except requests.RequestException:
        return error("Detector service is unavailable.", 503)


@api.get("/stone/events/summary")
@require_scope("user")
def stone_event_summary():
    base = current_app.config.get("STONE_DETECTOR_URL", net.stone).rstrip("/")
    try:
        response = requests.get(base + "/stats", timeout=(0.4, 1.2))
        response.raise_for_status()
        payload = response.json()
        return jsonify(payload | {"count": int(payload.get("event_count", 0)), "available": True})
    except (requests.RequestException, ValueError, TypeError):
        return jsonify(count=None, state="unknown", latest_at=None, available=False)


@api.get("/stone/evidence/<filename>")
@require_scope("user")
def stone_evidence(filename):
    if not re.fullmatch(r"[0-9a-f]{32}(?:\.raw)?\.jpg", filename):
        return error("Invalid evidence filename", 404)
    base = current_app.config.get("STONE_DETECTOR_URL", net.stone).rstrip("/")
    try:
        response = requests.get(base + "/evidence/" + filename, timeout=(0.5, 4.0))
        if response.status_code != 200:
            return error("Detection image is unavailable", response.status_code if response.status_code in (404, 503) else 502)
        return Response(response.content, mimetype="image/jpeg",
                        headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"})
    except requests.RequestException:
        return error("Stone detector is unavailable", 503)


@api.post("/stone/feedback")
@require_scope("user")
def stone_feedback():
    data = request.get_json(silent=True) or {}
    if data.get("kind") != "false_alarm" or not isinstance(data.get("event_id"), str):
        return error("Expected a false_alarm kind and event_id", 400)
    base = current_app.config.get("STONE_DETECTOR_URL", net.stone).rstrip("/")
    try:
        response = requests.post(base + "/feedback", json=data,
                                 headers={"Origin": base}, timeout=(0.5, 3.0))
        payload = response.json()
        if response.status_code >= 400:
            return error(payload.get("error", "Feedback could not be saved"),
                         response.status_code if response.status_code in (400, 404, 503) else 502)
        return jsonify(payload)
    except (requests.RequestException, ValueError):
        return error("Stone detector is unavailable", 503)


@api.get("/commands/<command_id>")
@require_scope("user")
def command_status(command_id):
    command = db.session.get(Command, command_id)
    if not command:
        return error("Command not found", 404)
    if command.status == "PENDING" and command.expires_at <= now_ist():
        command.status = "EXPIRED"
        db.session.commit()
    return jsonify(_command_payload(command) | {"status": command.status,
                                                "acknowledged_at": command.acknowledged_at,
                                                "result": command.result})


@api.get("/settings")
@require_scope("user")
def settings():
    return jsonify(settings={row.key: row.value for row in Setting.query.order_by(Setting.key).all()},
                   demo_mode=current_app.config["DEMO_MODE"],
                   thingsboard_configured=bool(current_app.config.get("THINGSBOARD_URL")
                                               and current_app.config.get("THINGSBOARD_DEVICE_TOKEN")))


@api.get("/control/settings")
@require_scope("user")
def control_settings():
    return jsonify(settings=control_settings_payload())


@api.get("/control/event-widget-link")
@require_scope("user")
def control_event_widget_link():
    key = _event_embed_key(create=True)
    url = request.url_root.rstrip("/") + "/api/embed/events?key=" + key
    iframe = (f'<iframe src="{url}" title="MineOps event widget" '
              'style="width:100%;height:600px;border:0;border-radius:12px" loading="lazy"></iframe>')
    return jsonify(url=url, data_url=request.url_root.rstrip("/") + "/api/embed/events/data?key=" + key,
                   iframe_html=iframe)


@api.put("/control/settings")
@require_scope("user")
def update_control_settings():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return error("Expected a JSON object", 400)
    bool_keys = {"idle_stop_enabled", "motor1_reverse", "motor2_reverse",
                 "motor3_reverse", "heap_reverse"}
    ranges = {"idle_stop_minutes": (1, 120), "truck_pwm": (1, 100), "conveyor_pwm": (1, 100), "extractor_pwm": (1, 100), "heap_run_pwm": (1, 100),
              "heap_startup_pwm": (1, 100), "heap_startup_seconds": (0, 120)}
    updates = {}
    for key in bool_keys:
        if key in data:
            if type(data[key]) is not bool:
                return error(f"{key} must be true or false", 400)
            updates[key] = str(data[key]).lower()
    for key, (minimum, maximum) in ranges.items():
        if key in data:
            value = data[key]
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                return error(f"{key} must be an integer from {minimum} to {maximum}", 400)
            updates[key] = str(value)
    height_bounds = {"heap_empty_reference_cm": (0, 10000), "heap_min_height_cm": (0, 9999),
                     "heap_max_height_cm": (0.1, 10000)}
    for key, (minimum, maximum) in height_bounds.items():
        if key in data:
            value = data[key]
            if type(value) not in (int, float) or not minimum <= value <= maximum:
                return error(f"Invalid {key}.", 400)
            updates[key] = str(value)
    proposed = control_settings_payload() | data
    if proposed["heap_min_height_cm"] >= proposed["heap_max_height_cm"]:
        return error("Heap minimum must be below the maximum.", 400)
    if 0 < proposed["heap_empty_reference_cm"] < proposed["heap_max_height_cm"]:
        return error("Empty reference must be at least the maximum height.", 400)
    unknown = set(data) - bool_keys - set(ranges) - set(height_bounds)
    if unknown:
        return error("Unsupported setting: " + ", ".join(sorted(unknown)), 400)
    for key, value in updates.items():
        row = db.session.get(Setting, key)
        if row:
            row.value = value
        else:
            db.session.add(Setting(key=key, value=value))
    activity = db.session.get(Setting, "dashboard_last_activity")
    if activity:
        activity.value = now_ist()
    else:
        db.session.add(Setting(key="dashboard_last_activity", value=now_ist()))
    db.session.commit()
    return jsonify(saved=True, settings=control_settings_payload())


@api.post("/control/activity")
@require_scope("user")
def control_activity():
    _record_dashboard_activity()
    return jsonify(recorded=True)


from urllib.parse import quote, urlsplit

from flask import Response


class ThingsBoardNotConfigured(ValueError):
    pass


def publish_telemetry(base_url, access_token, payload):
    origin = urlsplit(base_url)
    if (origin.scheme != "https" or not origin.hostname or origin.username
            or origin.password or origin.path or origin.query or origin.fragment or not access_token):
        raise ThingsBoardNotConfigured("Set an HTTPS ThingsBoard origin and a device access token.")
    timestamp = _parse_datetime(payload["timestamp"])
    values = {key: payload[key] for key in ("device_id", "firmware", "sequence")}
    for row in payload["readings"]:
        prefix = row["sensor_id"].lower().replace("-", "_")
        values[f"{prefix}_equipment"] = row["equipment"]
        for key, value in row["values"].items():
            field = re.sub(r"[^A-Za-z0-9_]", "_", key).lower()
            values[f"{prefix}_{field}"] = value
    response = requests.post(
        f"{base_url}/api/v1/{quote(access_token, safe='')}/telemetry",
        json={"ts": int(timestamp.timestamp() * 1000), "values": values},
        timeout=(2, 3),
        allow_redirects=False,
    )
    if not 200 <= response.status_code < 300:
        raise requests.HTTPError("ThingsBoard rejected telemetry.")


CHAIN_CURRENT_SENSOR = "INA219_44"
CHAIN_CURRENT_FIELDS = ("current_a", "peak_current_a", "voltage_v", "power_w")


def chain_current_values(values):
    return [value if type(value := values.get(field)) in (int, float) else None
            for field in CHAIN_CURRENT_FIELDS]


@api.get("/conveyor/current")
@require_scope("user")
def chain_current_recent():
    rows = (SensorReading.query.filter_by(sensor_id=CHAIN_CURRENT_SENSOR, equipment="conveyor")
            .order_by(SensorReading.id.desc()).limit(20).all())
    readings = []
    for row in rows:
        current, peak, voltage, power = chain_current_values(row.values_json)
        readings.append({"timestamp": row.timestamp, "current_a": current,
                         "peak_current_a": peak, "voltage_v": voltage,
                         "power_w": power, "quality": row.quality})
    return jsonify(readings=readings)


@api.get("/conveyor/current.csv")
@require_scope("user")
def chain_current_csv():
    engine = db.engine
    readings = SensorReading.__table__
    chain = (readings.c.sensor_id == CHAIN_CURRENT_SENSOR) & (readings.c.equipment == "conveyor")
    with engine.connect() as connection:
        last_id = connection.execute(db.select(db.func.max(readings.c.id)).where(chain)).scalar() or 0

    def rows():
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(("timestamp", *CHAIN_CURRENT_FIELDS, "quality"))
        yield buffer.getvalue()
        cursor = 0
        while cursor < last_id:
            with engine.connect() as connection:
                batch = connection.execute(
                    db.select(readings.c.id, readings.c.timestamp,
                              readings.c.values_json, readings.c.quality)
                    .where(chain, readings.c.id > cursor, readings.c.id <= last_id)
                    .order_by(readings.c.id).limit(1000)
                ).all()
            if not batch:
                break
            buffer.seek(0)
            buffer.truncate()
            for item in batch:
                writer.writerow((item.timestamp, *chain_current_values(item.values_json), item.quality))
            cursor = batch[-1].id
            yield buffer.getvalue()

    return Response(rows(), mimetype="text/csv", headers={
        "Content-Disposition": 'attachment; filename="chain-motor-current.csv"',
        "Cache-Control": "no-store",
    })


@api.get("/history")
@require_scope("user")
def sensor_history():
    sensor_id = request.args.get("sensor", "")
    hours = request.args.get("hours", 1, type=int)
    if not SENSOR_PATTERN.fullmatch(sensor_id) or hours not in {1, 6, 24}:
        return error("Choose a valid sensor and a 1, 6 or 24-hour range.", 400)
    cutoff = (datetime.now(IST) - timedelta(hours=hours)).isoformat(timespec="seconds")
    rows = (SensorReading.query.filter_by(sensor_id=sensor_id)
            .filter(SensorReading.timestamp >= cutoff)
            .order_by(SensorReading.timestamp, SensorReading.id).yield_per(500))
    # Keep the latest point in each time bucket so the full window fits the chart.
    step = hours * 3600 / 240
    points = {}
    for row in rows:
        timestamp = _parse_datetime(row.timestamp)
        if timestamp:
            points[int(timestamp.timestamp() / step)] = {
                "timestamp": row.timestamp, "values": row.values_json, "units": row.units_json
            }
    return jsonify(points=list(points.values()))


def web_dashboard():
    return Response(DASHBOARD_HTML, mimetype="text/html", headers={"Cache-Control": "no-store"})


DASHBOARD_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MineOps · Open-cast mining</title><style>

  :root {
    --bg: transparent; --surface: rgba(255,255,255,0.72); --border: rgba(27,73,101,0.16); --soft: rgba(27,73,101,0.08);
    --text: #101828; --text-dim: #667085; --text-mute: #98a2b3;
    --navy: #1b4965; --teal: #0f9d78; --teal-bg: #e7f7f1; --amber: #d97706; --amber-bg: #fdf2e3;
    --blue: #2563eb; --blue-bg: #e8effd; --violet: #7c3aed; --slate: #64748b; --red: #dc2626; --red-bg: #fdecec;
    --shadow: 0 1px 2px rgba(16,24,40,0.04), 0 1px 3px rgba(16,24,40,0.06);
    --sea: #cfe4f2; --sea-deep: #a9cde6; --deck: #f8fafc;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: transparent; color: var(--text);
    font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; padding: 28px 24px 60px; }
  .wrap { max-width: 1180px; margin: 0 auto; }
  .num { font-variant-numeric: tabular-nums; }
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: 14px; box-shadow: var(--shadow); }

  header { display: flex; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
  .brand h1 { font-size: 22px; font-weight: 700; margin: 0 0 4px; color: var(--navy); letter-spacing: -0.2px; }
  .brand p { margin: 0; font-size: 13px; color: var(--text-dim); }
  .head-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .status-pill { display: flex; align-items: center; gap: 8px; background: rgba(255,255,255,0.48); border: 1px solid var(--border);
    border-radius: 999px; padding: 7px 14px; font-size: 13px; color: var(--text-dim); box-shadow: var(--shadow); }
  .beacon { width: 8px; height: 8px; border-radius: 50%; background: var(--red); position: relative; }
  .beacon.ok { background: var(--teal); }
  .beacon.ok::after { content: ""; position: absolute; inset: -4px; border-radius: 50%; border: 2px solid var(--teal);
    opacity: 0.5; animation: pulse 2s ease-out infinite; }
  @keyframes pulse { 0% { transform: scale(0.6); opacity: 0.6; } 100% { transform: scale(1.8); opacity: 0; } }
  @media (prefers-reduced-motion: reduce) { .beacon.ok::after { animation: none; } }
  .sound-btn { display: inline-flex; align-items: center; gap: 7px; background: rgba(255,255,255,0.48); border: 1px solid var(--border);
    border-radius: 999px; padding: 7px 13px; font-size: 12.5px; font-weight: 600; color: var(--text-dim); cursor: pointer; box-shadow: var(--shadow); }
  .sound-btn.on { border-color: var(--teal); color: var(--teal); background: var(--teal-bg); }
  .sound-btn.reboot { border-color: #f0c9c9; color: var(--red); }
  .sound-btn.reboot:hover:not(:disabled) { background: var(--red-bg); border-color: var(--red); }
  .sound-btn.reboot:disabled { opacity: 0.6; cursor: default; background: var(--soft); border-color: var(--border); color: var(--text-mute); }
  .sound-btn.reboot.busy { animation: rebootpulse 1.1s ease-in-out infinite; }
  @keyframes rebootpulse { 50% { background: var(--amber-bg); color: var(--amber); border-color: #f0d2a8; } }

  .section-title { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; flex-wrap: wrap;
    margin: 28px 2px 10px; font-size: 14px; font-weight: 700; color: var(--navy); }
  .section-title .aside { font-size: 12px; font-weight: 500; color: var(--text-dim); }
  .sensor-chip { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: 999px; background: var(--soft); color: var(--slate); margin-left: 8px; vertical-align: 1px; }

  .tag { display: inline-block; font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 999px; background: var(--bg); color: var(--text-dim); white-space: nowrap; }
  .tag.ok { background: var(--teal-bg); color: var(--teal); }
  .tag.warn { background: var(--amber-bg); color: var(--amber); }
  .tag.danger { background: var(--red-bg); color: var(--red); }
  .tag.mute { background: var(--soft); color: var(--slate); }

  /* ---------------- tab bar ---------------- */
  .tabbar { position: sticky; top: 0; z-index: 30; display: flex; gap: 4px; margin: 18px 0 6px; padding: 6px;
    background: rgba(255,255,255,0.62); backdrop-filter: blur(12px); border: 1px solid var(--border);
    border-radius: 14px; box-shadow: var(--shadow); overflow-x: auto; }
  .tabbar button { position: relative; flex: none; display: inline-flex; align-items: center; gap: 8px; border: none;
    background: transparent; color: var(--text-dim); font-size: 13px; font-weight: 600; padding: 10px 15px;
    border-radius: 10px; cursor: pointer; white-space: nowrap; transition: background 0.15s, color 0.15s; }
  .tabbar button:hover { background: var(--soft); color: var(--text); }
  .tabbar button.on { background: var(--navy); color: #fff; box-shadow: 0 2px 8px rgba(27,73,101,0.28); }
  .tabbar button .ic { font-size: 14px; line-height: 1; }
  .tabbar .tb { min-width: 19px; height: 19px; padding: 0 5px; border-radius: 999px; background: var(--red); color: #fff;
    font-size: 11px; font-weight: 700; display: none; align-items: center; justify-content: center; }
  .tabbar .tb.show { display: inline-flex; }
  .tabbar button.on .tb { background: #fff; color: var(--red); }
  .tabbar .tb.alarm { animation: badgeflash 1s steps(1) infinite; }
  @keyframes badgeflash { 50% { background: #fff; color: var(--red); box-shadow: 0 0 0 2px var(--red); } }
  .tabpanel { display: none; }
  .tabpanel.on { display: block; animation: fadein 0.18s ease-out; }
  @keyframes fadein { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
  .panel-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; flex-wrap: wrap; margin: 20px 2px 12px; }
  .panel-head h2 { margin: 0; font-size: 17px; font-weight: 700; color: var(--navy); letter-spacing: -0.2px; }
  .panel-head p { margin: 3px 0 0; font-size: 12.5px; color: var(--text-dim); }

  /* overview */
  .overview { display: grid; grid-template-columns: 1.25fr 1fr 1fr; gap: 14px; margin-top: 6px; }
  @media (max-width: 960px) { .overview { grid-template-columns: 1fr; } }
  .ov { padding: 16px 18px; display: flex; flex-direction: column; gap: 8px; }
  .ov-head { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; font-weight: 600; color: var(--text-dim); }
  .health-body { display: flex; align-items: center; gap: 14px; }
  canvas.ring { width: 96px; height: 96px; flex: none; }
  .health-notes { font-size: 11.5px; color: var(--text-dim); line-height: 1.75; }
  .health-notes div::before { content: ""; display: inline-block; width: 6px; height: 6px; border-radius: 50%; margin-right: 6px; background: var(--dotc, var(--teal)); vertical-align: middle; }
  .big { font-size: 28px; font-weight: 700; letter-spacing: -0.5px; }
  .big small { font-size: 13px; font-weight: 500; color: var(--text-dim); margin-left: 3px; }
  .split { display: flex; height: 8px; border-radius: 999px; overflow: hidden; background: var(--soft); }
  .split span { height: 100%; transition: width 0.4s; }
  .split-legend { display: flex; justify-content: space-between; font-size: 11.5px; color: var(--text-dim); }
  .split-legend i { display: inline-block; width: 8px; height: 8px; border-radius: 2px; margin-right: 5px; }
  canvas.spark-wide { display: block; width: 100%; height: 38px; }
  .kv { display: flex; justify-content: space-between; font-size: 12.5px; color: var(--text-dim); padding: 5px 0; border-bottom: 1px solid var(--soft); }
  .kv:last-child { border-bottom: none; }
  .kv b { color: var(--text); font-weight: 600; }


[hidden]{display:none!important} input,select,textarea{font:inherit;padding:9px 11px;border:1px solid var(--border);border-radius:8px;background:white;color:var(--text);max-width:100%}
button,input,select,textarea{font-family:inherit} button{cursor:pointer} button:disabled{opacity:.55;cursor:default}
.btn{border:1px solid var(--border);border-radius:9px;padding:9px 13px;background:rgba(255,255,255,0.7);color:var(--navy);font-size:13px;font-weight:700;transition:transform .16s ease,box-shadow .16s ease,background .16s ease;box-shadow:0 1px 2px #102a430d}
.btn:hover:not(:disabled){transform:translateY(-2px);box-shadow:0 7px 16px #102a431a}.btn:active:not(:disabled){transform:translateY(0) scale(.98)}.primary{box-shadow:0 4px 10px #1b496526} @media(prefers-reduced-motion:reduce){.btn{transition:none}.btn:hover:not(:disabled){transform:none}}
.primary{background:var(--navy);color:#fff;border-color:var(--navy)} .stop{color:var(--red);background:var(--red-bg);border-color:#f2cece}
.controls{display:flex;flex-wrap:wrap;gap:8px;align-items:end}.controls label,.login label{display:grid;gap:5px;font-size:12px;color:var(--text-dim)}
.login{max-width:390px;margin:10vh auto;padding:24px;display:grid;gap:12px}.login h2{margin:0;color:var(--navy)}
.box{padding:16px 18px}.box h3{font-size:14px;color:var(--navy);margin:0 0 12px}.split-grid{display:grid;grid-template-columns:360px minmax(0,1fr);gap:14px}
.conveyor-control{max-width:760px;margin:8px auto;padding:24px}.conveyor-state{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:8px 0 18px;border-bottom:1px solid var(--soft);margin-bottom:18px}.conveyor-actions{display:flex;gap:10px;flex-wrap:wrap}.conveyor-actions .btn{min-width:130px;padding:12px 20px;font-size:15px}.btn.turn-on{background:var(--teal);color:#fff;border-color:var(--teal)}.btn.turn-off{background:var(--red);color:#fff;border-color:var(--red)}
.conveyor-control.compact-conveyor{max-width:220px;margin:8px 0;padding:8px}.compact-conveyor .conveyor-actions{gap:6px}.compact-conveyor .conveyor-actions .btn{min-width:72px;padding:8px 12px;font-size:12px}
.heap-height-only{padding:6px 0;font-size:30px;font-weight:800;color:var(--navy)}.heap-height-only small{font-size:13px;margin-left:4px;color:var(--text-dim)}
.ov.compact-motor{padding:8px;gap:6px}.ov-actions{display:flex;gap:6px}.ov-actions .btn{flex:1;min-height:32px;padding:5px 10px;font-size:12px}
@media(max-width:850px){.split-grid{grid-template-columns:1fr}}
@media(max-width:600px){body{padding:16px 12px 36px}}
.note{font-size:12px;color:var(--text-dim);margin:8px 0}.notice{background:var(--amber-bg);color:#8a4c03;padding:10px 13px;border-radius:9px;margin:12px 0;font-size:13px}
.table-wrap{overflow:auto}table{border-collapse:collapse;width:100%;text-align:left;font-size:13px}th,td{padding:10px;border-bottom:1px solid var(--soft);vertical-align:top}th{color:var(--text-dim);font-size:12px}tr:last-child td{border:0}
.sensor-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px}.sensor{border:1px solid var(--border);border-radius:10px;padding:12px}  .sensor strong{font-size:13px}
.event-widgets{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:10px}.event-widget{display:grid;grid-template-columns:34px 1fr auto;gap:10px;align-items:start;padding:12px;border:1px solid var(--border);border-radius:12px;background:#ffffff80;transition:transform .16s ease,box-shadow .16s ease}.event-widget:hover{transform:translateY(-2px);box-shadow:var(--shadow)}.event-icon{width:32px;height:32px;border-radius:10px;display:grid;place-items:center;background:var(--blue-bg);color:var(--blue);font-weight:800}.event-widget[data-kind="COMMAND"] .event-icon{background:var(--teal-bg);color:var(--teal)}.event-widget[data-kind="TRUCK"] .event-icon{background:var(--amber-bg);color:var(--amber)}.event-widget p{margin:2px 0 0;font-size:12px;color:var(--text)}.event-widget small{font-size:10px;color:var(--text-dim);white-space:nowrap}.info-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}.info-card{padding:16px;border:1px solid var(--border);border-radius:12px;background:#ffffff8a}.info-card h3{margin:0 0 7px;color:var(--navy);font-size:14px}.info-card p{margin:0;color:var(--text-dim);font-size:12px;line-height:1.6}.pipeline-steps{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px}.pipeline-step{padding:12px;border-radius:10px;background:var(--soft);font-size:12px;color:var(--text-dim)}.pipeline-step b{display:block;color:var(--navy);margin-bottom:4px}
.sensor-head{display:flex;gap:8px;justify-content:space-between;margin-bottom:6px}.command-result{min-height:20px;margin-top:12px;font-size:13px}.metric-ring{width:82px;height:82px;border-radius:50%;background:conic-gradient(var(--teal) var(--fill),var(--soft) 0);display:grid;place-items:center;flex:none}.metric-ring b{width:66px;height:66px;background:white;border-radius:50%;display:grid;place-items:center}
.chart{height:210px;width:100%;display:block;margin-top:12px}.meter{height:8px;border-radius:999px;background:var(--soft);overflow:hidden}.meter i{display:block;background:var(--teal);height:100%}.space{margin-top:14px}
  .ina-panel{margin-bottom:14px;background:rgba(255,255,255,0.38);backdrop-filter:blur(8px)}.ina-heading{margin:0 0 10px}
  .ina-grid{display:flex;flex-wrap:wrap;gap:8px}
  .ina-tile{display:flex;align-items:center;gap:10px;flex:1 1 145px;min-width:145px;padding:9px 12px;border:1px solid var(--border);border-radius:12px;background:rgba(255,255,255,0.56)}
  .ina-tile .ina-icon{display:inline-grid;place-items:center;width:34px;height:34px;border-radius:50%;flex:none;font-size:16px;font-weight:700}
  .ina-tile .ina-copy{display:grid;gap:2px;min-width:0}
  .ina-tile .ina-label{font-size:11px;color:var(--text-dim)}
  .ina-tile .ina-value{font-size:17px;font-weight:700;line-height:1.15}
  .ina-tile small{font-size:11px;color:var(--text-dim);margin-left:3px}
  .ina-tile.voltage .ina-icon{background:var(--blue-bg);color:var(--blue)}
  .ina-tile.current .ina-icon{background:var(--amber-bg);color:var(--amber)}
  .ina-tile.power .ina-icon{background:var(--teal-bg);color:var(--teal)}
  .ina-tile.peak .ina-icon{background:#f1eafe;color:var(--violet)}
  @media(max-width:500px){.ina-tile{flex-basis:calc(50% - 8px);min-width:130px;padding:8px}.ina-tile .ina-icon{width:30px;height:30px}}

:root{
  --bg:#f5f7fa;--card:#fff;--ink:#0f172a;--ink2:#1e293b;--sub:#64748b;--muted:#94a3b8;--line:#e6ebf1;
  --blue:#2563eb;--green:#16a34a;--green2:#22c55e;--amber:#d97706;--red:#dc2626;--cyan:#0891b2;
}
*{box-sizing:border-box}
html,body{margin:0}
body{font-family:Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink);
     -webkit-font-smoothing:antialiased;min-height:100vh}
button{font-family:inherit}
:focus-visible{outline:2px solid var(--blue);outline-offset:2px}

/* top bar + tabs */
.topbar{height:56px;background:#fff;display:flex;align-items:center;justify-content:space-between;gap:12px;
        padding:0 22px;border-bottom:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px;text-decoration:none;color:var(--ink)}
.brand-mark{width:30px;height:30px;border-radius:9px;background:var(--ink);color:#fff;display:grid;place-items:center}
.brand-mark svg{width:16px;height:16px}
.brand-name{display:block;font-weight:800;font-size:14px}
.brand-sub{display:block;font-size:10.5px;color:var(--muted)}
.conn{display:flex;align-items:center;gap:8px;font-size:11.5px;color:var(--sub);border:1px solid var(--line);
      border-radius:999px;padding:6px 12px;background:#fff;white-space:nowrap}
.conn .dot{width:8px;height:8px;border-radius:50%;background:#ef4444}
.conn.online .dot{background:var(--green2);animation:ping 1.8s infinite}
.conn b{color:var(--ink)}
@keyframes ping{0%{box-shadow:0 0 0 0 rgba(34,197,94,.5)}70%{box-shadow:0 0 0 7px rgba(34,197,94,0)}100%{box-shadow:0 0 0 0 rgba(34,197,94,0)}}
.tabs{display:flex;gap:2px;background:#fff;border-bottom:1px solid var(--line);padding:0 12px;overflow-x:auto;
      position:sticky;top:0;z-index:10}
.tabs a{display:flex;align-items:center;gap:7px;padding:12px 14px;font-size:12.5px;font-weight:600;color:#334155;
        text-decoration:none;border-bottom:2px solid transparent;white-space:nowrap}
.tabs a svg{width:14px;height:14px}
.tabs a:hover{color:var(--blue)}
.tabs a.active{color:var(--blue);border-bottom-color:var(--blue);background:#f5f8ff}
main{max-width:1640px;margin:0 auto;padding:14px}

/* widget grid + card */
.widgets{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
.widgets + .widgets{margin-top:14px}
.widgets.cols-3{grid-template-columns:repeat(3,minmax(0,1fr))}
.span-2{grid-column:span 2}
.span-3{grid-column:span 3}
.span-all{grid-column:1/-1}
.w{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px 12px;display:flex;
   flex-direction:column;min-height:218px;min-width:0;box-shadow:0 1px 2px rgba(15,23,42,.03)}
.w-head{display:flex;align-items:flex-start;gap:10px}
.w-icon{width:28px;height:28px;border-radius:8px;display:grid;place-items:center;flex:none}
.w-icon svg{width:15px;height:15px}
.tone-blue{background:#eff6ff;color:#2563eb}.tone-green{background:#ecfdf5;color:#059669}
.tone-cyan{background:#ecfeff;color:#0891b2}.tone-amber{background:#fffbeb;color:#d97706}
.tone-violet{background:#f5f3ff;color:#7c3aed}.tone-red{background:#fef2f2;color:#dc2626}
.tone-dark{background:#0f172a;color:#fff}.tone-slate{background:#f1f5f9;color:#475569}
.w-title{font-size:13px;font-weight:700;line-height:1.3}
.w-sub{font-size:10.5px;color:var(--muted);margin-top:2px}
.badge{margin-left:auto;font-size:9.5px;font-weight:800;letter-spacing:.05em;padding:3px 8px;border-radius:6px;
       text-transform:uppercase;white-space:nowrap}
.badge.ok{background:#dcfce7;color:#15803d}.badge.warn{background:#fef3c7;color:#b45309}
.badge.bad{background:#fee2e2;color:#b91c1c}.badge.idle{background:#f1f5f9;color:#64748b}
.w-body{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:10px 0;gap:8px}
.w-body.left{align-items:stretch;justify-content:flex-start;padding-top:20px;gap:6px}
.w-foot{border-top:1px solid var(--line);padding-top:10px;margin-top:6px;display:flex;justify-content:space-between;
        align-items:center;gap:10px;font-size:10.5px;color:var(--sub)}
.w-foot b{color:var(--ink);font-weight:700}
.w-foot a{color:var(--blue);font-weight:700;text-decoration:none}
.fv{font-weight:700}.fv.ok{color:var(--green)}.fv.warn{color:var(--amber)}.fv.bad{color:var(--red)}.fv.idle{color:var(--muted)}
.fv.ok:before,.fv.warn:before,.fv.bad:before{content:"";display:inline-block;width:7px;height:7px;border-radius:50%;
       background:currentColor;margin-right:5px;vertical-align:0}

/* radial gauge */
.gauge{width:100%;max-width:220px}
.gauge.lg{max-width:330px}
.gauge svg{display:block;width:100%;height:auto}
.g-track{fill:none;stroke:#eef2f7;stroke-width:8}
.g-zone{fill:none;stroke-width:8}
.g-tick{stroke:#cbd5e1;stroke-width:1.2}
.g-tick.major{stroke:#94a3b8;stroke-width:2}
.g-lbl{font-size:8px;fill:#94a3b8;text-anchor:middle;dominant-baseline:middle;font-weight:600}
.g-needle{transform-origin:100px 100px;transition:transform .9s cubic-bezier(.22,1,.36,1);fill:var(--ink2)}
.g-hub{fill:var(--ink2)}
.readout{display:flex;align-items:baseline;gap:5px;margin-top:-30px}
.readout b{font-size:22px;font-weight:800;letter-spacing:-.02em}
.readout small{font-size:10px;color:var(--muted);font-weight:700;text-transform:uppercase}
.readout.lg{margin-top:-54px}
.readout.lg b{font-size:38px}
.pill{display:inline-flex;align-items:center;gap:5px;font-size:9.5px;font-weight:800;letter-spacing:.05em;
      padding:3px 10px;border-radius:999px;border:1px solid;text-transform:uppercase}
.pill:before{content:"";width:5px;height:5px;border-radius:50%;background:currentColor}
.pill.ok{color:#15803d;background:#f0fdf4;border-color:#bbf7d0}
.pill.warn{color:#b45309;background:#fffbeb;border-color:#fde68a}
.pill.bad{color:#be123c;background:#fff1f2;border-color:#fecdd3}
.pill.idle{color:#64748b;background:#f8fafc;border-color:#e2e8f0}

/* key/value + band bar */
.kv{display:flex;justify-content:space-between;align-items:baseline;gap:10px}
.kv-l{font-size:9.5px;font-weight:800;letter-spacing:.06em;color:var(--sub);text-transform:uppercase}
.kv-v{font-size:17px;font-weight:800;letter-spacing:-.01em}
.kv-v small{font-size:11px;margin-left:2px}
.kv-v.blue{color:var(--blue)}.kv-v.ok{color:var(--green)}.kv-v.warn{color:var(--amber)}.kv-v.bad{color:var(--red)}.kv-v.idle{color:var(--muted)}
.band{position:relative;width:100%;margin:4px 0 6px}
.band-track{position:relative;height:5px;border-radius:3px;background:#eef2f7;overflow:hidden}
.band-seg{position:absolute;top:0;bottom:0}
.band-marker{position:absolute;top:-4px;left:0;width:3px;height:13px;border-radius:2px;background:var(--ink);
             transform:translateX(-50%);transition:left .8s cubic-bezier(.22,1,.36,1)}
.band-ticks{position:relative;height:15px}
.band-ticks span{position:absolute;top:4px;transform:translateX(-50%);font-size:8.5px;color:var(--muted);
                 font-weight:600;white-space:nowrap}
.band-ticks span:first-child{transform:none}
.band-ticks span:last-child{transform:translateX(-100%)}
.band-ticks span.mid{color:var(--green)}

/* motor switch */
.state-big{font-size:34px;font-weight:900;letter-spacing:-.03em;line-height:1}
.state-big.lg{font-size:46px}
.state-big.ok{color:var(--green)}.state-big.stop{color:var(--red)}.state-big.idle{color:var(--muted)}
.seg{display:inline-flex;background:#f1f5f9;border:1px solid var(--line);border-radius:999px;padding:3px;gap:2px}
.seg button{border:0;background:transparent;padding:6px 20px;border-radius:999px;font-size:11px;font-weight:700;
            color:#94a3b8;cursor:pointer;transition:background .2s,color .2s,box-shadow .2s}
.seg button:hover:not(:disabled){color:var(--ink)}
.seg button.active{background:#fff;box-shadow:0 1px 3px rgba(15,23,42,.14)}
.seg button.active[data-v="1"]{color:var(--green)}
.seg button.active[data-v="0"]{color:var(--red)}
.seg button:disabled{cursor:wait;opacity:.6}
.seg.lg button{padding:6px 22px;font-size:11.5px}
.cmd-result{font-size:11px;color:var(--sub);min-height:15px;text-align:center}

/* thermometer + ring */
.thermo{width:46px;flex:none}
.thermo.lg{width:74px}
.thermo svg{width:100%;height:auto;display:block}
.th-fill{transform-origin:30px 128px;transition:transform .9s cubic-bezier(.22,1,.36,1),fill .5s}
.th-bulb{transition:fill .5s}
.ring{position:relative;width:86px;height:86px;flex:none}
.ring.lg{width:170px;height:170px}
.ring svg{width:100%;height:100%;transform:rotate(-90deg)}
.ring-bg{fill:none;stroke:#eef2f7}
.ring-fg{fill:none;stroke-linecap:round;transition:stroke-dashoffset .9s cubic-bezier(.22,1,.36,1),stroke .5s}
.ring-c{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.ring-c b{font-size:18px;font-weight:800}
.ring.lg .ring-c b{font-size:34px}
.ring-c small{font-size:8.5px;color:var(--muted);font-weight:700;text-transform:uppercase;letter-spacing:.06em}

.env-row{display:flex;align-items:center;justify-content:center;gap:14px;width:100%}
.env-col{display:flex;flex-direction:column;align-items:flex-start;gap:4px}
.vsep{width:1px;align-self:stretch;background:var(--line)}
.big{font-size:28px;font-weight:800;letter-spacing:-.02em;line-height:1.1}
.big small{font-size:12px;color:var(--muted);margin-left:3px;font-weight:700}
.big.xl{font-size:46px}
.muted{color:var(--muted);font-size:10.5px}

/* kpi + stats */
.kpi{font-size:40px;font-weight:850;letter-spacing:-.03em;line-height:1}
.kpi small{font-size:13px;color:var(--muted);margin-left:4px;font-weight:700}
.stats{display:grid;grid-template-columns:repeat(3,1fr);width:100%;gap:8px}
.stat{background:#f8fafc;border:1px solid var(--line);border-radius:10px;padding:10px 6px;text-align:center}
.stat span{display:block;font-size:9px;font-weight:800;letter-spacing:.06em;color:var(--sub);text-transform:uppercase}
.stat b{display:block;font-size:19px;font-weight:800;margin-top:4px}

/* trend + state strip */
.trend{position:relative;width:100%;height:170px}
.trend svg{width:100%;height:100%;display:block}
.trend-grid{stroke:#eef2f7;stroke-width:1}
.trend-axis{position:absolute;left:0;top:0;bottom:0;display:flex;flex-direction:column;justify-content:space-between;
            font-size:9px;color:var(--muted);font-weight:600;pointer-events:none}
.trend-axis span{background:rgba(255,255,255,.85);padding:0 3px;border-radius:3px}
.trend-empty{height:100%;width:100%;display:grid;place-items:center;color:var(--muted);font-size:12px}
.strip{display:flex;gap:1px;height:44px;width:100%}
.strip i{flex:1;border-radius:1.5px;background:#e2e8f0;min-width:1px}
.strip i.on{background:#22c55e}.strip i.off{background:#fca5a5}
.legend{display:flex;gap:14px;font-size:10.5px;color:var(--sub)}
.legend i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:5px;vertical-align:-1px}

/* pump fan */
.pump-fan{width:68px;height:68px;border-radius:18px;display:grid;place-items:center;background:#f1f5f9;color:#94a3b8;
          transition:background .4s,color .4s}
.pump-fan svg{width:38px;height:38px}
.pump-fan.on{background:#ecfdf5;color:#16a34a}
.pump-fan.on svg{animation:spin 1.4s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}

/* health matrix */
.section-h{display:flex;align-items:center;gap:8px;margin:22px 2px 10px;font-size:10px;font-weight:800;
           letter-spacing:.14em;color:var(--sub);text-transform:uppercase}
.section-h .ic{width:22px;height:22px;border-radius:7px;background:#eef2ff;color:#4f46e5;display:grid;place-items:center}
.section-h .ic svg{width:12px;height:12px}
.matrix{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px}
.tile{display:flex;align-items:center;gap:12px;padding:13px 14px;border-radius:10px;border:1px solid var(--line);
      background:#fff;transition:background .4s,border-color .4s;min-width:0}
.tile.ok{border-color:#bbf7d0;background:linear-gradient(90deg,#fff 0%,#f0fdf4 100%)}
.tile.warn{border-color:#fcd34d;background:linear-gradient(90deg,#fff 0%,#fffbeb 100%)}
.tile.bad{border-color:#fca5a5;background:linear-gradient(90deg,#fff 0%,#fef2f2 100%)}
.tile-ic{width:30px;height:30px;border-radius:8px;display:grid;place-items:center;flex:none}
.tile-ic svg{width:15px;height:15px}
.tile-l{font-size:9px;font-weight:800;letter-spacing:.1em;color:var(--sub);text-transform:uppercase}
.tile-s{display:flex;align-items:center;gap:6px;font-size:11.5px;font-weight:800;margin-top:3px;text-transform:uppercase;
        white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tile-s:before{content:"";width:7px;height:7px;border-radius:50%;background:#cbd5e1;flex:none}
.tile.ok .tile-s:before{background:#22c55e}.tile.warn .tile-s:before{background:#f59e0b}.tile.bad .tile-s:before{background:#ef4444}

@media (max-width:1280px){
  .widgets,.widgets.cols-3,.matrix{grid-template-columns:repeat(2,minmax(0,1fr))}
  .span-3{grid-column:1/-1}
}
@media (max-width:640px){
  .widgets,.widgets.cols-3,.matrix{grid-template-columns:1fr}
  .span-2,.span-3{grid-column:auto}
  .topbar{padding:0 14px}
  .conn-addr,.brand-sub,#conn-time{display:none}
  .brand-name{white-space:nowrap}
}
@media (prefers-reduced-motion:reduce){
  *,*:before,*:after{animation:none!important;transition:none!important}
}

main{padding:10px}
.widgets{gap:10px}
.widgets + .widgets{margin-top:10px}
.w{padding:10px 12px 8px;min-height:0;border-radius:12px}
.w-head{gap:8px}
.w-icon{width:22px;height:22px;border-radius:6px}
.w-icon svg{width:12px;height:12px}
.w-title{font-size:11.5px}
.w-sub{font-size:9px;margin-top:1px}
.badge{font-size:8px;padding:2px 6px}
.w-body{padding:6px 0;gap:5px}
.w-body.left{padding-top:10px;gap:4px}
.w-foot{font-size:9px;padding-top:6px;margin-top:4px}
.gauge{max-width:160px}
.gauge.lg{max-width:210px}
.readout{margin-top:-22px}
.readout b{font-size:17px}
.readout.lg{margin-top:-30px}
.readout.lg b{font-size:24px}
.pill{font-size:8px;padding:2px 8px}
.state-big{font-size:24px}
.state-big.lg{font-size:30px}
.seg button{padding:4px 14px;font-size:10px}
.seg.lg button{padding:5px 18px;font-size:10.5px}
.cmd-result{font-size:9.5px;min-height:12px}
.kpi{font-size:28px}
.kpi small{font-size:11px}
.big{font-size:22px}
.big.xl{font-size:32px}
.big small{font-size:10px}
.kv-l{font-size:8.5px}
.kv-v{font-size:14px}
.band-ticks span{font-size:7.5px}
.ring{width:68px;height:68px}
.ring.lg{width:120px;height:120px}
.ring-c b{font-size:14px}
.ring.lg .ring-c b{font-size:24px}
.ring-c small{font-size:7.5px}
.thermo{width:34px}
.thermo.lg{width:52px}
.env-row{gap:10px}
.stat{padding:7px 4px}
.stat b{font-size:15px}
.trend{height:90px}
.strip{height:30px}
.pump-fan{width:48px;height:48px;border-radius:12px}
.pump-fan svg{width:26px;height:26px}
.section-h{margin:14px 2px 8px;font-size:9px}
.section-h .ic{width:18px;height:18px}
.matrix{gap:8px}
.tile{padding:8px 10px;gap:8px}
.tile-ic{width:24px;height:24px}
.tile-ic svg{width:12px;height:12px}
.tile-l{font-size:8px}
.tile-s{font-size:10px}
.topbar{height:44px;padding:0 12px}
.brand-mark{width:24px;height:24px;border-radius:7px}
.brand-mark svg{width:13px;height:13px}
.brand-name{font-size:12.5px}
.conn{font-size:10px;padding:4px 10px}
.tabs{padding:0 6px;flex-wrap:wrap;overflow:visible}
.tabs a{padding:8px 9px;font-size:11px;gap:5px}
.tabs a svg{width:12px;height:12px}
/* small fixed-width cards: as many per row as fit, no forced wrapping */
@media (min-width:641px){
  .widgets,.widgets.cols-3,.matrix{grid-template-columns:repeat(auto-fill,180px)}
  .span-2{grid-column:span 2}
  .span-3{grid-column:span 2}
}
.ring{width:60px;height:60px}
.ring-c b{font-size:13px}
.env-row{gap:8px;flex-wrap:wrap}
.w-head>div:nth-child(2){min-width:0;flex:1}
.w-title,.w-sub{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{max-width:48%;overflow:hidden;text-overflow:ellipsis;font-size:7.5px;padding:2px 5px}
.w-head{gap:6px}
.w-icon{width:20px;height:20px}
.w-title{font-size:11px}
.w-foot>span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
/* a little shorter so a row of cards fits a small panel without scrolling */
.ring.lg{width:100px;height:100px}
.ring.lg .ring-c b{font-size:21px}
.thermo.lg{width:42px}
.big.xl{font-size:28px}
.gauge{max-width:150px}
.gauge.lg{max-width:156px}
.readout{margin-top:-20px}
.readout.lg{margin-top:-22px}
.readout.lg b{font-size:21px}
.topbar{height:38px}
.tabs a{padding:6px 9px}
main{padding:8px 10px}
.w-body{padding:4px 0}
.kpi{font-size:26px}

html,body{background:#fff!important;overflow-x:hidden}
.topbar,.tabs{background:#fff!important}
html{scrollbar-width:thin;scrollbar-color:rgba(100,116,139,.35) transparent}
::-webkit-scrollbar{width:6px;height:6px;background:transparent}
::-webkit-scrollbar-track,::-webkit-scrollbar-corner{background:transparent}
::-webkit-scrollbar-thumb{background:rgba(100,116,139,.35);border-radius:3px}
::-webkit-scrollbar-button{display:none}

.w,.tile,.tile.ok,.tile.warn,.tile.bad{background:rgba(186, 230, 253, 0.35)!important;
  border-color:rgba(255,255,255,.6)!important;box-shadow:0 2px 10px rgba(15,23,42,.10)!important}
.tile.ok{border-color:rgba(74,222,128,.85)!important}
.tile.warn{border-color:rgba(251,191,36,.95)!important}
.tile.bad{border-color:rgba(248,113,113,.95)!important}
.w-foot{border-top-color:rgba(15,23,42,.12)!important}
.vsep{background:rgba(15,23,42,.14)!important}
.stat{background:rgba(255,255,255,.25)!important;border-color:rgba(255,255,255,.55)!important}
.seg{background:rgba(255,255,255,.35)!important;border-color:rgba(255,255,255,.65)!important}
.pump-fan{background:rgba(255,255,255,.3)!important}
.pump-fan.on{background:rgba(220,252,231,.6)!important}
.trend-axis span{background:rgba(255,255,255,.5)!important}
.g-track,.ring-bg{stroke:rgba(255,255,255,.45)!important}
.band-track{background:rgba(255,255,255,.45)!important}
/* keep text readable over any background: darker greys + soft white halo */
.w,.tile{--sub:#1e293b;--muted:#334155;
  text-shadow:0 0 2px rgba(255,255,255,.95),0 0 6px rgba(255,255,255,.7)}
.w svg text{fill:#1e293b!important;paint-order:stroke;stroke:rgba(255,255,255,.9);stroke-width:2.5px;stroke-linejoin:round}
.seg button{color:#334155}

:root{--text:var(--ink);--text-dim:var(--sub);--text-mute:var(--muted);
  --navy:var(--ink);--teal:#059669;--border:var(--line);--soft:#eef2f7}
body{padding:0}
.wrap{max-width:1640px;padding:8px 10px}
body[data-page="overview"] .wrap{max-width:1100px}
.topbar{gap:8px;flex-wrap:nowrap}
.brand{flex:none}
.head-right{flex-wrap:nowrap;gap:6px}
.status-pill,.sound-btn{padding:4px 10px;font-size:10px;box-shadow:none}
.controller-error{font-size:9px;color:#64748b;max-width:190px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.controller-error.error{color:#b91c1c;font-weight:700}
.controller-error.ok{color:#15803d}
.tabs.tabbar{margin:0;border:0;border-bottom:1px solid var(--line);border-radius:0;box-shadow:none;backdrop-filter:none;flex-wrap:nowrap;overflow-x:auto}
.tabs button{display:flex;align-items:center;gap:5px;padding:6px 9px;font-size:11px;font-weight:600;
  color:#334155;border:0;border-bottom:2px solid transparent;border-radius:0;background:#fff}
.tabs button svg{width:12px;height:12px;flex:none}
.tabs button:hover{color:var(--blue);background:#f5f8ff}
.tabs button.on{color:var(--blue);border-bottom-color:var(--blue);background:#f5f8ff;box-shadow:none}
.w.card{min-height:0;border-radius:12px;padding:10px 12px 8px;border-color:rgba(147,197,253,.7)!important}
.w-head h3,.w-head .w-title{margin:0;font-size:11.5px;white-space:normal}
.w-body.left{padding-top:8px}
.overview{grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.ov .big,.big{font-size:26px}
.panel-head{margin:10px 0 8px}
.panel-head h2{font-size:15px}
.panel-head p{font-size:11px}
.section-title{margin:16px 0 7px;font-size:12px}
.sensor-grid{gap:8px}
.sensor{background:#ffffff66}
.ina-panel{margin-bottom:10px}
.ina-tile{border-color:#ffffffaa}
.conveyor-control{max-width:none;margin:8px 0}
.conveyor-state{padding:4px 0 8px;margin-bottom:8px}
.btn{font-size:11px;padding:6px 10px;border-radius:7px}
.action-controls{display:flex;gap:14px;flex-wrap:wrap;padding:12px 0 4px}
.action-controls .btn{min-width:190px;min-height:54px;padding:15px 24px;border-radius:12px;font-size:16px;font-weight:750;letter-spacing:.15px;box-shadow:0 5px 14px #102a4318}
.action-controls .btn:hover:not(:disabled){transform:translateY(-2px);box-shadow:0 9px 20px #102a4326}
.action-controls .btn.stop{background:var(--red);color:#fff;border-color:var(--red)}
.action-controls .btn.start-action{background:var(--teal);color:#fff;border-color:var(--teal)}
.ai-count-grid{display:grid;grid-template-columns:1fr 1fr;gap:16px;margin:16px 0}
.ai-lap-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin-bottom:12px}
.ai-lap-card{display:flex;flex-direction:column;gap:5px;padding:14px;min-height:122px}
.ai-lap-card>span{font-size:10px;letter-spacing:.8px;color:var(--text-dim);font-weight:700}
.ai-lap-card>b{font-size:30px;color:var(--navy);line-height:1.15}
.ai-lap-card>small{color:var(--text-dim)}.ai-offline{font-size:20px!important;color:var(--red)!important}
.detector-actions .btn{display:inline-flex;padding:13px 19px;font-size:14px;font-weight:700}
.ai-evidence-grid{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(330px,1fr);gap:14px;margin:14px 0}
.ai-module{min-width:0}.ai-module .w-head{margin-bottom:12px}.ai-module .w-body{padding:0}
.ai-evidence-photo{background:#101923;border:1px solid var(--border);border-radius:9px;overflow:hidden;display:grid;place-items:center;min-height:180px}
.ai-capture-image{display:block;width:100%;max-height:420px;object-fit:contain}
.ai-evidence-meta{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:14px 0}
.ai-evidence-meta>div{display:grid;gap:4px}.ai-evidence-meta small{font-size:9px;color:var(--text-dim);letter-spacing:.45px}.ai-evidence-meta b{font-size:12px;color:var(--navy);font-weight:650}
.ai-evidence-actions{display:flex;flex-wrap:wrap;gap:8px}.detector-open{display:inline-flex;margin-top:12px}
.ai-history{margin-top:14px}.ai-history-head{display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:12px}.ai-history-head p{font-size:11px;color:var(--text-dim);margin:5px 0 0}

.lap-zone-entry{display:flex;align-items:center;justify-content:space-between;gap:18px;padding:14px 16px;margin:8px 0 12px;background:linear-gradient(110deg,#f3f7ff,#f8fbff);border:1px solid #d7e4f3;border-radius:12px}.lap-zone-entry b{font-size:13px;color:var(--navy)}.lap-zone-entry p{margin:4px 0 0;color:var(--text-dim);font-size:11px;line-height:1.5}.lap-zone-entry .btn{flex:none;padding:11px 16px;font-size:12px;font-weight:750}@media(max-width:600px){.lap-zone-entry{align-items:flex-start;flex-direction:column}.lap-zone-entry .btn{width:100%}}
.ai-evidence-dialog{border:1px solid var(--border);border-radius:12px;background:white;color:var(--text);width:min(900px,92vw);max-height:92vh;padding:18px}.ai-evidence-dialog::backdrop{background:#071323bb}.ai-evidence-dialog img{display:block;width:100%;max-height:72vh;object-fit:contain;background:#101923;border-radius:8px}
@media(max-width:850px){.ai-evidence-grid{grid-template-columns:1fr}}
@media(max-width:650px){.ai-count-grid{grid-template-columns:1fr}.ai-lap-grid{grid-template-columns:1fr}}
.primary{background:var(--ink);color:#fff}
.seg button[data-act="start"]{color:var(--green)}
.seg button[data-act="stop"]{color:var(--red)}
.seg button[aria-pressed="true"]{background:#fff;box-shadow:0 1px 3px rgba(15,23,42,.14)}
.login.w{max-width:390px;margin:10vh auto;padding:20px}
@media(max-width:640px){.overview{grid-template-columns:1fr}.topbar{padding:0 8px}}
</style></head><body>
<header class="topbar"><a class="brand" href="#overview"><span class="brand-mark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/></svg></span><span class="brand-name">MineOps</span></a>
<div class="head-right" id="session" hidden><div class="status-pill"><span class="beacon" id="beacon"></span><span id="link">Connecting…</span><small id="controller-error" class="controller-error">Checking</small></div><a class="sound-btn" href="/streams" style="text-decoration:none">Camera Streams</a><button class="sound-btn" id="logout">Sign out</button></div></header>
<nav class="tabs tabbar" id="tabs" aria-label="Mine operations" hidden></nav><main class="wrap">
<form id="login" class="w card login" hidden><h2>Sign in</h2><label>Username<input name="username" autocomplete="username" required></label><label>Password<input name="password" type="password" autocomplete="current-password" required></label><button class="btn primary">Sign in</button><div id="login-error" role="status"></div></form>
<div id="workspace" hidden><div class="notice" id="notice" role="status" hidden></div><div id="panel"></div></div>
</main><script>
"use strict";
const $ = id => document.getElementById(id);
const tabs = {stoneview:"StoneWatch",haulview:"Haulage Detection",overview:"Overview",ai:"AI Overview",power:"Power Consumption",stone:"Coal Conveyor",conveyor:"Truck Logistics",stacker:"Coal Extraction Conveyor",heap:"Stockpile Monitoring",trucks:"Haulage Records",production:"Production Performance",operations:"Workfronts & Delays",control:"Control Center",events:"Event Log",settings:"Settings"};
const navIcons = {"overview": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><rect x=\"3\" y=\"3\" width=\"7\" height=\"7\" rx=\"1\"/><rect x=\"14\" y=\"3\" width=\"7\" height=\"7\" rx=\"1\"/><rect x=\"14\" y=\"14\" width=\"7\" height=\"7\" rx=\"1\"/><rect x=\"3\" y=\"14\" width=\"7\" height=\"7\" rx=\"1\"/></svg>", "ai": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M3 4h18v12H3z\"/><path d=\"M8 20h8M12 16v4\"/><path d=\"m7 11 3-3 2 2 4-4\"/></svg>", "power": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M12 2v10\"/><path d=\"M5.6 5.6a9 9 0 1 0 12.8 0\"/></svg>", "stone": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><rect x=\"2\" y=\"6\" width=\"20\" height=\"12\" rx=\"6\"/><circle cx=\"8\" cy=\"12\" r=\"2.5\"/></svg>", "conveyor": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M12 2v10\"/><path d=\"M18.4 6.6a9 9 0 1 1-12.77.04\"/></svg>", "stacker": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M22 12h-4l-3 9L9 3l-3 9H2\"/></svg>", "heap": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"m12 14 4-4\"/><path d=\"M3.34 19a10 10 0 1 1 17.32 0\"/></svg>", "trucks": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><circle cx=\"12\" cy=\"12\" r=\"10\"/><path d=\"M12 6v6l4 2\"/></svg>", "production": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"m22 7-8.5 8.5-5-5L2 17\"/><path d=\"M16 7h6v6\"/></svg>", "operations": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><path d=\"M20 13c0 5-3.5 7.5-7.66 8.95a1 1 0 0 1-.67-.01C7.5 20.5 4 18 4 13V6a1 1 0 0 1 1-1c2 0 4.5-1.2 6.24-2.72a1.17 1.17 0 0 1 1.52 0C14.51 3.81 17 5 19 5a1 1 0 0 1 1 1z\"/></svg>", "settings": "<svg viewBox=\"0 0 24 24\" fill=\"none\" stroke=\"currentColor\" stroke-width=\"2\" stroke-linecap=\"round\" stroke-linejoin=\"round\" aria-hidden=\"true\"><rect x=\"4\" y=\"4\" width=\"16\" height=\"16\" rx=\"2\"/><rect x=\"9\" y=\"9\" width=\"6\" height=\"6\"/><path d=\"M15 2v2M15 20v2M2 15h2M2 9h2M20 15h2M20 9h2M9 2v2M9 20v2\"/></svg>"};
let token = localStorage.getItem("mineops.token") || "";
let active = "", generation = 0, timer, syncing = false, knownSensors = new Set();
let controlFormDirty = false;
for(const eventName of ["input","change"]){
  $("panel").addEventListener(eventName,e=>{
    if(e.target.closest("#control-settings")) controlFormDirty=true;
  });
}
const commandRuns = new Set();
let controllerFeedback = "";
let idleStopConfig={enabled:true,minutes:5};
let idleStopTimer=null,idleStopLatched=false,lastActivityPostAt=0;
const esc = v => String(v ?? "—").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const num = v => typeof v === "number" ? v.toLocaleString(undefined,{maximumFractionDigits:2}) : "—";
const stamp = v => v ? new Date(v).toLocaleString() : "—";
const stateTag = (s, color) => '<span class="tag '+color+'">'+esc(s)+'</span>';
const cap = v => Math.max(0,Math.min(100,Number(v)||0));
const note = v => '<p class="note">'+esc(v)+'</p>';
const heading = (title,sub) => '<div class="panel-head"><div><h2>'+esc(title)+'</h2><p>'+esc(sub)+'</p></div></div>';
const card = (title,body) => '<article class="w card box"><div class="w-head"><span class="w-icon tone-blue">'+navIcons.overview+'</span><h3 class="w-title">'+esc(title)+'</h3></div><div class="w-body left">'+body+'</div></article>';
const row = (key,val) => '<div class="kv"><span>'+esc(key)+'</span><b>'+esc(val)+'</b></div>';
const table = (columns,rows) => rows.length ? '<div class="table-wrap"><table><thead><tr>'+columns.map(c=>'<th>'+esc(c)+'</th>').join("")+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(c=>'<td>'+c+'</td>').join("")+'</tr>').join("")+'</tbody></table></div>' : note("No records yet.");
const labels = {commanded_on:"Commanded output",detected:"Detection",count:"Count",voltage_v:"Voltage",current_a:"Current",power_w:"Power",position_percent:"Position",rpm:"Speed",height_cm:"Heap height",distance_cm:"Sensor distance",height_valid:"Height valid",calibrated:"Calibrated",sensor_fault:"Sensor fault"};
function valueText(k,v,unit) {
  if(typeof v === "boolean") return k==="commanded_on" ? (v?"ON":"OFF") : k==="detected" ? (v?"Detected":"Clear") : (v?"Yes":"No");
  return (typeof v==="number"?num(v):String(v))+(unit?" "+unit:"");
}
const inaSensors = {
  INA219_44: {title:"Truck logistics drive"},
  INA219_40: {title:"Stockpile drive · INA219 0x40"}
};
const inaMetrics = [
  ["voltage", "ϟ", "Voltage", "voltage_v", "V", 2],
  ["current", "∿", "Current", "current_a", "A", 3],
  ["power", "◉", "Power", "power_w", "W", 2],
  ["peak", "↗", "Peak current", "peak_current_a", "A", 3]
];
function inaPanel(items, id){
  const spec=inaSensors[id];
  const sample=items.find(item=>item.sensor_id===id);
  const fault=sample?.quality==="FAULT"||sample?.values?.sensor_fault===true;
  const online=sample?.communication_state==="ONLINE";
  const status=!sample?"Waiting for data":fault?"Sensor fault":"Latest sample";
  const tag=stateTag(status,fault?"danger":online?"ok":"mute");
  const metrics=inaMetrics.map(([style,icon,label,key,unit,decimals])=>{
    const value=sample?.values?.[key];
    const formatted=!fault&&typeof value==="number"&&Number.isFinite(value)?value.toFixed(decimals):"—";
    return '<div class="ina-tile '+style+'"><span class="ina-icon" aria-hidden="true">'+icon+
      '</span><span class="ina-copy"><span class="ina-label">'+label+'</span><span class="ina-value num">'+
      formatted+'<small>'+unit+'</small></span></span></div>';
  }).join("");
  return '<section class="w card box ina-panel"><div class="section-title ina-heading"><span>'+spec.title+
    '</span>'+tag+'</div><div class="ina-grid">'+
    metrics+'</div>'+(sample?note("Last sample · "+stamp(sample.timestamp)):"")+'</section>';
}
function otherSensors(items){
  return items.filter(item=>item.sensor_id!=="INA219_41"&&!Object.hasOwn(inaSensors,item.sensor_id));
}
let heapAnimation=null, heapDisplayed=null, productionConfigLoaded=false;
let heapDisplayMax=null, heapMaxFetchAt=0, heapMaxFetching=false;
function refreshHeapMaximum(){
  if(heapMaxFetching || Date.now()-heapMaxFetchAt<10000) return;
  heapMaxFetching=true;
  api("/control/settings").then(({settings})=>{
    const m=settings.heap_max_height_cm;
    heapDisplayMax=typeof m==="number" && m>0 ? m : null;
  }).catch(()=>{heapDisplayMax=null;}).finally(()=>{
    heapMaxFetchAt=Date.now(); heapMaxFetching=false;
  });
}
function animateHeap(target, maximum){
  if(heapAnimation)cancelAnimationFrame(heapAnimation);
  if(target===null){heapDisplayed=null;return;}
  if(heapDisplayed===null)heapDisplayed=target;
  const start=heapDisplayed, began=performance.now();
  function frame(now){
    const t=Math.max(0,Math.min(1,(now-began)/1200));
    const eased=t*t*(3-2*t);
    heapDisplayed=start+(target-start)*eased;
    const value=$("heap-smooth-value"), fill=$("heap-smooth-fill");
    if(value)value.textContent=heapDisplayed.toFixed(2);
    if(fill)fill.style.width=(maximum?Math.max(0,Math.min(100,heapDisplayed/maximum*100)):0)+"%";
    if(t<1)heapAnimation=requestAnimationFrame(frame);
  }
  heapAnimation=requestAnimationFrame(frame);
}
function heapSample(items){
  return (items||[]).find(s=>s.sensor_id==="HEAP_HEIGHT_01") ||
    (items||[]).find(s=>s.values?.heap_percent!=null);
}
function heapWarning(items){
  const message=heapSample(items)?.values?.heap_warning;
  return message ? '<div role="alert" style="padding:12px;background:#fee2e2;color:#991b1b;border-radius:10px;margin:12px 0;font-weight:700">'+esc(message)+'</div>' : "";
}
function heapHeightPanel(items){
  const target=heapSample(items)?.values?.heap_percent;
  if(!Number.isFinite(target)){
    animateHeap(null,100);
    return note("Waiting for a fresh valid ToF reading.");
  }
  if(target===0 || target===100)heapDisplayed=target;
  animateHeap(target,100);
  const shown=heapDisplayed??target;
  return heapWarning(items)+'<div class="heap-height-only"><span id="heap-smooth-value">'+
    shown.toFixed(2)+'</span><small>%</small></div>'+
    '<div class="meter"><i id="heap-smooth-fill" style="width:'+shown+'%"></i></div>';
}
function friendlySensorName(id){
  const names={MOTOR_01:"Truck logistics drive",MOTOR_02:"Coal extraction conveyor",MOTOR_03:"Coal conveyor",MOTOR_04:"Stockpile motor",STONE_01:"Stone detection",HEAP_HEIGHT_01:"Heap height sensor",HEAP_POSITION_01:"Heap position sensor"};
  return names[id]||"Equipment sensor";
}
function sensors(items) {
  if(!items?.length) return note("Waiting for sensor data.");
  return '<div class="sensor-grid">'+items.map(s=>{
    const color=s.quality==="FAULT"?"danger":s.communication_state==="ONLINE"?"ok":"warn";
    const status=s.quality==="FAULT"?"Needs attention":s.communication_state==="ONLINE"?"Connected":"Last report";
    return '<div class="sensor"><div class="sensor-head"><strong>'+esc(friendlySensorName(s.sensor_id))+'</strong>'+stateTag(status,color)+'</div>'+ 
      Object.entries(s.values).map(([k,v])=>row(labels[k]||k.replaceAll("_"," "),valueText(k,v,s.units?.[k]))).join("")+note(stamp(s.timestamp))+'</div>';
  }).join("")+'</div>';
}
function banner(message="") { $("notice").hidden=!message; $("notice").textContent=message; }
async function api(path,method="GET",data) {
  const headers = token ? {Authorization:"Bearer "+token} : {};
  if(data!==undefined) headers["Content-Type"]="application/json";
  const response=await fetch("/api"+path,{method,headers,body:data===undefined?undefined:JSON.stringify(data),cache:"no-store",signal:AbortSignal.timeout(8000)});
  const result=await response.json();
  if(response.status===401&&path!=="/auth/login") signOut();
  if(!response.ok) throw new Error(result.error||"HTTP "+response.status);
  return result;
}
function signOut() {
  token=""; localStorage.removeItem("mineops.token");
  generation++; clearTimeout(timer); clearTimeout(idleStopTimer); active=""; $("workspace").hidden=true; $("tabs").hidden=true;
  $("session").hidden=true; $("login").hidden=false;
}
$("logout").onclick=signOut;
$("login").onsubmit=async e=>{
  e.preventDefault(); const form=e.currentTarget; form.querySelector("button").disabled=true;
  $("login-error").textContent="";
  try{const result=await api("/auth/login","POST",Object.fromEntries(new FormData(form)));
    token=result.access_token; localStorage.setItem("mineops.token",token); form.reset(); enter();}
  catch(err){$("login-error").textContent=err.message;}
  finally{form.querySelector("button").disabled=false;}
};
function enter(){
  $("login").hidden=true; $("workspace").hidden=false; $("tabs").hidden=false; $("session").hidden=false;
  resetIdleStopTimer();
  reportDashboardActivity(true);
  loadIdleStopConfig();
  showTab(Object.hasOwn(tabs,location.hash.slice(1))?location.hash.slice(1):"overview");
}
async function loadIdleStopConfig(){
  try{
    const result=await api("/control/settings");
    idleStopConfig={enabled:result.settings.idle_stop_enabled,minutes:result.settings.idle_stop_minutes};
    resetIdleStopTimer();
  }catch(_error){}
}
function showTab(name){
  if(!token||!Object.hasOwn(tabs,name)||active===name)return;
  productionConfigLoaded=false;
  controlFormDirty=false;
  active=name; document.body.dataset.page=name; generation++; clearTimeout(timer); banner();
  history.replaceState(null,"","#"+name);
  $("tabs").innerHTML=Object.entries(tabs).map(([id,text])=>'<button data-tab="'+id+'" class="'+(id===name?"on":"")+'" aria-current="'+(id===name?"page":"false")+'">'+(navIcons[id]||navIcons.overview)+esc(text)+'</button>').join("");
  $("panel").innerHTML=layout(name);
  refresh(generation);
}
$("tabs").onclick=e=>{const btn=e.target.closest("[data-tab]");if(btn)showTab(btn.dataset.tab);};
window.addEventListener("hashchange",()=>showTab(location.hash.slice(1)));
function stoneMotorControls(){
  return '<article class="w card conveyor-control compact-conveyor"><div class="conveyor-actions"><button class="btn turn-on" data-equipment="stone" data-act="start">ON</button><button class="btn turn-off" data-equipment="stone" data-act="stop">OFF</button></div></article>';
}
function controlCenterPage(){
  return heading("Control Center","Remote motor direction, heap speed, idle stop and controller restart")+
    '<div class="notice">Saved settings are stored by MineOps and sent to the ESP32 over Wi-Fi. Routine changes do not require another firmware upload. Stop the motors before changing their direction.</div>'+ 
    '<div id="control-motor-widgets" class="overview"></div>'+ 
    '<div class="space">'+card("Automatic idle stop",'<form id="control-settings" class="controls">'+
      '<label>Idle stop<select name="idle_stop_enabled"><option value="true">Enabled</option><option value="false">Disabled</option></select></label>'+ 
      '<label>Minutes without dashboard activity<input name="idle_stop_minutes" type="number" min="1" max="120" required></label>'+ 
      '<div class="section-title">Motor polarity</div>'+ 
      '<label>Truck logistics · BTS7960<select name="motor1_reverse"><option value="false">LOW / HIGH</option><option value="true">HIGH / LOW</option></select></label>'+ 
      '<label>Road PWM (%)<input name="truck_pwm" type="number" min="1" max="100" required></label>'+
      '<label>Conveyor PWM (%)<input name="conveyor_pwm" type="number" min="1" max="100" required></label>'+
      '<label>Extractor PWM (%) · GPIO33<input name="extractor_pwm" type="number" min="1" max="100" required></label>'+ 
      '<label>Coal conveyor · BTS7960<select name="motor3_reverse"><option value="false">LOW / HIGH</option><option value="true">HIGH / LOW</option></select></label>'+ 
      '<label>Heap motor · BTS7960 direction<select name="heap_reverse"><option value="false">RPWM direction</option><option value="true">LPWM direction</option></select></label>'+ 
      '<div class="section-title">Heap motor PWM</div>'+ 
      '<label>Running PWM (%)<input name="heap_run_pwm" type="number" min="1" max="100" required></label>'+ 
      '<label>Startup PWM (%)<input name="heap_startup_pwm" type="number" min="1" max="100" required></label>'+ 
      '<label>Startup boost (seconds)<input name="heap_startup_seconds" type="number" min="0" max="120" required></label>'+ 
      '<div class="section-title">Heap height limits</div>'+
      '<label>Empty sensor to base (cm)<input name="heap_empty_reference_cm" type="number" min="0" max="10000" step="any" required></label>'+
      '<label>Minimum height (cm)<input name="heap_min_height_cm" type="number" min="0" max="9999" step="any" required></label>'+
      '<label>Maximum height (cm)<input name="heap_max_height_cm" type="number" min="0.1" max="10000" step="any" required></label>'+
      '<button class="btn primary">Save and send to ESP32</button><span id="control-save-result" class="command-result" role="status"></span></form>')+'</div>'+ 
    '<div class="space">'+card("Controller",'<button class="btn turn-off" data-controller-restart>Restart / reboot ESP32</button><div id="controller-command-result" class="command-result" role="status"></div>'+note("The ESP32 turns all motor outputs off before rebooting."))+'</div>'+ 
    '<div class="space">'+card("Recent events",'<div id="control-events"></div><a class="btn" href="#events">Open full event log</a>')+'</div>'+ 
    '<div class="space">'+card("Standalone event widget",'<p class="note">Use this URL in another page. The widget refreshes every 5 seconds.</p>'+ 
      '<label>Widget URL<input id="event-widget-url" readonly><button class="btn" data-copy-field="event-widget-url">Copy widget URL</button></label>'+ 
      '<label>JSON data URL<input id="event-widget-data-url" readonly><button class="btn" data-copy-field="event-widget-data-url">Copy data URL</button></label>'+ 
      '<label>Iframe embed code<textarea id="event-widget-iframe" rows="3" readonly></textarea><button class="btn" data-copy-field="event-widget-iframe">Copy iframe code</button></label>'+ 
      '<iframe id="event-widget-preview" title="MineOps event widget preview" style="width:100%;height:380px;border:0;border-radius:12px"></iframe>'+ 
      note("Anyone with this URL can view recent events. Keep it private."))+'</div>'+ 
    '<div class="space">'+card("Individual inline widgets",'<p class="note">Compact transparent widgets. Motor widgets show only ON/OFF; the ultrasonic widget shows only heap height.</p><div id="control-widget-links" class="info-grid"></div>'+note("Widget URLs can control motors. Share them only with trusted users."))+'</div>';
}
function aiOverview(){

  return heading("AI Overview","Truck lap totals and the stone detector’s saved evidence, processing details and history")+
    '<div class="notice">Detection evidence and detector status are shown here. Open StoneWatch for the live camera stream and detection tools.</div>'+
    '<section><div class="section-title">Truck lap totals · all three levels</div><div id="ai-lap-counts"></div></section>'+
    '<div class="ai-evidence-grid"><section class="w card box ai-module"><div class="w-head"><span class="w-icon tone-blue">▣</span><h3 class="w-title">Latest captured detection</h3></div><div id="ai-latest-capture" class="w-body left">Waiting for a saved stone event.</div></section>'+
    '<section class="w card box ai-module"><div class="w-head"><span class="w-icon tone-blue">◉</span><h3 class="w-title">Camera & inference pipeline</h3></div><div id="ai-inference-pipeline" class="w-body left">Waiting for detector status.</div><a class="btn primary detector-open" href="#stoneview">Open stone detector</a></section></div>'+
    '<section class="w card box ai-module ai-history"><div class="ai-history-head"><div><h3 class="w-title">Detection history</h3><p>Each row is a confirmed appearance event, not a count of individual stones.</p></div><span id="ai-stone-count" class="badge">Waiting</span></div><div id="ai-history-list"></div><div id="ai-history-foot" class="note"></div></section>'+
    '<dialog id="ai-evidence-dialog" class="ai-evidence-dialog"><div class="ai-history-head"><h3>Detection evidence</h3><button class="btn" data-ai-close>Close</button></div><img id="ai-evidence-image" alt="Selected stone detection evidence" hidden><p id="ai-evidence-message" class="note">Loading capture…</p><p id="ai-evidence-details" class="note"></p></dialog>';
}
function layout(name){
  if(name==="stoneview"||name==="haulview"){
    const kind=name==="stoneview"?"stone":"haul";
    return heading(kind==="stone"?"StoneWatch":"Haulage Detection","Live inspection workspace")+
      '<div style="margin:12px 0"><button class="btn primary" id="inspection-edit">Visual editor</button></div>'+
      '<p id="inspection-message">Connecting to detector…</p>'+
      '<iframe id="inspection-frame" title="Inspection workspace" data-kind="'+kind+'" style="width:100%;height:76vh;min-height:550px;border:1px solid #34404d;border-radius:10px;background:#11171d"></iframe>';
  }

  if(name==="control")return controlCenterPage();
  if(name==="events")return heading("Event Log","Recent motor commands, truck detections and MineOps activity")+'<div id="content"></div>';
  if(name==="ai")return aiOverview();
  if(name==="power")return heading(tabs[name],"Latest reported voltage, current and power readings")+
    '<div class="notice">Readings below show the latest values received from the monitoring sensors, with their sample times.</div><div id="power-content"></div>'+ 
    '<div class="space">'+card("Truck logistics drive current history",'<button class="btn primary" data-current-csv>Download current history</button><div id="current-log"></div>')+'</div>';
  if(name==="stone")return heading(tabs[name],"Coal conveyor + heap controls and stone detection")+stoneMotorControls()+'<div class="space detector-actions"><a class="btn primary" href="#stoneview">Open stone detector · adjust freehand area</a></div>'+card("Stone detection",'<div id="stone-detection"></div>');
  if(name==="heap")return heading(tabs[name],"Latest heap height measurement · drive shares coal-conveyor controls")+'<div class="space" id="height-content"></div>';
  if(["conveyor","stacker"].includes(name)){
    if(name==="conveyor")return heading(tabs[name],"Truck logistics drive control")+
      card("Truck Logistics Drive",'<div class="action-controls"><button class="btn start-action" data-act="start">Start truck drive</button><button class="btn stop" data-act="stop">Stop truck drive</button></div><div id="command-result" class="command-result" role="status"></div>')+
      '<div class="space">'+card("Drive status",'<div id="content"></div>')+'</div>';
    return heading(tabs[name],"Coal extraction drive control and equipment readings")+
      '<div class="split-grid">'+card("Coal Extraction Drive",'<div class="action-controls"><button class="btn start-action" data-act="start">Start extractor</button><button class="btn stop" data-act="stop">Stop extractor</button></div><div id="command-result" class="command-result" role="status"></div>')+
      card("Drive status",'<div id="content"></div>')+'</div>';
  }
  if(name==="production")return heading(tabs[name],"Production from loaded laps, extractor rotations and heap height")+
    '<div id="content"></div><div class="space">'+card("Performance settings",'<form id="production-signals" class="controls"><label>Extractor RPM at 100% PWM<input name="extractor_rpm_at_100_pwm" type="number" step="any" min="0" required></label><label>Daily target rotations<input name="extractor_target_rotations" type="number" step="any" min="0" required></label><label>Maximum heap (cm)<input name="heap_max_cm" type="number" step="any" min="0.1" required></label><label>Heap target (%)<input name="heap_target_percent" type="number" step="any" min="1" max="100" required></label><button class="btn primary">Save settings</button></form>')+'</div>'+
    '<div class="space">'+card("Daily production target",'<form id="target" class="controls"><label>Date<input name="date" type="date" required></label><label>Target (t)<input name="tonnes" type="number" step="any" min="1" max="1000000" required></label><button class="btn primary">Save target</button></form>')+'</div>'+
    '<div class="space">'+card("Sensor history",'<form id="history" class="controls"><label>Sensor<input name="sensor" list="sensor-ids" placeholder="Choose a sensor" required pattern="[A-Z0-9_\-]{1,100}"><datalist id="sensor-ids"></datalist></label><label>Range<select name="hours"><option value="1">1 hour</option><option value="6">6 hours</option><option value="24">24 hours</option></select></label><button class="btn primary">Load history</button></form><div id="chart"></div>')+'</div>';
  if(name==="operations")return heading(tabs[name],"Workfront availability and operational interruptions")+
    '<div id="content"></div><div class="space">'+card("Log operational delay",'<form id="delay" class="controls"><label>Category<select name="category"><option>EQUIPMENT</option><option>WEATHER</option><option>SAFETY</option><option>LOGISTICS</option><option>OTHER</option></select></label><label>Description<input name="description" required maxlength="300"></label><button class="btn primary">Save delay</button></form>')+'</div>';
  return heading(tabs[name],{overview:"Production, equipment health and recent activity",trucks:"Truck lap totals and haulage records",settings:"Application and telemetry connection status"}[name])+'<div id="content"></div>';
}
function signalCards(p){
  const s=p.signals||{}, show=v=>typeof v==="number"?num(v):"—";
  return '<div class="section-title">Production performance</div><div class="overview">'+
    card("Combined score",'<div class="big">'+show(s.performance_percent)+'<small>%</small></div>'+
      note("Laps "+show(s.lap_score)+"% · Extractor "+show(s.extractor_score)+"% · Heap "+show(s.heap_score)+"%"))+
    card("Extractor rotations",'<div class="big">'+show(s.extractor_rotations)+'</div>'+note((typeof s.rpm==="number"?num(s.rpm)+" RPM · ":"")+(s.rpm_source||"Waiting for PWM telemetry")))+
    card("Heap level",'<div class="big">'+show(s.heap_percent)+'<small>%</small></div>'+note("Relative to the configured minimum and maximum"))+
    '</div>'+((s.performance_percent==null)?note("Set extractor targets and calibrate the heap to calculate the combined score."):"");
}
function productionCards(p){
  const percent=p.achievement_percent;
  return signalCards(p)+'<div class="overview"><article class="w card ov"><div class="ov-head">Target achieved</div><div class="health-body"><div class="metric-ring" style="--fill:'+cap(percent)+'%"><b>'+num(percent)+'%</b></div>'+note(p.production_date)+'</div></article><article class="w card ov"><div class="ov-head">Estimated production</div><div class="big">'+num(p.actual_tonnes)+'<small>t</small></div>'+note(num(p.lap_count)+' laps · '+num(p.tonnes_per_lap)+' t per new lap')+'<div class="meter"><i style="width:'+cap(percent)+'%"></i></div></article><article class="w card ov"><div class="ov-head">Daily target</div><div class="big">'+num(p.target_tonnes)+'<small>t</small></div></article></div>';
}
async function refresh(version){
  if(active==="stoneview"||active==="haulview"){
    const frame=$("inspection-frame");
    if(frame&&!frame.dataset.ready){
      try{
        await api("/inspection/session","POST",{});
        if(!frame.isConnected)return;
        frame.src="/api/inspection/"+frame.dataset.kind+"/";
        $("inspection-edit").onclick=()=>{frame.src="/api/inspection/"+frame.dataset.kind+(frame.dataset.kind==="haul"?"/calibrate":"/editor");};
        frame.dataset.ready="1";
        $("inspection-message").textContent="";
      }catch(err){if(frame.isConnected)$("inspection-message").textContent=err.message;}
    }
    if(version===generation&&token)timer=setTimeout(()=>refresh(version),5000);
    return;
  }

  if(version!==generation||!token)return;
  const name=active;
  try{
    const dashboard=await api("/dashboard");
    let extra;
    if(name==="overview")extra=await api("/events");
    if(name==="ai"){
      const stone=await api("/stone/events/summary");
      extra={stone};
    }
    if(name==="power"){
      const [readings,current,heap,ina40]=await Promise.all([
        api("/conveyor"),
        api("/conveyor/current").catch(()=>null),
        api("/heap").catch(()=>({sensors:[]})),
        api("/sensors/INA219/40").catch(()=>null)
      ]);
      const byId=new Map();
      for(const sample of [...(readings.sensors||[]),...(heap.sensors||[]),ina40])
        if(sample?.sensor_id)byId.set(sample.sensor_id,sample);
      extra={...readings,sensors:[...byId.values()],current};
    }
    if(name==="conveyor"){
      const [equipment,current]=await Promise.all([
        api("/conveyor"),api("/conveyor/current").catch(()=>null)
      ]);
      extra={...equipment,current};
    }
    if(name==="stone")extra=await api("/stone");
    if(name==="heap")extra={sensors:dashboard.heap?[dashboard.heap]:[]};
    if(["stacker","trucks"].includes(name))extra=await api("/"+name);
    if(name==="production")extra=await api("/production"+($("target")?.elements.date.value?"?date="+encodeURIComponent($("target").elements.date.value):""));
    if(name==="operations")extra=await Promise.all([api("/workfront"),api("/delays")]);
    if(name==="settings")extra=await Promise.all([api("/settings"),api("/integrations/thingsboard/status")]);
    if(name==="control"){
      const [control,events,widget,widgetLinks]=await Promise.all([api("/control/settings"),api("/events"),api("/control/event-widget-link"),api("/control/widget-links")]);
      extra={settings:control.settings,events:events.events||[],widget,widgetLinks:widgetLinks.links||{}};
    }
    if(name==="events")extra=await api("/events");
    if(version!==generation)return;
    const online=dashboard.devices.some(d=>d.status==="ONLINE");
    $("beacon").classList.toggle("ok",online);
    $("link").textContent=online?"Controller connected":"Controller offline";
    const errorLabel=$("controller-error");
    errorLabel.textContent=controllerFeedback || (online?"No errors":"ERROR: Controller offline");
    errorLabel.classList.toggle("error",Boolean(controllerFeedback)||!online);
    errorLabel.classList.toggle("ok",online&&!controllerFeedback);
    if(dashboard.archive_available===false)banner("Database unavailable. Live sensor data remains visible.");
    dashboard.sensors.forEach(s=>knownSensors.add(s.sensor_id));
    render(name,dashboard,extra);
  }catch(err){if(version===generation){$("beacon").classList.remove("ok");$("link").textContent="Connection issue";const e=$("controller-error");e.textContent="ERROR: "+err.message;e.classList.add("error");e.classList.remove("ok");banner(err.message);}}
  finally{if(version===generation&&token)timer=setTimeout(()=>refresh(version),name==="power"?10000:2000);}
}
function truckLoadCards(states){
  const names={"LOAD DETECTED":"Load truck","LOAD TRUCK":"Load truck","LOADED":"Load truck","EMPTY TRUCK":"Empty truck","EMPTY":"Empty truck"};
  const cards=["1","2","3"].filter(k=>{
    const v=states?.[k];return v && names[v.state] && Date.now()-Date.parse(v.at)<30000;
  }).map(k=>card("Level "+k,'<div class="big">'+names[states[k].state]+'</div>'));
  return cards.length?'<div class="section-title">Truck passages</div><div class="overview">'+cards.join("")+'</div>':"";
}
function lapCards(laps){
  return '<div class="section-title">Truck Lap Totals</div><div class="overview">'+
    laps.map(lap=>card(lap.level===0?"Shared load count":"Level "+lap.level+" · Truck "+lap.level,
      '<div class="big">'+num(lap.count)+'<small>laps</small></div>'+
      note(lap.updated_at?"Last recorded · "+stamp(lap.updated_at):"Waiting for sensor"))).join("")+'</div>';
}
function aiLapCards(laps){
  return '<div class="ai-lap-grid">'+(laps||[]).map(lap=>'<article class="w card ai-lap-card"><span>'+(lap.level===0?'SHARED LOADS':'LEVEL '+num(lap.level))+'</span><b>'+num(lap.count)+'</b><small>laps detected</small><small>'+esc(lap.updated_at?"Updated · "+stamp(lap.updated_at):"Waiting for lap report")+'</small></article>').join("")+'</div>';
}
function aiStoneLatest(event){
  if(!event)return note("No confirmed stone detections have been saved yet.");
  let boxes=[];try{boxes=JSON.parse(event.boxes||"[]");}catch{}
  const box=boxes[0],center=box?"X "+num(box.center_x)+" · Y "+num(box.center_y):"Not recorded";
  const id=esc(event.id||"");
  return '<div class="ai-evidence-photo"><img class="ai-capture-image" data-ai-image-id="'+id+'" alt="Latest captured stone detection" loading="lazy"></div>'+
    '<div class="ai-evidence-meta"><div><small>CAPTURED AT · IST</small><b>'+esc(stamp(event.utc))+'</b></div><div><small>RECEIPT → DETECTION</small><b>'+esc(timing(event.receipt_to_detection_ms))+'</b></div><div><small>STONE CENTER · PIXELS</small><b>'+esc(center)+'</b></div><div><small>CONFIRMATION WINDOW</small><b>'+esc(timing(event.confirmation_ms))+'</b></div><div><small>CONFIDENCE</small><b>'+Math.round(Number(event.confidence||0)*100)+'%</b></div><div><small>EVENT RECORD</small><b>Saved</b></div></div>'+
    '<div class="ai-evidence-actions"><button class="btn" data-ai-inspect="'+id+'">Inspect image</button><button class="btn" data-ai-false="'+id+'">False alarm</button><button class="btn" data-ai-download="'+id+'">Download</button></div>';
}
function aiStonePipeline(s){
  if(!s?.available)return note("Detector status is unavailable. Start the stone detector to load its camera and processing details.");
  const source=[s.source_mode,s.source_host,s.transport].filter(Boolean).join(" · ")||"—";
  const model=[s.model_name,s.device].filter(Boolean).join(" · ")||"—";
  const threshold=typeof s.white_threshold==="number"?Math.round(s.white_threshold*100)+"% threshold":typeof s.confidence_threshold==="number"?Math.round(s.confidence_threshold*100)+"% threshold":"—";
  const area=Array.isArray(s.roi_pixels)?s.roi_pixels.join(" × ")+" px area":"—";
  return '<span class="badge '+(s.camera_online===true?"badge-online":"badge-waiting")+'">'+(s.camera_online===true?"CONNECTED":s.camera_online===false?"CAMERA OFFLINE":"WAITING")+'</span>'+
    row("Video source",s.source_mode||"—")+row("Camera · transport",[s.source_host,s.transport].filter(Boolean).join(" · ")||"—")+row("Model · compute",model)+row("Detection settings",[threshold,(s.confirmation_frames==null?"—":s.confirmation_frames+" frame confirmation"),area].filter(Boolean).join(" · "))+row("Current observation",s.state==="present"?"Oversize stone detected":s.state==="absent"?"Normal stone present":"Unknown / waiting")+row("Current confidence",typeof s.confidence==="number"?Math.round(s.confidence*100)+"%":"—")+row("Model processing",s.inference_ms==null?"—":num(s.inference_ms)+" ms")+(s.roi_warning?note(s.roi_warning):"");
}
function aiStoneHistory(events){
  if(!events?.length)return note("No detection events recorded yet.");
  return table(["EVENT ID","CAPTURE TIME · IST","OBSERVATION","CONFIDENCE","RECEIPT → DETECTION","EVIDENCE"],events.map(e=>[
    esc((e.id||"").slice(0,8).toUpperCase()),esc(stamp(e.utc)),"Stone appearance",Math.round(Number(e.confidence||0)*100)+"%",esc(timing(e.receipt_to_detection_ms)),
    '<button class="btn" data-ai-inspect="'+esc(e.id||"")+'">Inspect capture</button>'
  ]));
}
let aiStoneSummary=null;
const timing=value=>value==null?"—":Math.round(Number(value))+" ms";
const aiEvidenceUrls=new Map(),aiEvidencePending=new Map();
async function aiEvidenceUrl(event){
  if(aiEvidenceUrls.has(event.id))return aiEvidenceUrls.get(event.id);
  if(aiEvidencePending.has(event.id))return aiEvidencePending.get(event.id);
  const pending=(async()=>{
    const response=await fetch("/api/stone/evidence/"+encodeURIComponent(event.image),{headers:{Authorization:"Bearer "+token},cache:"default"});
    if(!response.ok)throw new Error("Detection image is unavailable.");
    const url=URL.createObjectURL(await response.blob());aiEvidenceUrls.set(event.id,url);
    while(aiEvidenceUrls.size>30){const first=aiEvidenceUrls.keys().next().value;URL.revokeObjectURL(aiEvidenceUrls.get(first));aiEvidenceUrls.delete(first);}
    return url;
  })();
  aiEvidencePending.set(event.id,pending);
  try{return await pending;}finally{aiEvidencePending.delete(event.id);}
}
function attachAiEvidence(event){
  if(!event?.image)return;
  aiEvidenceUrl(event).then(url=>document.querySelectorAll('[data-ai-image-id="'+CSS.escape(event.id)+'"]').forEach(img=>img.src=url)).catch(()=>{});
}
async function inspectAiEvidence(eventId){
  const event=aiStoneSummary?.events?.find(row=>row.id===eventId)||aiStoneSummary?.latest_event;
  const dialog=$("ai-evidence-dialog");if(!event||!dialog)return;
  const image=$("ai-evidence-image");image.hidden=true;$("ai-evidence-message").textContent="Loading capture…";$("ai-evidence-details").textContent=stamp(event.utc)+" IST · receipt to detection "+timing(event.receipt_to_detection_ms)+" · confirmation "+timing(event.confirmation_ms);dialog.showModal();
  try{image.src=await aiEvidenceUrl(event);image.hidden=false;$("ai-evidence-message").textContent="";}catch(error){$("ai-evidence-message").textContent=error.message;}
}
async function downloadAiEvidence(eventId){
  const event=aiStoneSummary?.events?.find(row=>row.id===eventId)||aiStoneSummary?.latest_event;if(!event)return;
  try{const url=await aiEvidenceUrl(event),link=document.createElement("a");link.href=url;link.download="stone-"+event.id+".jpg";link.click();}catch(error){banner(error.message);}
}
function eventWidgets(events){
  if(!events?.length)return note("No recent events.");
  const icons={COMMAND:"↗",TRUCK:"▣",STONE:"◆",SYSTEM:"●"};
  return '<div class="event-widgets">'+events.map(e=>'<article class="event-widget" data-kind="'+esc(e.category)+'"><span class="event-icon">'+(icons[e.category]||"•")+'</span><div><b>'+esc(e.category||"Activity")+'</b><p>'+esc(e.message)+'</p></div><small>'+esc(stamp(e.timestamp))+'</small></article>').join("")+'</div>';
}
function inlineMotorWidgets(d){
  const motors=[
    ["Truck logistics","conveyor"],["Coal extraction","stacker"],
    ["Coal conveyor + heap","stone"]
  ];
  return motors.map(([label,equipment])=>{
    return '<article class="w card ov compact-motor"><div class="ov-head">'+esc(label)+'</div><div class="ov-actions"><button class="btn turn-on" data-equipment="'+equipment+'" data-act="start">ON</button><button class="btn turn-off" data-equipment="'+equipment+'" data-act="stop">OFF</button></div></article>';
  }).join("");
}
function render(name,d,extra){
  let html="";
    if(name==="overview")html=heapWarning(d.sensors)+(d.archive_available===false?note("Production totals unavailable."):productionCards(d.production))+
    (d.laps.length?lapCards(d.laps):"")+
    '<div class="section-title">Equipment status</div>'+sensors(otherSensors(d.sensors))+
    '<div class="space">'+card("Recent activity",eventWidgets(extra.events.slice(0,8)))+'</div>';
  if(["conveyor","stacker"].includes(name)) html=sensors(otherSensors(extra.sensors));
  if(name==="stone")$("stone-detection").innerHTML=sensors(d.sensors.filter(sensor=>sensor.sensor_id==="STONE_01"));
  if(name==="stone"){
    const motor=d.sensors.find(sensor=>sensor.sensor_id==="MOTOR_03");
    const commandedOn=motor?.values?.commanded_on;
    document.querySelectorAll('[data-equipment="stone"]').forEach(button=>{
      button.setAttribute("aria-pressed",String(motor?.communication_state==="ONLINE"&&
        typeof commandedOn==="boolean"&&commandedOn===(button.dataset.act==="start")));
    });
  }
  if(name==="heap"){
    $("height-content").innerHTML=heapHeightPanel(extra.sensors);
  }
  if(name==="power"){$("power-content").innerHTML=inaPanel(extra.sensors,"INA219_44")+inaPanel(extra.sensors,"INA219_40");
    $("current-log").innerHTML=extra.current?table(["Sample time","Current (A)","Peak (A)","Quality"],extra.current.readings.map(r=>[esc(stamp(r.timestamp)),num(r.current_a),num(r.peak_current_a),esc(r.quality)])):note("Current history is unavailable.");
  }
  if(name==="trucks")html='<div class="lap-zone-entry"><div><b>Truck detection zones</b><p>View live inspection and adjust zones in MineOps.</p></div><a class="btn primary" href="#haulview">Open haulage detection</a></div>'+lapCards(extra.laps)+truckLoadCards(extra.truck_states)+'<div class="section-title">Lap Detection Records</div>'+card("Recent recorded passes",(extra.lap_records?.length?table(["Level","Lap number","Recorded at"],extra.lap_records.map(r=>[r.level===0?"Shared":"Level "+num(r.level),num(r.lap_number),esc(stamp(r.detected_at))])):note("No new lap records yet. Individual records begin with lap increases received after this update.")))+'<div class="section-title">Haulage Records</div><div class="overview">'+card("Active trips",'<div class="big">'+num(extra.active_trips)+'</div>')+card("Completed trips",'<div class="big">'+num(extra.completed_trips)+'</div>')+'</div><div class="space">'+card("Haulage Trip Log",table(["Truck","Arrival","Departure","Cycle","Tonnes","Status"],extra.trips.map(t=>[esc(t.truck_id),esc(stamp(t.started_at)),esc(stamp(t.ended_at)),t.ended_at?num((new Date(t.ended_at)-new Date(t.started_at))/1000)+" s":"—",num(t.tonnes),esc(t.status)])))+'</div>';
  if(name==="production"){
    html=productionCards(extra);
    if(!productionConfigLoaded){
      productionConfigLoaded=true;
      api("/production/config").then(({config})=>{
        const f=$("production-signals");
        if(f)for(const [k,v] of Object.entries(config))if(f.elements[k])f.elements[k].value=v;
      }).catch(()=>{productionConfigLoaded=false;});
    }
    const form=$("target");
    if(!form.elements.date.value)form.elements.date.value=extra.production_date;
    if(!form.elements.tonnes.value)form.elements.tonnes.value=extra.target_tonnes;
    $("sensor-ids").innerHTML=[...knownSensors].sort().map(id=>'<option value="'+esc(friendlySensorName(id))+'"></option>').join("");
  }
  if(name==="operations"){
    const [work,delays]=extra;
    html=card("Workfront status",table(["Workfront","Status","Updated","Set status"],work.workfronts.map(w=>[esc(w.name),esc(w.status),esc(stamp(w.updated_at)),['AVAILABLE','RESTRICTED','UNAVAILABLE'].map(s=>'<button class="btn" data-work="'+esc(w.id)+'" data-status="'+s+'" '+(s===w.status?"disabled":"")+'>'+s+'</button>').join(" ")])))+
      '<div class="space">'+card("Operational delays",table(["Category","Description","Opened","Status","Action"],delays.delays.map(x=>[esc(x.category),esc(x.description),esc(stamp(x.started_at)),esc(x.status),x.status==="OPEN"?'<button class="btn" data-close="'+Number(x.id)+'">Close</button>':esc(stamp(x.ended_at))])))+'</div>';
  }
  if(name==="control"){
    const cfg=extra.settings, form=$("control-settings");
    if(form && !controlFormDirty && !form.contains(document.activeElement)){
      for(const key of ["heap_empty_reference_cm","heap_min_height_cm","heap_max_height_cm",
                        "idle_stop_enabled","motor1_reverse","motor3_reverse","heap_reverse",
                        "idle_stop_minutes","truck_pwm","conveyor_pwm","extractor_pwm",
                        "heap_run_pwm","heap_startup_pwm","heap_startup_seconds"]){
        if(form.elements[key])form.elements[key].value=String(cfg[key]);
      }
    }
    $("control-motor-widgets").innerHTML=inlineMotorWidgets(d);
    $("control-events").innerHTML=eventWidgets(extra.events.slice(0,5));
    $("event-widget-url").value=extra.widget.url;
    $("event-widget-data-url").value=extra.widget.data_url;
    $("event-widget-iframe").value=extra.widget.iframe_html;
    $("event-widget-preview").src=extra.widget.url;
    $("control-widget-links").innerHTML=Object.entries(extra.widgetLinks).map(([slug,url])=>'<label class="info-card"><h3>'+esc(slug.replaceAll("-"," "))+'</h3><input id="widget-link-'+esc(slug)+'" value="'+esc(url)+'" readonly><button class="btn" data-copy-field="widget-link-'+esc(slug)+'">Copy URL</button></label>').join("");

  }
  if(name==="events")html=eventWidgets(extra.events||[]);
  if(name==="settings"){
    const [settings,cloud]=extra;
    const connected=d.devices.some(x=>x.status==="ONLINE");
    html=card("System status",row("Mode",settings.demo_mode?"Demo configuration":"Hardware")+row("Controller",connected?"Connected":"Offline")+'<div class="controls" style="margin:6px 0"><button class="btn turn-off" data-controller-restart>Restart / reboot ESP32</button><small id="controller-command-result" class="controller-error">'+esc(controllerFeedback|| (connected?"No errors":"ERROR: Controller offline"))+'</small></div>'+row("ThingsBoard",cloud.configured?cloud.thingsboard.status:"Disabled")+note("Restart turns all motor outputs off before reboot. Configure idle stop, motor polarity and heap PWM in Control Center."));
  }
  if(name==="ai"){
    const stone=extra?.stone;
    aiStoneSummary=stone;
    $("ai-lap-counts").innerHTML=aiLapCards(d.laps);
    $("ai-stone-count").textContent=stone?.available
      ?num(stone.count)+" saved · "+num(stone.today_count)+" today"
      :"Detector offline";
    $("ai-latest-capture").innerHTML=stone?.available?aiStoneLatest(stone.latest_event):note("Stone detector is offline or unavailable.");
    $("ai-inference-pipeline").innerHTML=aiStonePipeline(stone);
    $("ai-history-list").innerHTML=stone?.available?aiStoneHistory(stone.events):note("Detection history is unavailable.");
    $("ai-history-foot").textContent=stone?.available?"Showing the latest "+Math.min((stone.events||[]).length,100)+" saved events · all-time total "+num(stone.count):"";
    if(stone?.available&&stone.latest_event)attachAiEvidence(stone.latest_event);
  }
  if(name!=="stone"&&name!=="heap"&&$("content"))$("content").innerHTML=html;
}
async function command(action, name=active){
  const version=generation;
  if(commandRuns.has(name)&&action!=="stop")return;
  const verb=action;
  const text=message=>{
    if(name!=="controller")return;
    controllerFeedback=message;
    const top=$("controller-error");
    if(top){top.textContent=message;top.classList.add("error");top.classList.remove("ok");}
    if(version===generation&&$("controller-command-result"))$("controller-command-result").textContent=message;
  };
  if(verb!=="stop")commandRuns.add(name);
  try{
    let result=await api("/"+name+"/command","POST",{action:verb});
    for(let attempt=0;attempt<22&&result.status==="PENDING"&&token;attempt++){
      await new Promise(resolve=>setTimeout(resolve,800));
      result=await api("/commands/"+encodeURIComponent(result.command_id));
    }
    text(result.status==="SUCCEEDED"?(name==="controller"?"Restart acknowledged; controller reconnecting.":"Command completed."):result.status==="FAILED"?(result.message||"ERROR: Command failed."):result.status);
  }catch(err){text("ERROR: "+err.message);}
  finally{if(verb!=="stop")commandRuns.delete(name);}
}
function resetIdleStopTimer(){
  clearTimeout(idleStopTimer); idleStopLatched=false;
  if(token&&idleStopConfig.enabled)
    idleStopTimer=setTimeout(()=>{
      idleStopLatched=true;
      banner("Dashboard idle threshold reached. MineOps will send stop commands when the ESP32 polls the backend.");
    },idleStopConfig.minutes*60*1000);
}
function reportDashboardActivity(force=false){
  const now=Date.now();
  if(!token||(!force&&now-lastActivityPostAt<10000))return;
  lastActivityPostAt=now;
  api("/control/activity","POST",{}).catch(()=>{});
}
for(const eventName of ["click","keydown","pointerdown","pointermove","touchstart","input","change","scroll"]){
  window.addEventListener(eventName,()=>{if(token){resetIdleStopTimer();reportDashboardActivity();}},{passive:true});
}
async function copyFieldValue(id){
  const field=$(id);if(!field)return;
  try{
    await navigator.clipboard.writeText(field.value);
  }catch(_error){
    field.focus();field.select();
    if(!document.execCommand("copy")){banner("Copy failed. Select and copy the field manually.");return;}
  }
  banner("Copied to clipboard.");
}
async function downloadChainCurrent(button){
  button.disabled=true;
  try{
    const response=await fetch("/api/conveyor/current.csv",{
      headers:{Authorization:"Bearer "+token},cache:"no-store"
    });
    if(response.status===401){signOut();return;}
    if(!response.ok)throw new Error("CSV download failed (HTTP "+response.status+").");
    const url=URL.createObjectURL(await response.blob());
    const link=document.createElement("a");
    link.href=url;
    link.download="truck-logistics-drive-current.csv";
    link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1000);
  }catch(err){banner(err.message);}
  finally{button.disabled=false;}
}
$("panel").onclick=async e=>{
  const b=e.target.closest("button");
  if(!b)return;
  if(b.dataset.aiInspect){await inspectAiEvidence(b.dataset.aiInspect);return;}
  if(b.dataset.aiDownload){await downloadAiEvidence(b.dataset.aiDownload);return;}
  if(b.dataset.aiFalse){b.disabled=true;try{await api("/stone/feedback","POST",{kind:"false_alarm",event_id:b.dataset.aiFalse});banner("False alarm saved for review.");}catch(err){banner(err.message);}finally{b.disabled=false;}return;}
  if(b.hasAttribute("data-ai-close")){b.closest("dialog")?.close();return;}
  if(b.hasAttribute("data-current-csv")){await downloadChainCurrent(b);return;}
  if(b.dataset.copyField){await copyFieldValue(b.dataset.copyField);return;}
  if(b.hasAttribute("data-controller-restart")){await command("restart","controller");return;}
  if(b.dataset.act){await command(b.dataset.act,b.dataset.equipment);return;}
  if(!b.dataset.work&&!b.dataset.close)return;
  if(syncing)return;
  syncing=true; b.disabled=true;
  try{
    if(b.dataset.work)await api("/workfront/status","POST",{workfront_id:b.dataset.work,status:b.dataset.status});
    if(b.dataset.close)await api("/delays","POST",{action:"close",id:Number(b.dataset.close)});
    banner("Saved.");
  }catch(err){banner(err.message);}
  finally{syncing=false;b.disabled=false;}
};
$("panel").onsubmit=async e=>{
  e.preventDefault();
  const form=e.target, fields=Object.fromEntries(new FormData(form)), version=generation;
  const submit=form.querySelector("button");submit.disabled=true;
  try{
    if(form.id==="control-settings"){
      const boolValue=key=>fields[key]==="true";
      const saved=await api("/control/settings","PUT",{
        idle_stop_enabled:boolValue("idle_stop_enabled"),
        idle_stop_minutes:Number(fields.idle_stop_minutes),
        motor1_reverse:boolValue("motor1_reverse"),extractor_pwm:Number(fields.extractor_pwm),
        truck_pwm:Number(fields.truck_pwm),conveyor_pwm:Number(fields.conveyor_pwm),
        motor3_reverse:boolValue("motor3_reverse"),heap_reverse:boolValue("heap_reverse"),
        heap_run_pwm:Number(fields.heap_run_pwm),heap_startup_pwm:Number(fields.heap_startup_pwm),
        heap_startup_seconds:Number(fields.heap_startup_seconds),
        heap_empty_reference_cm:Number(fields.heap_empty_reference_cm),
        heap_min_height_cm:Number(fields.heap_min_height_cm),
        heap_max_height_cm:Number(fields.heap_max_height_cm)
      });
      if(version===generation){
        // Keep new edits made while the request was in flight.
        const current=Object.fromEntries(new FormData(form));
        if(Object.keys(fields).every(k=>current[k]===fields[k])) controlFormDirty=false;
      }
      idleStopConfig={enabled:saved.settings.idle_stop_enabled,minutes:saved.settings.idle_stop_minutes};
      resetIdleStopTimer();
      if(version===generation)banner("Control settings saved. The ESP32 will apply them on its next poll; no firmware upload is needed.");
    }
    if(form.id==="production-signals"){
      const config=Object.fromEntries(Object.entries(fields).map(([k,v])=>[k,Number(v)]));
      await api("/production/config","PUT",config);
      if(version===generation)banner("Production settings saved.");
    }
    if(form.id==="target"){const updated=await api("/production/target","PUT",{production_date:fields.date,target_tonnes:Number(fields.tonnes)});if(version===generation){$("content").innerHTML=productionCards(updated);banner("Target saved.");}}
    if(form.id==="delay"){await api("/delays","POST",fields);form.reset();if(version===generation)banner("Delay recorded.");}
    if(form.id==="history"){
      const selectedSensor=[...knownSensors].find(id=>friendlySensorName(id)===fields.sensor.trim());
      if(!selectedSensor)throw new Error("Choose a sensor from the list.");
      const result=await api("/history?"+new URLSearchParams({sensor:selectedSensor,hours:fields.hours}));
      if(version===generation)chart(result.points);
    }
  }catch(err){if(version===generation)banner(err.message);}
  finally{submit.disabled=false;}
};
function chart(points){
  const keys=[...new Set(points.flatMap(p=>Object.keys(p.values).filter(k=>typeof p.values[k]==="number")))];
  if(!keys.length){$("chart").innerHTML=note("No numeric readings in this time range.");return;}
  $("chart").innerHTML=keys.map(key=>{
    const series=points.filter(p=>typeof p.values[key]==="number");
    const values=series.map(p=>p.values[key]);
    const lo=Math.min(...values),hi=Math.max(...values);
    const first=Date.parse(series[0].timestamp), last=Date.parse(series.at(-1).timestamp);
    const xy=series.map(p=>[20+(Date.parse(p.timestamp)-first)/(last-first||1)*560,hi===lo?70:125-(p.values[key]-lo)/(hi-lo)*110]);
    const line=xy.map(p=>p.join(",")).join(" ");
    const dot=xy.at(-1);
    return '<div class="section-title">'+esc(labels[key]||key)+'<span class="aside">Min '+num(lo)+' · Max '+num(hi)+' '+esc(series[0].units?.[key]||"")+'</span></div>'+
      '<svg class="chart" viewBox="0 0 600 140" role="img" aria-label="Sensor history plot" preserveAspectRatio="none"><path d="M20 15V125H580" fill="none" stroke="#e3e8ef"/><polyline points="'+line+'" fill="none" stroke="#0f9d78" stroke-width="2" vector-effect="non-scaling-stroke"/><circle cx="'+dot[0]+'" cy="'+dot[1]+'" r="3" fill="#0f9d78"/></svg>'+note(stamp(series[0].timestamp)+" to "+stamp(series.at(-1).timestamp));
  }).join("");
}
if(token)enter();else signOut();
</script></body></html>
"""

def main():
    parser = argparse.ArgumentParser(description="Start the standalone MineOps server.")
    parser.add_argument("--port", type=int, default=net.web_port)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--show-credentials", action="store_true",
                        help="Print credentials and exit.")
    args = parser.parse_args()
    app = create_app(data_dir=args.data_dir)
    if app.extensions["fresh_credentials_created"] or args.show_credentials:
        print(f"Dashboard login: {app.config['ADMIN_USERNAME']}", flush=True)
        print(f"Dashboard password: {app.config['ADMIN_PASSWORD']}", flush=True)
    if args.show_credentials:
        return


    from waitress import serve

    print(f"MineOps listening on port {args.port}.", flush=True)
    serve(app, host=args.host, port=args.port, threads=8)



# Separate read-only raw ToF page.
TOF_RAW_HTML = '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n<title>Raw ToF reading</title>\n<style>\n*{box-sizing:border-box}body{margin:0;background:#151b22;color:#e3edf5;font:16px system-ui;min-height:100vh;display:grid;place-items:center;padding:20px}\nmain{width:min(420px,100%);background:#202a34;border:1px solid #394957;border-radius:14px;padding:24px}\nh1{font-size:20px;margin:0 0 12px;font-weight:550}#reading{font-size:48px;font-weight:650;color:#65d7aa;font-variant-numeric:tabular-nums}\np{color:#aebfcd;font-size:14px;line-height:1.5}input,button{font:inherit;border-radius:7px;border:1px solid #536473;padding:10px;background:#2b3742;color:inherit;width:100%;margin:4px 0}\nbutton{cursor:pointer;background:#e7b761;color:#19212a}#login[hidden]{display:none}\n</style>\n<main><h1>Raw ToF distance</h1><div id="reading">—</div><p id="info">Waiting for sensor</p>\n<form id="login" hidden><input name="username" placeholder="Username" autocomplete="username" required><input name="password" type="password" placeholder="Password" autocomplete="current-password" required><button>Sign in</button></form></main>\n<script>\nconst reading=document.getElementById(\'reading\'),info=document.getElementById(\'info\'),form=document.getElementById(\'login\');\nlet token=localStorage.getItem(\'mineops.token\')||\'\';\nform.onsubmit=async e=>{e.preventDefault();try{\n const r=await fetch(\'/api/auth/login\',{method:\'POST\',headers:{\'Content-Type\':\'application/json\'},body:JSON.stringify(Object.fromEntries(new FormData(form)))});\n const d=await r.json();if(!r.ok)throw Error(\'Sign-in failed\');token=d.access_token;localStorage.setItem(\'mineops.token\',token);form.reset();form.hidden=true;poll();\n}catch(e){info.textContent=e.message}};\nasync function poll(){\n if(!token){form.hidden=false;info.textContent=\'Sign in to view the sensor.\';return}\n try{\n const r=await fetch(\'/api/tof/raw\',{headers:{Authorization:\'Bearer \'+token},cache:\'no-store\'});\n if(r.status===401){token=\'\';localStorage.removeItem(\'mineops.token\');form.hidden=false;reading.textContent=\'—\';info.textContent=\'Sign in to view the sensor.\';return}\n if(!r.ok)throw Error();const d=await r.json();\n reading.textContent=d.fresh&&typeof d.raw_mm===\'number\'?d.raw_mm+\' mm\':\'—\';\n info.textContent=!d.received?\'Waiting for HEAP_HEIGHT_01 telemetry\':!d.fresh?\'Sensor data is stale\':!d.has_raw?\'Raw field unavailable. Update ESP32 telemetry.\':d.raw_mm===null?\'No valid raw reading\':\'Updated \'+new Date(d.received).toLocaleTimeString();\n }catch{reading.textContent=\'—\';info.textContent=\'Connection unavailable\'}\n setTimeout(poll,1000);\n}\npoll();\n</script></html>\n'

@api.get("/tof/page")
def tof_raw_page():
    response=current_app.response_class(TOF_RAW_HTML, mimetype="text/html")
    response.headers["Cache-Control"]="no-store"
    return response

@api.get("/tof/raw")
@require_scope("user")
def tof_raw_reading():
    item=_live_telemetry().latest("HEAP_HEIGHT_01")
    if not item:
        return jsonify(received=None, fresh=False, has_raw=False, raw_mm=None)
    values=item.get("values", {})
    received=item.get("received_at")
    last=_parse_datetime(received) if received else None
    age=(datetime.now(IST)-last).total_seconds() if last else None
    fresh=age is not None and 0 <= age <= 10
    raw=values.get("raw_distance_mm")
    valid=type(raw) is int and 0 <= raw < 65535 and values.get("tof_raw_valid") is True
    response=jsonify(received=received, fresh=fresh, has_raw="tof_raw_valid" in values,
                     raw_mm=raw if valid else None)
    response.headers["Cache-Control"]="no-store"
    return response

STREAMS_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MineOps · Camera Streams</title>
<style>
:root{color-scheme:dark;--panel:rgba(15,23,42,.58);--line:rgba(255,255,255,.16);--muted:#b4bcc8;font:15px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif;color:#f3f4f6}
*{box-sizing:border-box}
html,body{margin:0;min-height:100vh;background:radial-gradient(circle at top right,#162032 0%,#090a0c 55%) fixed}
.topbar{border-bottom:1px solid var(--line);padding:12px 22px;display:flex;align-items:center;justify-content:space-between;gap:12px;background:rgba(12,14,18,.78);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}
.brand{display:inline-flex;align-items:center;gap:8px;background:#ffffff;color:#090a0c;padding:8px 16px;border-radius:8px;font-size:15px;font-weight:850;letter-spacing:.7px;text-transform:uppercase;text-decoration:none}
.back{border:1px solid rgba(255,255,255,.24);border-radius:8px;padding:9px 16px;background:rgba(255,255,255,.08);color:#ffffff;font-size:14px;font-weight:750;text-decoration:none;text-transform:uppercase}
main{max-width:760px;margin:28px auto;padding:0 18px}
.card{background:var(--panel);backdrop-filter:blur(16px);border:1px solid var(--line);border-radius:14px;padding:24px;box-shadow:0 14px 34px rgba(0,0,0,.35)}
h1{margin:0 0 6px;font-size:22px;font-weight:800;letter-spacing:.3px;text-transform:uppercase}
p.sub{margin:0 0 20px;color:var(--muted);font-size:14px}
form{display:grid;gap:14px}
label{display:grid;gap:6px;font-size:13.5px;font-weight:750;color:var(--muted);text-transform:uppercase;letter-spacing:.4px}
input{width:100%;border:1px solid rgba(255,255,255,.24);border-radius:9px;padding:11px 14px;background:rgba(10,14,22,.82);color:#ffffff;font:15px ui-monospace,monospace}
input:focus{outline:2px solid #ffffff;outline-offset:1px}
.actions{display:flex;gap:10px;align-items:center;margin-top:6px;flex-wrap:wrap}
button{border:1px solid rgba(255,255,255,.24);border-radius:9px;padding:11px 18px;background:#22c55e;border-color:#22c55e;color:#ffffff;font:14.5px/1 Inter,system-ui,sans-serif;font-weight:800;text-transform:uppercase;cursor:pointer}
button:hover:not(:disabled){background:#16a34a}
button:disabled{opacity:.5;cursor:wait}
.msg{padding:11px 14px;border-radius:9px;background:rgba(255,255,255,.06);border:1px solid var(--line);font-size:14px;font-weight:650;color:#e5e7eb}
.msg.ok{background:rgba(34,197,94,.18);border-color:rgba(34,197,94,.45);color:#bbf7d0}
.msg.err{background:rgba(239,68,68,.2);border-color:rgba(239,68,68,.45);color:#fecaca}
[hidden]{display:none!important}
</style></head><body>
<header class="topbar"><a class="brand" href="/">MineOps · Camera Streams</a><a class="back" href="/">← Back to Dashboard</a></header>
<main>
<section class="card">
  <h1>Camera RTSP Streams</h1>
  <p class="sub">Update camera RTSP URLs directly from the browser. Saving restarts the detectors automatically.</p>
  <form id="login" hidden>
    <label>Username <input name="username" autocomplete="username" required></label>
    <label>Password <input name="password" type="password" autocomplete="current-password" required></label>
    <div class="actions"><button type="submit">Sign in</button></div>
  </form>
  <form id="streams" hidden>
    <label>Truck Camera (Port 5505) <input name="truck" placeholder="rtsp://10.10.10.213:554" required></label>
    <label>Stone Conveyor Camera (Port 8080) <input name="stone" placeholder="rtsp://10.10.10.212:554" required></label>
    <label>Heap Viewer Camera (Optional) <input name="heap" placeholder="rtsp://..."></label>
    <label>Overall Mine Camera (Optional) <input name="whole_mine" placeholder="rtsp://10.10.10.207:554"></label>
    <div class="actions"><button type="submit" id="saveBtn">Save &amp; Restart Detectors</button></div>
  </form>
  <div id="msg" class="msg" style="margin-top:14px">Loading streams…</div>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
let token=localStorage.getItem("mineops.token")||"";
function showMsg(text,kind){const m=$("msg");m.textContent=text;m.className="msg"+(kind?" "+kind:"");}
async function load(){
  if(!token){$("login").hidden=false;$("streams").hidden=true;showMsg("Sign in with MineOps credentials to edit streams.","");return;}
  try{
    const r=await fetch("/api/streams",{headers:{Authorization:"Bearer "+token},cache:"no-store"});
    if(r.status===401){token="";localStorage.removeItem("mineops.token");return load();}
    const d=await r.json();if(!r.ok)throw Error(d.error||"Failed to load");
    $("login").hidden=true;$("streams").hidden=false;
    for(const k of ["truck","stone","heap","whole_mine"])$("streams").elements[k].value=d.cameras[k]||"";
    showMsg("Streams loaded from URLs_and_IPs.txt.","");
  }catch(e){showMsg(e.message,"err");}
}
$("login").onsubmit=async e=>{
  e.preventDefault();
  try{
    const r=await fetch("/api/auth/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(Object.fromEntries(new FormData($("login"))))});
    const d=await r.json();if(!r.ok)throw Error(d.error||"Login failed");
    token=d.access_token;localStorage.setItem("mineops.token",token);$("login").reset();load();
  }catch(err){showMsg(err.message,"err");}
};
$("streams").onsubmit=async e=>{
  e.preventDefault();const btn=$("saveBtn");btn.disabled=true;
  try{
    const payload=Object.fromEntries(new FormData($("streams")));
    const r=await fetch("/api/streams",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+token},body:JSON.stringify(payload)});
    const d=await r.json();if(!r.ok)throw Error(d.error||"Save failed");
    showMsg("Saved! Restarting detectors with new RTSP links…","ok");
    setTimeout(async()=>{
      for(let i=0;i<20;i++){
        try{const h=await fetch("/api/health",{cache:"no-store"});if(h.ok){showMsg("Saved & detectors restarted successfully!","ok");btn.disabled=false;return;}}catch{}
        await new Promise(res=>setTimeout(res,700));
      }
      showMsg("Saved. Refresh the page in a few seconds.","ok");btn.disabled=false;
    },1200);
  }catch(err){showMsg(err.message,"err");btn.disabled=false;}
};
load();
</script></body></html>"""


def streams_page():
    response=current_app.response_class(STREAMS_HTML, mimetype="text/html")
    response.headers["Cache-Control"]="no-store"
    return response


@api.get("/streams")
@require_scope("user")
def get_streams():
    import configparser
    urls_path = Path(__file__).resolve().parent.parent / "URLs_and_IPs.txt"
    cfg = configparser.ConfigParser(interpolation=None)
    with urls_path.open(encoding="utf-8-sig") as f:
        cfg.read_file(f)
    cams = {k: cfg["Cameras"].get(k, "").strip() for k in ("truck", "stone", "heap", "whole_mine")}
    return jsonify(cameras=cams)


@api.post("/streams")
@require_scope("user")
def save_streams():
    data = request.get_json(silent=True) or {}
    updated = {}
    for key in ("truck", "stone", "heap", "whole_mine"):
        val = str(data.get(key, "")).strip()
        if not val and key in ("truck", "stone"):
            return error(f"{key} camera RTSP URL is required", 400)
        try:
            updated[key] = net.url(key, val, True) if val else ""
        except ValueError as exc:
            return error(str(exc), 400)
    urls_path = Path(__file__).resolve().parent.parent / "URLs_and_IPs.txt"
    lines = urls_path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    in_cams = False
    seen = set()
    out = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            if in_cams:
                for k, v in updated.items():
                    if k not in seen:
                        out.append(f"{k} = {v}\n")
            in_cams = stripped.lower() == "[cameras]"
            out.append(line)
            continue
        if in_cams and "=" in line and not stripped.startswith(("#", ";")):
            key = line.split("=", 1)[0].strip()
            if key in updated:
                seen.add(key)
                out.append(f"{key} = {updated[key]}\n")
                continue
        out.append(line)
    urls_path.write_text("".join(out), encoding="utf-8")
    Thread(target=lambda: (sleep(0.35), os._exit(0)), daemon=True).start()
    return jsonify(saved=True, restarting=True, cameras=updated)


if __name__ == "__main__":
    main()
