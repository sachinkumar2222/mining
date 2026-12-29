# MineOps for Windows

## Setup

1. Install 64-bit Python 3.12 for Windows with the Python launcher (py).
2. Extract the entire ZIP to a writable folder, such as Documents\MineOps_Windows.
3. Edit URLs_and_IPs.txt with Notepad. Save as UTF-8. Restart after editing.
   The four camera fields accept full RTSP paths. The truck entry overrides
   all three levels in memory without changing zones or saved counters.
   Verify alignment if the camera has moved. Existing JSON camera fields
   are legacy snapshots. Leave these and Recovery_Archive alone.
   View_Cameras.bat opens one feed at a time after first setup. Q returns
   to the menu. Heap and whole_mine are viewer feeds only.
   Use 127.0.0.1 and different ports for local detectors. A non-loopback
   URL connects the dashboard to an already running detector. Configure
   that remote detector's own camera on its host.
4. Double-click Start_MineOps.bat. The first run creates .venv and installs
   packages from the internet. Keep the console open while using MineOps.
5. Press Ctrl+C to stop.

PowerShell alternative, from the extracted folder:
    py -3.12 Start_MineOps.py --check
    py -3.12 Start_MineOps.py

Or use:
    .\Start_MineOps.ps1 -Check
    .\Start_MineOps.ps1

If PowerShell blocks scripts, the .bat or direct Python commands work without
changing the execution policy.

## Default pages (the launcher prints your configured URLs)

MineOps: http://127.0.0.1:5002/
StoneWatch: http://127.0.0.1:8080/
Truck detector: http://127.0.0.1:5505/

Allow the Python process on your private network if Windows Firewall prompts
and your ESP32 must reach the backend. Set pc_ip to the Windows LAN IPv4 address
from ipconfig. For a different ESP32 server set api_base including /api.
Run Apply_URLs.bat before building, then reopen and upload
ESP32/mineops_fresh_esp32/mineops_fresh_esp32.ino with the generated
mineops_urls.h beside it. Changing the text file cannot change flashed
firmware. Camera and detector changes alone need no ESP32 upload.
Check Wi-Fi credentials and motor
pin wiring before powering equipment.

## Recovery limitations and privacy

This bundle reconstructs source from available snapshots. The failed laptop's
latest unsaved changes, database history and evidence images were not recovered.
The ZIP includes saved credentials and Wi-Fi settings. Keep it private.
The device token in the bundled sketch matches the saved backend credentials.
Change credentials if the lost laptop may be accessible to others.

The stone launcher defaults to white-belt mode. Set "stone_mode" to "yolo"
in recovery_settings.json to use the included Darknet weights and configuration.
Logs are in the logs folder. The source checks passed on Linux. Windows runtime,
Arduino compilation and real camera/motor operation still need on-site testing.
