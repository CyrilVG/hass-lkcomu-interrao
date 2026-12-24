"""Offline regression of passive meter display; no real supplier or HA required."""
import ast
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
import json
import logging
import math
from pathlib import Path
import runpy
import tempfile
from types import SimpleNamespace as NS
from unittest import TestCase

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "lkcomu_interrao"
RULES = runpy.run_path(str(ROOT / "_auto_rules.py"))
NOW = datetime(2026, 12, 24, 23, 10, tzinfo=timezone.utc)
START, END = date(2026, 12, 15), date(2026, 12, 30)
ZONES = ("t1", "t2", "t3")
BLOCKED = RULES["SubmissionBlocked"]


class Sensor:
    def async_write_ha_state(self):
        pass


def source_value(hass, reference):
    if reference not in hass.values:
        raise BLOCKED("source_unavailable")
    return reference, None, RULES["parse_reading"](hass.values[reference])


def source_readings(hass, config, zones):
    return {z: source_value(hass, config["source_" + z])[2] for z in zones}


def module():
    ns = {
        **RULES, **runpy.run_path(str(ROOT / "_meter_values.py")),
        "date": date, "datetime": datetime, "time": time, "timedelta": timedelta,
        "partial": partial, "logging": logging, "math": math,
        "__name__": "meter_display_test", "callback": lambda f: f,
        "SensorEntity": Sensor, "SensorDeviceClass": NS(ENERGY="energy", DATE="date", ENUM="enum"),
        "UnitOfEnergy": NS(KILO_WATT_HOUR="kWh"), "dt_util": NS(now=lambda: NOW),
        "CONF_AUTO_SUBMIT": "auto_submit", "DOMAIN": "lkcomu_interrao",
        "EVENT_AUTO_SUBMIT": "lkcomu_interrao_auto_submission",
        "SOURCE_PREFIX": "source_", "TARIFFS": ZONES,
        "resolve_source": lambda hass, ref: ref.strip(), "source_value": source_value,
        "source_readings": source_readings,
    }
    tree = ast.parse((ROOT / "_meter_display.py").read_text())
    tree.body = [node for node in tree.body if not isinstance(node, (ast.Import, ast.ImportFrom))]
    exec(compile(tree, "meter_display", "exec"), ns)
    return ns


class DisplayTests(TestCase):
    def setUp(self):
        self.ns = module()
        self.meter = NS(id=123, submission_period=(START, END),
                        last_indications_date=date(2026, 11, 24),
                        zones={z: NS(last_indication=i*100-10, today_indication=i*100)
                               for i, z in enumerate(ZONES, 1)})
        self.coordinator = NS(data={123: self.meter}, last_update_success=True)
        self.parent = NS(_coordinator=self.coordinator, _meter=self.meter,
                         unique_id="meter-123", entity_id="sensor.meter",
                         device_info={"identifiers": {("lkcomu_interrao", "account")}})
        self.config = {"enabled": False, "day": 27, "time": "12:00:00", "zones": ZONES,
                       **{"source_"+z: "sensor."+z for z in ZONES}}
        self.entry = NS(entry_id="entry", options={"auto_submit": {"meter-123": self.config}})
        self.hass = NS(values={"sensor.t1": 102.25, "sensor.t2": 200, "sensor.t3": 302.75},
                       config=NS(path=lambda *parts: "/".join(parts)))
        self.entities = self.ns["build_display_entities"](self.parent, self.entry, self.hass)
        self.display = self.entities["auto_status"]._display

    def snapshot(self):
        self.display._update()
        return self.display.snapshot

    def test_local_and_cabinet_differences(self):
        snap = self.snapshot()
        self.assertEqual(snap["difference"], 5)
        self.assertEqual(snap["differences"], {"t1": 2.25, "t2": 0, "t3": 2.75})
        self.assertEqual(snap["auto_status"], "disabled")
        self.assertEqual(snap["last_submission"], date(2026, 11, 24))
        self.assertTrue(snap["active"])
        local = self.entities["local_t1"]
        local._handle_update()
        self.assertEqual(local._attr_native_value, 102.25)
        self.assertEqual(local._attr_extra_state_attributes["to_submit"], 102)
        self.assertIsNone(local._attr_state_class)
        self.assertEqual(local._attr_device_info, self.parent.device_info)
        self.assertEqual(local._attr_unique_id, "meter-123_info_local_t1")
        self.hass.values["sensor.t1"] = 103.5
        self.display._source_changed(None)
        self.assertEqual(self.display.snapshot["local"]["t1"], 103.5)

    def test_provider_outage_local_measurements_remain(self):
        self.coordinator.last_update_success = False
        snap = self.snapshot()
        self.assertEqual(snap["local"]["t1"], 102.25)
        self.assertIsNone(snap["difference"])
        self.assertIsNone(snap["last_submission"])
        self.assertEqual(snap["auto_status"], "disabled")
        self.assertFalse(snap["cabinet_available"])

    def test_missing_local_value_not_zero(self):
        self.hass.values.pop("sensor.t3")
        snap = self.snapshot()
        self.assertIsNone(snap["difference"])
        self.entities["local_t3"]._handle_update()
        self.assertFalse(self.entities["local_t3"]._attr_available)
        self.assertEqual(snap["source_errors"]["t3"], "source_unavailable")

    def test_auto_status_and_preflight(self):
        self.config["enabled"] = True
        self.display._journal_ready = True
        self.assertEqual(self.snapshot()["auto_status"], "scheduled")
        self.hass.values["sensor.t1"] = 99
        snap = self.snapshot()
        self.assertEqual(snap["auto_status"], "blocked")
        self.assertEqual(snap["preflight_error"], "reading_decreased")
        self.display._record = {"status": "attempted"}
        self.assertEqual(self.snapshot()["auto_status"], "uncertain")
        self.display._record = {"status": "confirmed"}
        self.assertEqual(self.snapshot()["attempt_status"], "confirmed")
        self.assertEqual(self.snapshot()["auto_status"], "confirmed")

    def test_journal_checked_before_result(self):
        self.config["enabled"] = True
        self.assertEqual(self.snapshot()["attempt_status"], "checking")
        self.assertEqual(self.snapshot()["auto_status"], "checking")
        self.display._journal_ready = True
        self.assertEqual(self.snapshot()["attempt_status"], "not_attempted")

    def test_no_sources(self):
        self.entry.options = {}
        entities = self.ns["build_display_entities"](self.parent, self.entry, self.hass)
        self.assertEqual(set(entities), {"auto_status", "window", "last_submission"})
        monitor = entities["auto_status"]._display
        monitor._update()
        self.assertEqual(monitor.snapshot["auto_status"], "not_configured")

    def test_translations(self):
        for path in (ROOT/"strings.json", ROOT/"translations/en.json", ROOT/"translations/ru.json"):
            sensors = json.loads(path.read_text())["entity"]["sensor"]
            for entity in self.entities.values():
                self.assertIn(entity._attr_translation_key, sensors)
            for name, states in [("meter_auto_status", "AUTO_STATES"), ("meter_attempt_status", "ATTEMPT_STATES")]:
                self.assertEqual(set(sensors[name]["state"]), set(self.ns[states]))


class JournalDisplayTests(TestCase):
    def test_read_only_and_corrupt_marker(self):
        with tempfile.TemporaryDirectory() as root:
            journal = RULES["AttemptJournal"](Path(root) / "attempts")
            self.assertIsNone(journal.read("month"))
            self.assertFalse(journal.root.exists())
            record = {"status": "accepted", "indications": {"t1": 1234}}
            self.assertTrue(journal.claim("month", record))
            self.assertEqual(journal.read("month"), record)
            path = journal.root / "month.json"
            path.write_text("{")
            self.assertEqual(journal.read("month")["status"], "uncertain")
            self.assertEqual(path.read_text(), "{")
            self.assertFalse(journal.claim("month", record))
