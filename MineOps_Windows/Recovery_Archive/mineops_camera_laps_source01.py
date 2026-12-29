"""Three independent rectangular, multicolor load template detectors."""
import argparse, base64, json, os, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import cv2
import numpy as np
import requests

HERE=Path(__file__).resolve().parent
LEVELS=("1","2","3")

def write_json(path,data):
    tmp=path.with_suffix(path.suffix+".tmp")
    tmp.write_text(json.dumps(data,indent=2)+"\n")
    tmp.replace(path)

class Gate:
    def __init__(self,armed=True):
        self.armed=armed
        self.present=None
        self.clear=None
    def update(self,detected,now):
        if not detected:
            self.present=None
            if self.clear is None:self.clear=now
            if now-self.clear>=.4:self.armed=True
            return False
        self.clear=None
        if self.present is None:self.present=now
        if self.armed and now-self.present>=.15:
            self.armed=False
            return True
        return False

def validate_zone(z):
    roi=z.get("roi"); size=z.get("size"); sample=z.get("sample")
    if not isinstance(roi,list) or len(roi)!=4 or any(type(v)!=int for v in roi):
        raise ValueError("Draw the detection zone.")
    if not isinstance(size,list) or len(size)!=2 or any(type(v)!=int or v<1 for v in size):
        raise ValueError("Invalid image size.")
    x,y,w,h=roi
    if min(x,y)<0 or min(w,h)<8 or x+w>size[0] or y+h>size[1]:
        raise ValueError("Zone outside image or too small.")
    if not isinstance(sample,list) or len(sample)!=4 or any(type(v)!=int for v in sample):
        raise ValueError("Draw a rectangle around the visible load.")
    a,b,sw,sh=sample
    if min(a,b)<0 or min(sw,sh)<8 or a+sw>size[0] or b+sh>size[1] or sw>w or sh>h or a<x or b<y or a+sw>x+w or b+sh>y+h:
        raise ValueError("Load sample must fit inside the detection zone.")
    try:
        data=base64.b64decode(z["template"],validate=True)
        if len(data)>100000:raise ValueError("Sample too large.")
        image=cv2.imdecode(np.frombuffer(data,np.uint8),cv2.IMREAD_COLOR)
        if image is None or image.shape[0]>64 or image.shape[1]>64 or min(image.shape[:2])<8:
            raise ValueError("Invalid sample image.")
    except (KeyError,TypeError,ValueError,cv2.error) as e:
        raise ValueError("Invalid load sample.") from e
    lab=cv2.cvtColor(image,cv2.COLOR_BGR2LAB).astype(np.float32)
    if float(lab.std(axis=(0,1)).mean())<4:
        raise ValueError("Select a load rectangle with visible color variation.")
    threshold=z.get("threshold",18)
    if type(threshold) not in (int,float) or not 3<=threshold<=60:
        raise ValueError("Match tolerance must be 3–60.")
    return {"roi":roi,"size":size,"sample":sample,"template":z["template"],"threshold":threshold}

def load_template(z):
    data=np.frombuffer(base64.b64decode(z["template"]),np.uint8)
    img=cv2.imdecode(data,cv2.IMREAD_COLOR)
    return cv2.cvtColor(img,cv2.COLOR_BGR2LAB).astype(np.float32)

def match_zone(frame,z,template):
    if z["size"]!=[frame.shape[1],frame.shape[0]]:return False,None,None
    x,y,w,h=z["roi"]; _,_,sw,sh=z["sample"]
    # Work at reduced resolution while retaining spatial color arrangement.
    scale=min(1.,640/frame.shape[1])
    crop=frame[y:y+h,x:x+w]
    cw=max(1,round(w*scale));ch=max(1,round(h*scale))
    crop=cv2.resize(crop,(cw,ch),interpolation=cv2.INTER_AREA)
    lab=cv2.cvtColor(crop,cv2.COLOR_BGR2LAB).astype(np.float32)
    best=float("inf");box=None
    for factor in (.85,1.,1.15):
        tw=max(4,round(sw*scale*factor));th=max(4,round(sh*scale*factor))
        if tw>cw or th>ch:continue
        t=cv2.resize(template,(tw,th),interpolation=cv2.INTER_AREA)
        scores=cv2.matchTemplate(lab,t,cv2.TM_SQDIFF)
        val,_,loc,_=cv2.minMaxLoc(scores)
        rmse=(max(0.,val)/(tw*th*3))**.5
        if rmse<best:
            best=rmse
            box=[x+round(loc[0]/scale),y+round(loc[1]/scale),round(tw/scale),round(th/scale)]
    return best<=z["threshold"],box,(round(best,2) if best!=float("inf") else None)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--config",type=Path,default=HERE/"truck_load_zones.json")
    args=parser.parse_args()
    path=args.config.resolve()
    if path.name=="truck_laps.json":path=path.with_name("truck_load_zones.json")
    cfg=json.loads(path.read_text())
    zones=cfg.get("zones",{})
    for z in zones.values():
        if z:validate_zone(z)
    templates={k:load_template(z) for k,z in zones.items() if z}
    token=os.getenv("MINEOPS_DEVICE_TOKEN")
    if not token:raise SystemExit("Start using Start_MineOps.py; device token is missing.")
    counter_path=path.with_name("truck_zone_counters.json")
    saved=json.loads(counter_path.read_text()) if counter_path.exists() else {}
    counts={k:int(saved.get("counts",{}).get(k,0)) for k in LEVELS}
    gates={k:Gate(saved.get("armed",{}).get(k,True)) for k in LEVELS}
    url="http://127.0.0.1:5002/api/device/truck-laps"
    headers={"X-Device-Token":token}
    def sync(n,states=None):
        payload={"device_id":"ESP32_01","laps":n}
        if states is not None:
            at=datetime.now(timezone.utc).isoformat()
            payload["truck_states"]={k:{"state":states[k],"at":at} for k in LEVELS}
        r=requests.post(url,json=payload,headers=headers,timeout=(3,5))
        r.raise_for_status()
        return {str(row["level"]):row["count"] for row in r.json()["laps"] if str(row["level"]) in LEVELS}
    try:
        baseline=sync(dict.fromkeys(LEVELS,0))
    except requests.RequestException as e:
        raise SystemExit("Cannot synchronize with MineOps: "+str(e))
    for k in LEVELS:counts[k]=max(counts[k],baseline.get(k,0))
    lock=threading.Lock();stop=threading.Event()
    states=dict.fromkeys(LEVELS,"OFFLINE")
    shared={"cfg":cfg,"revision":0,"frame":None,"preview":None,"last":0,"states":states,"scores":{}}
    def persist():
        write_json(counter_path,{"counts":counts,"armed":{k:gates[k].armed for k in LEVELS}})
    def camera():
        cap=None;revision=0
        while not stop.is_set():
            try:
                if cap is None:
                    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"]="rtsp_transport;tcp"
                    cap=cv2.VideoCapture(cfg["rtsp"],cv2.CAP_FFMPEG,[cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,5000,cv2.CAP_PROP_READ_TIMEOUT_MSEC,3000])
                    if not cap.isOpened():raise RuntimeError("Cannot open RTSP")
                ok,frame=cap.read()
                if not ok:raise RuntimeError("Camera read failed")
                now=time.monotonic()
                with lock:
                    current=shared["cfg"]; tmpls=templates.copy()
                    rev=shared["revision"]
                    if rev!=revision:
                        for g in gates.values():g.present=None;g.clear=None
                        revision=rev
                    preview=frame.copy(); newstates={};scores={};changed=False
                    for k in LEVELS:
                        z=current["zones"].get(k)
                        if not z or k not in tmpls or z["size"]!=[frame.shape[1],frame.shape[0]]:
                            newstates[k]="SETUP REQUIRED";continue
                        detected,box,score=match_zone(frame,z,tmpls[k])
                        newstates[k]="LOAD DETECTED" if detected else "UNDETECTED"
                        scores[k]=score
                        was=gates[k].armed
                        if gates[k].update(detected,now):
                            counts[k]+=1
                            print("Level",k,"load detected; count",counts[k],flush=True)
                        changed|=was!=gates[k].armed
                        x,y,w,h=z["roi"]
                        color=(50,220,80) if detected else (0,180,255)
                        cv2.rectangle(preview,(x,y),(x+w,y+h),color,2)
                        if detected and box:
                            a,b,c,d=box;cv2.rectangle(preview,(a,b),(a+c,b+d),color,2)
                        label = {"LOAD DETECTED":"Load truck","LOAD TRUCK":"Load truck","LOADED":"Load truck","EMPTY TRUCK":"Empty truck","EMPTY":"Empty truck"}.get(newstates[k],"")
                        if label: cv2.putText(preview,"L"+k+" "+label+" "+str(counts[k]),(x,max(16,y-5)),cv2.FONT_HERSHEY_SIMPLEX,.5,color,1)
                    if changed:persist()
                    states.update(newstates)
                    shared.update(frame=frame,preview=preview,last=now,scores=scores)
            except (RuntimeError,cv2.error,ValueError,OSError,KeyError) as e:
                if cap is not None:cap.release()
                cap=None
                with lock:
                    shared.update(frame=None,preview=None,last=0)
                    for k in LEVELS:
                        states[k]="OFFLINE";gates[k].present=None;gates[k].clear=None
                print("Camera:",e,flush=True);stop.wait(1)
        if cap is not None:cap.release()
    def upload():
        while not stop.is_set():
            with lock:
                n=counts.copy()
                st=states.copy() if time.monotonic()-shared["last"]<4 else dict.fromkeys(LEVELS,"OFFLINE")
            try:
                server=sync(n,st)
                with lock:
                    changed=False
                    for k in LEVELS:
                        if server.get(k,0)>counts[k]:
                            counts[k]=server[k];changed=True
                    if changed:persist()
            except requests.RequestException as e:print("Count upload:",e,flush=True)
            stop.wait(1)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def send(self,code,body,ctype="application/json"):
            if not isinstance(body,bytes):body=json.dumps(body).encode()
            self.send_response(code);self.send_header("Content-Type",ctype)
            self.send_header("Cache-Control","no-store");self.send_header("Content-Length",str(len(body)));self.end_headers()
            try:self.wfile.write(body)
            except (BrokenPipeError,ConnectionResetError):pass
        def do_GET(self):
            route=urlsplit(self.path).path
            if route in ("/","/calibrate"):
                return self.send(200,(HERE/"truck_load_editor.html").read_bytes(),"text/html; charset=utf-8")
            if route=="/shared-config":
                if self.client_address[0]!="127.0.0.1":return self.send(403,{"error":"Local access required"})
                with lock:c=shared["cfg"]
                return self.send(200,c)
            if route=="/status":
                with lock:
                    fresh=time.monotonic()-shared["last"]<4
                    data={"levels":{k:{"state":states[k] if fresh else "OFFLINE","count":counts[k],"score":shared["scores"].get(k)} for k in LEVELS}}
                return self.send(200,data)
            if route in ("/raw.jpg","/frame.jpg"):
                with lock:
                    frame=shared["frame" if route=="/raw.jpg" else "preview"]
                    fresh=time.monotonic()-shared["last"]<4
                if frame is None or not fresh:return self.send(503,{"error":"Camera unavailable"})
                ok,jpg=cv2.imencode(".jpg",frame)
                return self.send(200,jpg.tobytes(),"image/jpeg") if ok else self.send(500,{"error":"Encoding failed"})
            return self.send(404,{"error":"Not found"})
        def do_POST(self):
            if self.path!="/shared-config" or self.client_address[0]!="127.0.0.1" or self.headers.get("Origin") not in ("http://127.0.0.1:5505","http://localhost:5505"):
                return self.send(403,{"error":"Use the local editor."})
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=150000:raise ValueError("Invalid request size.")
                data=json.loads(self.rfile.read(n));k=data.get("level")
                if k not in LEVELS:raise ValueError("Invalid level.")
                z=validate_zone(data["zone"]);t=load_template(z)
                with lock:
                    new={**shared["cfg"],"zones":{**shared["cfg"]["zones"],k:z}}
                    write_json(path,new);shared["cfg"]=new;templates[k]=t;shared["revision"]+=1
                return self.send(200,{"saved":True})
            except (ValueError,KeyError,TypeError,OSError,cv2.error) as e:
                return self.send(400,{"error":str(e)})
    server=ThreadingHTTPServer(("0.0.0.0",5505),Handler)
    threading.Thread(target=camera,daemon=True).start()
    threading.Thread(target=upload,daemon=True).start()
    print("Three-zone load detection: http://127.0.0.1:5505/",flush=True)
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:stop.set();server.server_close()

if __name__=="__main__":main()
