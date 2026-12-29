#!/usr/bin/env python3
"""Browser calibration for the MineOps truck detector. Place beside mineops_camera_laps.py."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mineops_urls as net
import argparse
import base64
import json
import shutil
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np
from mineops_camera_laps import bed_feature, capture_frame

HTML = r"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>MineOps truck calibration</title>
<style>
body{font:15px system-ui;background:#eef4fa;color:#17324d;margin:20px}
main{max-width:1500px;margin:auto}button,select{font:inherit;padding:9px 14px;margin:4px;border:1px solid #9ab0c5;border-radius:8px;background:white;color:#17324d}
button{cursor:pointer}button:disabled{opacity:.5;cursor:default}.views{display:grid;grid-template-columns:1fr 1fr;gap:12px}
canvas{width:100%;height:auto;background:#263746;border-radius:8px;touch-action:none}
#empty{cursor:crosshair}#msg{padding:12px;background:white;border-radius:8px;white-space:pre-wrap}
@media(max-width:850px){.views{grid-template-columns:1fr}}
</style><main><h1>Truck calibration</h1>
<p>Stop MineOps first. Choose a level, position an empty truck at its crossing, then capture it.
Drag tightly over the bed interior. Put a loaded truck in the same position and capture it.
For Dump, also draw a small box around the cab.</p>
<label>Zone <select id="level"><option value="1">Level 1</option><option value="2">Level 2</option>
<option value="3">Level 3</option><option value="dump">Dump zone</option></select></label>
<button id="capE">1. Capture empty</button>
<label>Draw <select id="kind"><option value="bed">Bed interior</option><option value="cab">Cab (dump only)</option></select></label>
<button id="capL">2. Capture loaded</button><button id="save">3. Save zone</button>
<p id="msg">Ready. Capture the empty truck first.</p>
<div class="views"><section><h3>Empty — draw here</h3><canvas id="empty" width="1280" height="720"></canvas></section>
<section><h3>Loaded</h3><canvas id="loaded" width="1280" height="720"></canvas></section></div></main>
<script>
const $=id=>document.getElementById(id), e=$("empty"), l=$("loaded");
let images={empty:null,loaded:null}, boxes={}, start=null, busy=false;
function message(s){$("msg").textContent=s;}
function draw(){
  for(const [name,c] of [["empty",e],["loaded",l]]){
    const ctx=c.getContext("2d"), im=images[name];ctx.clearRect(0,0,c.width,c.height);
    if(im)ctx.drawImage(im,0,0);
    for(const [key,b] of Object.entries(boxes)){
      ctx.strokeStyle=key==="bed"?"#00ff75":"#00cfff";ctx.lineWidth=3;
      ctx.strokeRect(...b);ctx.fillStyle=ctx.strokeStyle;ctx.font="bold 18px sans-serif";
      ctx.fillText(key,b[0],Math.max(20,b[1]-5));
    }
  }
}
function point(ev){let r=e.getBoundingClientRect();return [
  Math.max(0,Math.min(e.width-1,Math.round((ev.clientX-r.left)*e.width/r.width))),
  Math.max(0,Math.min(e.height-1,Math.round((ev.clientY-r.top)*e.height/r.height)))];}
e.onpointerdown=ev=>{if(!images.empty)return;start=point(ev);e.setPointerCapture(ev.pointerId);};
e.onpointermove=ev=>{if(!start)return;let p=point(ev);
  boxes[$("kind").value]=[Math.min(start[0],p[0]),Math.min(start[1],p[1]),Math.abs(p[0]-start[0]),Math.abs(p[1]-start[1])];draw();};
e.onpointerup=()=>{start=null;};e.onpointercancel=()=>{start=null;};
function reset(){images={empty:null,loaded:null};boxes={};start=null;draw();
  if($("level").value!=="dump")$("kind").value="bed";message("Capture the empty truck first.");}
$("level").onchange=reset;
async function post(path,data){
  const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)});
  const v=await r.json();if(!r.ok)throw Error(v.error||r.status);return v;
}
async function capture(kind){
  if(busy)return;
  if(kind==="loaded"&&(!images.empty||!boxes.bed)){message("Capture empty and draw the bed first.");return;}
  busy=true;message("Reading RTSP camera...");
  try{
    let v=await post("/capture",{kind});
    let im=new Image();im.src="data:image/jpeg;base64,"+v.jpeg;await im.decode();
    if(kind==="empty"){images.loaded=null;boxes={};}
    images[kind]=im;e.width=l.width=im.width;e.height=l.height=im.height;draw();
    message(kind==="empty"?"Draw the bed interior on the left image. For Dump also draw the cab.":"Compare both pictures, then save. Capture again if the truck moved.");
  }catch(err){message(err.message);}finally{busy=false;}
}
$("capE").onclick=()=>capture("empty");$("capL").onclick=()=>capture("loaded");
$("save").onclick=async()=>{
  if(busy)return;
  if(!images.empty||!images.loaded||!boxes.bed||($("level").value==="dump"&&!boxes.cab)){
    message("Capture both images and draw the required boxes first.");return;}
  busy=true;
  try{let v=await post("/save",{level:$("level").value,boxes});
    message("Saved. Sample distance "+v.distance.toFixed(3)+". Choose the next zone.");
  }catch(err){message(err.message);}finally{busy=false;}
};
reset();
</script>"""

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rtsp", default=net.cams['truck'])
    parser.add_argument("--port", type=int, default=net.cal_port)
    args = parser.parse_args()
    path = Path(__file__).resolve().with_name("truck_laps.json")
    if not path.is_file():
        raise SystemExit("Place this script in MineOps-Camera-Laps beside truck_laps.json.")
    frames = {}
    lock = threading.Lock()
    def save(data):
        level, boxes = data.get("level"), data.get("boxes", {})
        if level not in ("1", "2", "3", "dump") or not all(k in frames for k in ("empty", "loaded")):
            raise ValueError("Capture both images and choose a zone.")
        empty, loaded = frames["empty"], frames["loaded"]
        if empty.shape[:2] != loaded.shape[:2]:
            raise ValueError("Camera resolution changed. Capture both again.")
        def box(name):
            b = boxes.get(name)
            if not isinstance(b, list) or len(b) != 4 or any(type(v) is not int for v in b):
                raise ValueError("Draw a valid " + name + " box.")
            x,y,w,h = b
            if min(w,h) < 4 or min(x,y) < 0 or x+w > empty.shape[1] or y+h > empty.shape[0]:
                raise ValueError("Invalid " + name + " box.")
            return b
        roi = box("bed")
        ef, lf = bed_feature(empty, roi), bed_feature(loaded, roi)
        distance = float(cv2.compareHist(ef, lf, cv2.HISTCMP_BHATTACHARYYA))
        if distance < .12:
            raise ValueError(f"Samples too similar ({distance:.3f}). Check that the bed is visibly loaded in the right image, then redraw or recapture.")
        spec = {"roi": roi, "size": [empty.shape[1], empty.shape[0]], "empty": ef.tolist(),
                "loaded": lf.tolist(), "margin": .08, "max_distance": .65}
        cfg = net.truck_config(json.loads(path.read_text()))
        changed = cfg.get("rtsp") != args.rtsp or any(
            v.get("rtsp") != args.rtsp for v in cfg["levels"].values())
        if changed:
            for v in cfg["levels"].values():
                v.pop("bed", None)
            cfg["dump_zone"] = {"enabled": False}
        cfg["rtsp"] = args.rtsp
        for v in cfg["levels"].values():
            v["rtsp"] = args.rtsp
        if level == "dump":
            cab = box("cab")
            x,y,w,h = cab
            hsv = cv2.cvtColor(empty[y:y+h,x:x+w], cv2.COLOR_BGR2HSV)
            hues = hsv[:,:,0][(hsv[:,:,1] >= 80) & (hsv[:,:,2] >= 60)]
            if not len(hues):
                raise ValueError("Select a brightly colored cab patch.")
            marker = {"roi": cab, "size": spec["size"],
                      "hue": int(np.bincount(hues, minlength=180).argmax()),
                      "hue_tolerance": 12, "min_saturation": 80, "min_value": 60,
                      "min_area": max(5, int(w*h*.2))}
            cfg["dump_zone"] = {"enabled": True, "marker": marker, "bed": spec}
        else:
            target = cfg["levels"][level]
            if target.get("size") != spec["size"]:
                raise ValueError("Crossing resolution differs. Run --calibrate for crossing boxes first.")
            target["bed"] = spec
        backup = path.with_suffix(".json.before-browser-calibration")
        if not backup.exists():
            shutil.copy2(path, backup)
        temp = path.with_suffix(".json.tmp")
        temp.write_text(json.dumps(cfg, indent=2) + "\n")
        temp.replace(path)
        return {"distance": distance}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def reply(self, code, data, content_type="application/json"):
            if not isinstance(data, bytes):
                data = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if self.path == "/":
                self.reply(200, HTML.encode(), "text/html; charset=utf-8")
            else:
                self.reply(404, {"error": "Not found"})
        def do_POST(self):
            origin = self.headers.get("Origin")
            if origin and origin != f"http://127.0.0.1:{args.port}" and origin != f"http://localhost:{args.port}":
                self.reply(403, {"error": "Invalid origin"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096:
                    raise ValueError("Invalid request size")
                data = json.loads(self.rfile.read(length))
                with lock:
                    if self.path == "/capture":
                        frame = capture_frame(args.rtsp)
                        # Discard previous buffered frames by opening a fresh stream per capture.
                        ok, jpeg = cv2.imencode(".jpg", frame)
                        if not ok:
                            raise ValueError("Could not encode camera image.")
                        if data.get("kind") == "empty":
                            frames.clear()
                            frames["empty"] = frame
                        elif data.get("kind") == "loaded" and "empty" in frames:
                            frames["loaded"] = frame
                        else:
                            raise ValueError("Capture empty first.")
                        result = {"jpeg": base64.b64encode(jpeg).decode()}
                    elif self.path == "/save":
                        result = save(data)
                    else:
                        self.reply(404, {"error": "Not found"})
                        return
                self.reply(200, result)
            except (ValueError, RuntimeError, KeyError, cv2.error, OSError) as exc:
                self.reply(400, {"error": str(exc)})

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print("Open " + url + " in your browser. Press Ctrl+C when finished.", flush=True)
    try:
        webbrowser.open(url)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

if __name__ == "__main__":
    main()
