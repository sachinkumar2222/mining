import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mineops_urls as net
net.apply()
print("Truck camera is controlled by URLs_and_IPs.txt. Restart MineOps.")
