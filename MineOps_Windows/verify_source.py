#!/usr/bin/env python3
"""Offline source integrity and consistency checks. Does not contact hardware."""
import json
from pathlib import Path
import re
import mineops_urls as net

root = Path(__file__).resolve().parent
required = [
    "MineOps/mine.py", "MineOps/mineops_data/credentials.json",
    "MineOps-Camera-Laps/mineops_camera_laps.py", "MineOps-Camera-Laps/truck_laps.json",
    "MineOps-Stone/detect_rtsp.py", "MineOps-Stone/dashboard.html",
    "MineOps-Stone/darknet_model.py", "MineOps-Stone/detection_core.py",
    "MineOps-Stone/stone-yolov4-tiny.weights", "MineOps-Stone/stone-yolov4-tiny.cfg",
    "MineOps-Stone/obj.names", "ESP32/mineops_fresh_esp32/mineops_fresh_esp32.ino",
    "requirements.txt", "recovery_settings.json",
]
for name in required:
    if not (root / name).is_file():
        raise SystemExit("Missing: " + name)
for path in root.rglob("*.py"):
    if not any(part in (".venv", "__pycache__", "logs") for part in path.relative_to(root).parts):
        compile(path.read_bytes(), str(path), "exec")
for path in root.rglob("*.json"):
    if not any(part in (".venv", "__pycache__", "logs") for part in path.relative_to(root).parts):
        json.loads(path.read_text(encoding="utf-8"))
creds = json.loads((root / "MineOps/mineops_data/credentials.json").read_text())
sketch = (root / "ESP32/mineops_fresh_esp32/mineops_fresh_esp32.ino").read_text()
m = re.search(r'DEVICE_TOKEN\[\]\s*=\s*"([^"]+)"', sketch)
if not m or m.group(1) != creds["device_token"]:
    raise SystemExit("ESP32 and backend device tokens do not match.")
cfg = json.loads((root / "MineOps-Camera-Laps/truck_laps.json").read_text())
net.truck_config(cfg)
for level in ("1", "2", "3"):
    spec = cfg["levels"][level]
    if not all(k in spec for k in ("roi", "size", "rtsp")):
        raise SystemExit("Incomplete truck config at level " + level)
print("Source files, Python syntax, JSON and ESP32 token consistency: OK")
print("Hardware, camera connectivity and Arduino compilation require on-site testing.")
