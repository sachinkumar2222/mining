#!/usr/bin/env python3
"""Start the recovered MineOps services on Windows."""
import mineops_urls as net
import argparse
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parent
VENV = ROOT / ".venv"
PY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
DATA = ROOT / "MineOps" / "mineops_data"
STONE = ROOT / "MineOps-Stone"
LAPS = ROOT / "MineOps-Camera-Laps"
LOGS = ROOT / "logs"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check source files without installing or starting services")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-venv", action="store_true", help="Use the current Python interpreter instead of creating .venv")
    args = parser.parse_args()
    if args.check:
        return subprocess.call([sys.executable, str(ROOT / "verify_source.py")])

    use_system_python = args.no_venv or os.environ.get("MINEOPS_NO_VENV") == "1"
    py_exec = Path(sys.executable) if use_system_python else PY
    if not use_system_python:
        if not PY.exists():
            print("Creating Python environment...", flush=True)
            subprocess.run([sys.executable, "-m", "venv", str(VENV)], check=True)
            subprocess.run([str(PY), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], check=True)
        if Path(sys.prefix).resolve() != VENV.resolve():
            return subprocess.call([str(PY), str(Path(__file__).resolve()), *sys.argv[1:]])

    # Fail clearly if a previous setup was interrupted.
    import importlib.util
    missing = [n for n in ("flask", "flask_sqlalchemy", "waitress", "requests", "cv2", "numpy")
               if importlib.util.find_spec(n) is None]
    if os.name == "nt" and importlib.util.find_spec("tzdata") is None:
        missing.append("tzdata")
    if missing:
        subprocess.run([str(py_exec), "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], check=True)

    for port in net.ports:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(f"Port {port} is in use. Stop the previous MineOps instance first.")

    net.apply()
    credentials = json.loads((DATA / "credentials.json").read_text())
    if os.name != "nt":
        os.chmod(DATA, 0o700)
        os.chmod(DATA / "credentials.json", 0o600)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["MINEOPS_DEVICE_TOKEN"] = credentials["device_token"]
    env["MINEOPS_STONE_DEVICE_TOKEN"] = credentials["device_token"]
    settings = json.loads((ROOT / "recovery_settings.json").read_text())
    LOGS.mkdir(exist_ok=True)
    kids, files = [], []

    def start(name, command, cwd):
        f = (LOGS / (name + ".log")).open("ab", buffering=0)
        files.append(f)
        proc = subprocess.Popen([str(py_exec), *map(str, command)], cwd=cwd, env=env,
                                stdout=f, stderr=subprocess.STDOUT)
        kids.append((name, proc))
        return proc

    def _handle_sigterm(_signum, _frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        backend = start("backend", [ROOT / "MineOps/mine.py", "--host", "0.0.0.0",
                                    "--port", net.web_port, "--data-dir", DATA], ROOT / "MineOps")
        for _ in range(120):
            if backend.poll() is not None:
                raise SystemExit("Backend exited. See logs/backend.log")
            try:
                with urllib.request.urlopen(net.web+"/api/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                pass
            time.sleep(.5)
        else:
            raise SystemExit("Backend health check timed out. See logs/backend.log")

        stone = [STONE / "detect_rtsp.py", "--rtsp",
                 net.cams["stone"],
                 "--transport", "tcp", "--roi-file", STONE / "roi.json",
                 "--port", net.stone_port, "--headless"]
        if settings.get("stone_mode", "white-belt") == "white-belt":
            stone.append("--white-belt")
        elif settings["stone_mode"] != "yolo":
            raise SystemExit("stone_mode must be white-belt or yolo.")
        if net.start_stone: start("stone", stone, STONE)
        if net.start_truck: start("truck-laps", [LAPS / "mineops_camera_laps.py", "--config",
                            LAPS / "truck_laps.json"], LAPS)
        print("Logs: logs/  Ctrl+C stops all local services.", flush=True)
        if not args.no_browser:
            webbrowser.open(net.web+"/")
        while True:
            for name, proc in kids:
                if proc.poll() is not None:
                    raise SystemExit(f"{name} exited. See logs/{name}.log")
            time.sleep(1)
    except KeyboardInterrupt:
        print("Stopping MineOps...", flush=True)
    finally:
        for _, proc in reversed(kids):
            if proc.poll() is None:
                proc.terminate()
        for _, proc in reversed(kids):
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for f in files:
            f.close()


if __name__ == "__main__":
    raise SystemExit(main())
