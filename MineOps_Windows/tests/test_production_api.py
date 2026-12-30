"""Production/overview API smoke test with simulated telemetry and a temp database.
Run inside the MineOps virtual environment. Does not contact hardware or send commands.
"""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HAS_DEPS = all(importlib.util.find_spec(n) for n in ("flask","flask_sqlalchemy","sqlalchemy","requests"))

@unittest.skipUnless(HAS_DEPS, "Run in the MineOps virtual environment for the Flask API check")
class ProductionApi(unittest.TestCase):
    def test_overview_and_production(self):
        sys.path.insert(0,str(ROOT/"MineOps"))
        import mine as m
        with tempfile.TemporaryDirectory() as tmp:
            app=m.create_app({"TESTING":True, "THINGSBOARD_URL":"", "THINGSBOARD_DEVICE_TOKEN":"", "TONNES_PER_LAP":25}, data_dir=Path(tmp))
            c=app.test_client()
            response=c.post("/api/auth/login",json={"username":"admin","password":app.config["ADMIN_PASSWORD"]})
            self.assertEqual(response.status_code,200)
            auth={"Authorization":"Bearer "+response.json["access_token"]}
            dev={"X-Device-Token":app.config["DEVICE_TOKENS"]["ESP32_01"]}
            # Old zero target is migrated on read without destroying saved preferences.
            cfg=c.get("/api/production/config",headers=auth).json["config"]
            self.assertGreater(cfg["extractor_target_rotations"],0)
            bad=dict(cfg,extractor_target_rotations=0)
            self.assertEqual(c.put("/api/production/config",headers=auth,json=bad).status_code,400)
            good=dict(cfg,extractor_target_rotations=100,heap_target_percent=100)
            self.assertEqual(c.put("/api/production/config",headers=auth,json=good).status_code,200)
            telemetry={"device_id":"ESP32_01","sequence":1,"firmware":"offline-smoke-test",
                "timestamp":m.now_ist(),"readings":[
                {"sensor_id":"MOTOR_02","equipment":"stacker","values":{"commanded_on":True,"pwm_percent":20}},
                {"sensor_id":"HEAP_HEIGHT_01","equipment":"heap","values":{"height_cm":19,"height_valid":True}}]}
            accepted=c.post("/api/device/telemetry",headers=dev,json=telemetry)
            self.assertEqual(accepted.status_code,201,accepted.get_data(as_text=True))
            app.extensions["live_telemetry"].archive_queue.join()
            with app.app_context():
                row=m.db.session.get(m.ProductionSignalDay,m.today_ist())
                self.assertIsNotNone(row,"Telemetry was not archived")
                row.rotations=50
                m.db.session.commit()
            posted=c.post("/api/device/truck-laps",headers=dev,json={"device_id":"ESP32_01","laps":{"1":20,"2":0,"3":0}})
            self.assertEqual(posted.status_code,200,posted.get_data(as_text=True))
            p=c.get("/api/production",headers=auth)
            d=c.get("/api/dashboard",headers=auth)
            h=c.get("/api/heap/reading",headers=auth)
            self.assertEqual((p.status_code,d.status_code,h.status_code),(200,200,200))
            for s in (p.json["signals"],d.json["production"]["signals"]):
                self.assertEqual((s["lap_score"],s["extractor_score"],s["heap_score"]),(50,50,50))
                self.assertEqual((s["performance_percent"],s["performance_scope"],s["components_available"]),(50,"complete",3))
                self.assertEqual(s["rpm"],20)
            self.assertEqual(h.json["sensor"]["values"]["heap_percent"],50)

if __name__=="__main__":
    unittest.main(verbosity=2)
