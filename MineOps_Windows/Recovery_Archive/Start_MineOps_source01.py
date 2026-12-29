#!/usr/bin/env python3
import importlib.util,json,os,socket,sqlite3,subprocess,sys,time,urllib.request,webbrowser
from pathlib import Path
ROOT=Path(__file__).resolve().parent; VENV=ROOT/'.venv'; PY=VENV/'bin/python'; DATA=ROOT/'MineOps/mineops_data'; LOGS=ROOT/'logs'; RB=ROOT/'ROLLBACK_POINT'
BACK=ROOT/'MineOps/mine.py'; STONE=ROOT/'MineOps-Stone'; LAPS=ROOT/'MineOps-Camera-Laps'
def bootstrap():
 if not PY.exists():
  try: subprocess.run([sys.executable,'-m','venv',str(VENV)],check=True)
  except subprocess.CalledProcessError: raise SystemExit('Missing Ubuntu venv support. Run: sudo apt install python3-venv')
 if any(importlib.util.find_spec(x) is None for x in ('flask_sqlalchemy','waitress','requests','cv2','numpy')):
  print('Installing packages (first start only)…',flush=True); subprocess.run([str(PY),'-m','pip','install','-r',str(ROOT/'requirements.txt')],check=True)
 if sys.prefix!=str(VENV): os.execv(str(PY),[str(PY),str(Path(__file__).resolve()),*sys.argv[1:]])
def busy(p):
 with socket.socket() as s: s.settimeout(.2); return s.connect_ex(('127.0.0.1',p))==0
def copy_db(src,dst):
 with sqlite3.connect(src.resolve().as_uri()+'?mode=ro',uri=True,timeout=5) as a:
  check=a.execute('PRAGMA quick_check').fetchone()
  if not check or check[0]!='ok': raise ValueError('SQLite integrity check failed')
  dst.parent.mkdir(parents=True,exist_ok=True)
  with sqlite3.connect(dst) as b: a.backup(b)
def migrate():
 DATA.mkdir(parents=True,exist_ok=True); os.chmod(DATA,0o700); creds=DATA/'credentials.json'
 if not creds.exists(): raise SystemExit('Missing MineOps credentials file.')
 token=json.loads(creds.read_text())['device_token']; os.chmod(creds,0o600); dest=DATA/'mineops.sqlite3'
 if dest.exists() and dest.stat().st_size: return
 h=Path.home(); dirs=[h/'Downloads/MineOps-Clean-Install/MineOps/mineops_data',h/'Desktop/update finalised mine/MineOps-Clean-Install/MineOps/mineops_data',h/'Documents/MineOps-Clean-Install/MineOps/mineops_data',h/'Downloads/MineOps_Final/MineOps/mineops_data',h/'Downloads/MineOps-Clean-Install/MineOps/mineops_data']
 if os.getenv('MINEOPS_PREVIOUS_DATA_DIR'): dirs.insert(0,Path(os.environ['MINEOPS_PREVIOUS_DATA_DIR']).expanduser())
 for d in dirs:
  try:
   if not (d/'mineops.sqlite3').is_file() or json.loads((d/'credentials.json').read_text())['device_token']!=token: continue
   copy_db(d/'mineops.sqlite3',dest); copy_db(dest,RB/'mineops.sqlite3.before-first-start'); print('Imported old database and saved a rollback copy.',flush=True); return
  except Exception as e: print('Skipped old database at',d,':',e,flush=True)
 print('No matching healthy database found; a new database will be created. The supplied ZIP database was truncated.',flush=True)
def healthy():
 try:
  with urllib.request.urlopen('http://127.0.0.1:5002/api/health',timeout=1) as r:return r.status==200
 except Exception:return False
def main():
 bootstrap()
 for f in (BACK,LAPS/'mineops_camera_laps.py',LAPS/'truck_laps.json',STONE/'detect_rtsp.py',STONE/'stone-yolov4-tiny.weights',ROOT/'ESP32/mineops_fresh_esp32.ino'):
  if not f.is_file():raise SystemExit('Required file missing: '+str(f.relative_to(ROOT)))
 occupied=[p for p in (5002,8080) if busy(p)]
 if occupied:raise SystemExit('Port(s) '+', '.join(map(str,occupied))+' already in use. Stop the older MineOps/camera process first; this launcher will not kill an unknown process.')
 migrate(); LOGS.mkdir(exist_ok=True); files=[(LOGS/n).open('ab',buffering=0) for n in ('backend.log','stone.log','truck-laps.log')]; kids=[]
 try:
  subprocess.run([str(PY),str(BACK),'--show-credentials','--data-dir',str(DATA)],check=True)
  b=subprocess.Popen([str(PY),str(BACK),'--host','0.0.0.0','--port','5002','--data-dir',str(DATA)],cwd=ROOT/'MineOps',stdout=files[0],stderr=subprocess.STDOUT); kids.append(b)
  for _ in range(60):
   if b.poll() is not None:raise SystemExit('Backend exited; inspect logs/backend.log')
   if healthy():break
   time.sleep(.5)
  else:raise SystemExit('Backend did not become healthy; inspect logs/backend.log')
  token=json.loads((DATA/'credentials.json').read_text())['device_token']; env=os.environ.copy();env['MINEOPS_DEVICE_TOKEN']=token;env['MINEOPS_STONE_DEVICE_TOKEN']=token
  s=subprocess.Popen([str(PY),str(STONE/'detect_rtsp.py'),'--white-belt','--rtsp',os.getenv('MINEOPS_STONE_RTSP','rtsp://10.10.10.210:554'),'--transport','tcp','--roi-file',str(STONE/'roi.json'),'--port','8080','--headless'],cwd=STONE,env=env,stdout=files[1],stderr=subprocess.STDOUT);kids.append(s);time.sleep(.5)
  if s.poll() is not None:raise SystemExit('Stone detector exited; see logs/stone.log and verify camera RTSP.')
  l=subprocess.Popen([str(PY),str(LAPS/'mineops_camera_laps.py'),'--config',str(LAPS/'truck_laps.json')],cwd=LAPS,env=env,stdout=files[2],stderr=subprocess.STDOUT);kids.append(l);time.sleep(.5)
  if l.poll() is not None:raise SystemExit('Truck lap detector exited; see logs/truck-laps.log and verify its config/camera.')
  print('MineOps: http://127.0.0.1:5002/\nStoneWatch: http://127.0.0.1:8080/\nLogs: logs/\nPress Ctrl+C here to stop all services.',flush=True)
  try:webbrowser.open('http://127.0.0.1:5002/')
  except Exception:pass
  while True:
   for name,p in zip(('backend','stone detector','truck lap detector'),kids):
    if p.poll() is not None:raise SystemExit(name+' stopped; inspect logs/')
   time.sleep(1)
 except KeyboardInterrupt:print('Stopping MineOps…',flush=True)
 finally:
  for p in reversed(kids):
   if p.poll() is None:p.terminate()
  for p in reversed(kids):
   try:p.wait(timeout=8)
   except subprocess.TimeoutExpired:p.kill();p.wait()
  for f in files:f.close()
if __name__=='__main__':main()
