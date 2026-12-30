"""Offline regression tests of the real MineOps calculation functions.

No Flask, hardware, authentication credentials or production database needed.
Uses an in-memory DB double, not a live Flask integration test.
Run: python3 MineOps_Windows/tests/test_production_score.py
"""
import ast
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

FILE = Path(__file__).resolve().parents[1] / "MineOps" / "mine.py"
IST = ZoneInfo("Asia/Kolkata")
class Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)
class Setting(Row): pass
class ProductionSignalDay(Row):
    def __init__(self, **kw):
        super().__init__(last_at=None, last_rpm=None, rpm_source=None, heap_percent=None, **kw)
class ProductionTarget(Row): pass
class DailyLapProduction(Row): pass
class Event(Row): pass

class Session:
    def __init__(self):
        self.rows = {}
    def get(self, cls, key):
        return self.rows.get((cls, key))
    def add(self, row):
        key = getattr(row, "production_date", getattr(row, "key", None))
        self.rows[type(row),key] = row

names = {"today_ist", "_parse_datetime", "_is_heap_height_sample", "_sample_is_fresh",
         "_heap_height_sample", "_latest_heap_height_reading", "heap_level", "heap_notice",
         "_reading_payload", "production_config", "_extractor_sample", "_extractor_rpm",
         "record_production_signals", "_production_summary"}
tree = ast.parse(FILE.read_text())
nodes = [n for n in tree.body if
         isinstance(n, ast.FunctionDef) and n.name in names or
         isinstance(n, ast.Assign) and any(isinstance(t,ast.Name) and t.id == "PRODUCTION_DEFAULTS" for t in n.targets)]
assert {n.name for n in nodes if isinstance(n,ast.FunctionDef)} == names
g = dict(globals())
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(FILE), "exec"),g)
class Tests(unittest.TestCase):
    def setUp(self):
        self.db=Session()
        self.cache=[]
        self.limits={"heap_min_height_cm":8.0,"heap_max_height_cm":30.0}
        g.update(db=SimpleNamespace(session=self.db),
                 _live_telemetry=lambda:SimpleNamespace(latest_readings=lambda:self.cache),
                 current_app=SimpleNamespace(config={"TONNES_PER_LAP":25.0}),
                 control_settings_payload=lambda:self.limits)
        self.now=datetime.now(IST).replace(microsecond=0)
        self.date=self.now.date().isoformat()
    def reading(self,sid,equipment,values,at=None):
        stamp=(at or self.now).isoformat()
        return dict(sensor_id=sid,equipment=equipment,values=values, timestamp=stamp,
                    received_at=stamp, units={}, quality="GOOD",device_id="ESP32_01")
    def motor(self,pwm=20,on=True,at=None):
        return self.reading("MOTOR_02","stacker",{"pwm_percent":pwm,"commanded_on":on},at)
    def heap(self,height=19,at=None,sid="HEAP_HEIGHT_01"):
        return self.reading(sid,"heap",{"height_cm":height,"height_valid":True},at)
    def record(self,rs,dt=0):
        g["record_production_signals"](rs,(self.now+timedelta(seconds=dt)).isoformat())
    def summary(self,date=None):return g["_production_summary"](date)["signals"]
    def cfg(self,**values):
        self.db.add(Setting(key="production_signal_config",value=json.dumps(values)))
    def row(self):return self.db.get(ProductionSignalDay,self.date)
    def test_legacy_zero_target(self):
        self.cfg(extractor_target_rotations=0,extractor_rpm_at_100_pwm=100)
        self.assertEqual(g["production_config"]()["extractor_target_rotations"],6000)
    def test_operator_target(self):
        self.cfg(extractor_target_rotations=1200,extractor_rpm_at_100_pwm=80,heap_target_percent=75)
        self.assertEqual(g["production_config"]()["extractor_target_rotations"],1200)
        self.assertEqual(g["production_config"]()["extractor_rpm_at_100_pwm"],80)
    def test_all_three_equal_weights(self):
        self.cfg(extractor_target_rotations=200,heap_target_percent=100)
        self.cache=[self.motor(),self.heap()]
        self.record(self.cache)
        self.row().rotations=100
        self.db.add(DailyLapProduction(production_date=self.date,laps=20,tonnes=500))
        s=self.summary()
        self.assertEqual((s["lap_score"],s["extractor_score"],s["heap_score"]),(50,50,50))
        self.assertEqual((s["performance_percent"],s["performance_scope"],s["components_available"]),(50,"complete",3))
        self.assertEqual(s["rpm"],20)
    def test_zero_readings_are_not_missing(self):
        self.cache=[self.motor(0,False),self.heap(8)]
        self.record(self.cache)
        s=self.summary()
        self.assertEqual((s["performance_percent"],s["components_available"],s["performance_scope"]),(0,3,"complete"))
    def test_fresh_heap_before_archive(self):
        self.cache=[self.heap()]
        s=self.summary()
        self.assertEqual(s["heap_percent"],50)
        self.assertEqual(s["components_available"],2)
        self.assertEqual(s["missing_signals"],["Extractor"])
        self.assertEqual(s["performance_percent"],41.7)
    def test_no_telemetry(self):
        s=self.summary()
        self.assertEqual(s["performance_scope"],"partial")
        self.assertEqual(s["components_available"],1)
        self.assertEqual(s["performance_percent"],0)
        self.assertEqual(s["missing_signals"],["Extractor","Heap"])
    def test_stale_heap_not_used(self):
        self.cache=[self.heap(30, self.now-timedelta(seconds=30))]
        self.record([self.heap(30)])
        s=self.summary()
        self.assertIsNone(s["heap_percent"])
        self.assertEqual(s["heap_status"],"Heap telemetry stale")
    def test_latest_invalid_height_not_hidden(self):
        self.cache=[self.heap(22,self.now-timedelta(seconds=1)),
                    self.reading("HEAP_HEIGHT_01","heap",{"sensor_fault":True})]
        s=self.summary()
        self.assertIsNone(s["heap_percent"])
        self.assertEqual(s["heap_status"],"Heap sensor invalid")
    def test_same_alternate_source_and_clamping(self):
        for height,expected in [(8,0),(19,50),(30,100),(39,100)]:
            with self.subTest(height=height):
                self.cache=[self.heap(height,sid="TOF_01")]
                self.assertEqual(self.summary()["heap_percent"],expected)
                self.assertEqual(g["_reading_payload"](self.cache[0])["values"]["heap_percent"],expected)
    def test_partial_packets_preserve_and_integrate(self):
        motor=self.motor(60)
        self.record([motor,self.heap(19)],0)
        self.record([self.heap(20)],1)
        self.record([motor],2)
        self.assertAlmostEqual(self.row().rotations,2)
        self.assertAlmostEqual(self.row().heap_percent,(20-8)*100/22,places=6)
        self.record([self.reading("INA219_40","heap",{"voltage":2})],3)
        self.assertEqual(self.row().last_rpm,60)
        self.assertAlmostEqual(self.row().rotations,2)
    def test_no_gap_integration(self):
        self.record([self.motor(60)],0)
        self.record([self.motor(60)],8)
        self.assertEqual(self.row().rotations,0)
        self.record([self.motor(60)],9)
        self.assertEqual(self.row().rotations,1)
    def test_fault_does_not_erase_total(self):
        self.record([self.motor(60)],0)
        self.record([self.motor(60)],1)
        fault=self.reading("MOTOR_02","stacker",{"sensor_fault":True})
        self.record([fault],2)
        self.cache=[fault]
        s=self.summary()
        self.assertEqual(s["extractor_rotations"],1)
        self.assertIsNone(s["rpm"])
        self.assertIsNotNone(s["extractor_score"])
    def test_history_does_not_use_today_live(self):
        yesterday=(self.now.date()-timedelta(days=1)).isoformat()
        self.cache=[self.heap(30),self.motor(100)]
        self.db.add(ProductionSignalDay(production_date=yesterday,rotations=100,heap_alert=False))
        r=self.db.get(ProductionSignalDay,yesterday);r.heap_percent=25;r.rpm_source="PWM estimate"
        s=self.summary(yesterday)
        self.assertEqual(s["heap_percent"],25)
        self.assertEqual(s["extractor_rotations"],100)
        self.assertIsNone(s["rpm"])
if __name__=="__main__":
    unittest.main(verbosity=2)
