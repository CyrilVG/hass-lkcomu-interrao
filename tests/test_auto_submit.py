"""Offline regression tests: real guard/journal, fake HA states and supplier."""
import asyncio
import ast
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
import logging
import runpy
import tempfile
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "lkcomu_interrao"
rules = runpy.run_path(str(ROOT / "_auto_rules.py"))
SubmissionBlocked = rules["SubmissionBlocked"]
NOW = datetime(2026, 12, 27, 12, 5, tzinfo=timezone.utc)
START = date(2026, 12, 15)
END = date(2026, 12, 30)
ZONES = ("t1", "t2", "t3")


class TestRules(TestCase):
    def test_schedule(self):
        due = rules["due"]
        self.assertTrue(due(NOW, 27, "12:00:00"))
        self.assertTrue(due(NOW.replace(day=28), 27, "12:00:00"))
        self.assertFalse(due(NOW.replace(day=26), 27, "12:00:00"))
        self.assertFalse(due(NOW.replace(hour=11), 27, "12:00:00"))
        self.assertFalse(due(NOW, 31, "12:00:00"))
        self.assertFalse(due(NOW, 27, "invalid"))

    def test_date_guards(self):
        validate = rules["validate_period"]
        validate(START, END, NOW.date(), date(2026, 11, 24))
        for today, last in [(date(2026, 12, 14), date(2026, 11, 24)),
                            (NOW.date(), NOW.date()), (NOW.date(), None),
                            (NOW.date(), date(2027, 1, 1))]:
            with self.assertRaises(SubmissionBlocked):
                validate(START, END, today, last)

    def test_floor_no_regression(self):
        prepare = rules["prepare_readings"]
        ref = {"t1": (100, 105), "t2": (200, 201)}
        self.assertEqual(prepare({"t1": "105.9", "t2": "204.8"}, ref),
                         {"t1": 105, "t2": 204})
        for raw in [{"t1": 99, "t2": 204}, {"t1": 105.9, "t2": 201.9},
                    {"t1": "unknown", "t2": 204}, {"t1": float("inf"), "t2": 204},
                    {"t1": 106}, {"t1": False, "t2": 204}]:
            with self.assertRaises(SubmissionBlocked):
                prepare(raw, ref)
        with self.assertRaises(SubmissionBlocked):
            prepare({"t1": 106, "t2": 204}, {"t1": (0, None), "t2": (200, 201)})

    def test_month_claim_does_not_change_with_end_date(self):
        key = rules["period_key"]
        self.assertEqual(key("entry", "meter", START, END),
                         key("entry", "meter", START, END.replace(day=31)))
        self.assertEqual(key("entry", "meter", START, END),
                         key("readded-entry", "meter", START, END))
        self.assertNotEqual(key("entry", "meter", START, END),
                            key("entry", "other", START, END))


class TestJournal(IsolatedAsyncioTestCase):
    async def test_concurrent_claim_and_restart(self):
        with tempfile.TemporaryDirectory() as root:
            journal = rules["AttemptJournal"](Path(root) / "attempts")
            claims = await asyncio.gather(*[
                asyncio.to_thread(journal.claim, "key", {"status": "attempted"})
                for _ in range(5)
            ])
            self.assertEqual(sum(claims), 1)
            journal.update("key", {"status": "uncertain"})
            # Even an unreadable/truncated marker blocks a later attempt.
            (Path(root) / "attempts" / "key.json").write_text("{")
            new = rules["AttemptJournal"](Path(root) / "attempts")
            self.assertTrue(new.exists("key"))
            self.assertFalse(new.claim("key", {"status": "attempted"}))


class HAError(Exception):
    pass


class FakeMeter:
    def __init__(self):
        self.id = "dummy"
        self.last_indications_date = date(2026, 11, 24)
        self.submission_period = (START, END)
        self.zones = {z: SimpleNamespace(last_indication=(idx+1)*100, today_indication=(idx+1)*100)
                      for idx,z in enumerate(ZONES)}
        self.is_submission_available = True
        self.calls = []
        self.timeout = False

    async def async_submit_indications(self, **kw):
        self.calls.append(kw)
        if self.timeout:
            raise TimeoutError("ambiguous response")
        self.last_indications_date = NOW.date()
        for z in ZONES:
            self.zones[z].last_indication = kw[z]


class Coordinator:
    last_update_success = True
    def __init__(self, meter):
        self.data = {meter.id: meter}
        self.refreshes = 0

    async def async_refresh(self):
        self.refreshes += 1


class FakeHass:
    is_stopping = False
    def __init__(self, path):
        self.events = []
        self.notifications = []
        self.timers = []
        self.config = SimpleNamespace(path=lambda *p: str(Path(path).joinpath(*p)))
        self.bus = SimpleNamespace(async_fire=lambda event, data: self.events.append((event,data)))
        (Path(path) / ".storage").mkdir(exist_ok=True)
        self.states = {
            "sensor.z"+str(i): SimpleNamespace(
                state=str(i*100+10.75), last_updated=NOW, last_reported=NOW,
                attributes={"device_class": "energy", "state_class": "total_increasing", "unit_of_measurement": "kWh"},
            ) for i in range(1,4)
        }

    async def async_add_executor_job(self, f, *args):
        return await asyncio.to_thread(f, *args)


def load_manager():
    tree = ast.parse((ROOT / "_auto_submit.py").read_text())
    body = [n for n in tree.body if not isinstance(n, (ast.Import, ast.ImportFrom))]
    namespace = {
        **rules, "asyncio": asyncio, "timedelta": timedelta, "logging": logging,
        "HomeAssistant": FakeHass, "HomeAssistantError": HAError,
        "persistent_notification": SimpleNamespace(
            async_create=lambda hass, message, **kw: hass.notifications.append(message)
        ),
        "er": SimpleNamespace(async_get=lambda hass: SimpleNamespace(async_get=lambda key: None)),
        "async_track_time_interval": lambda hass, f, interval: hass.timers.append(f) or (lambda: None),
        "dt_util": SimpleNamespace(now=lambda: NOW, utcnow=lambda: NOW),
        "ServiceType": SimpleNamespace(ELECTRICITY=1),
        "AbstractSubmittableMeter": FakeMeter,
        "CONF_AUTO_SUBMIT": "auto_submit", "DATA_ENTITIES": "entities",
        "CONF_DEV_PRESENTATION": "dev", "DOMAIN": "lkcomu_interrao",
        "EVENT_AUTO_SUBMIT": "lkcomu_interrao_auto_submission",
    }
    exec(compile(ast.Module(body=body, type_ignores=[]), "manager.py", "exec"), namespace)
    return namespace


class TestManager(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.namespace = load_manager()
        self.Manager = self.namespace["AutoSubmitManager"]
        self.hass = FakeHass(self.tmp.name)
        self.meter = FakeMeter()
        self.entity = SimpleNamespace(
            name="Dummy", entity_id="sensor.remote_meter", unique_id="dummy", enabled=True,
            _coordinator_linked=True, _submission_lock=asyncio.Lock(), _meter=self.meter,
            _coordinator=Coordinator(self.meter), _account=SimpleNamespace(service_type=1),
            _account_config={},
        )
        self.config = {
            "enabled": False, "day": 27, "time": "12:00:00", "zones": list(ZONES),
            **{f"source_{z}": "sensor.z"+str(i) for i,z in enumerate(ZONES, 1)},
        }
        self.entry = SimpleNamespace(entry_id="entry", options={"auto_submit": {"dummy": self.config}})
        self.manager = self.Manager(self.hass, self.entry)
        self.namespace["configured_meters"] = lambda hass, entry: {"dummy": self.entity}

    async def asyncTearDown(self):
        await self.manager.stop()
        self.tmp.cleanup()

    def status(self):
        return self.hass.events[-1][1]["status"]

    async def test_disabled_has_no_timer_and_preview_has_no_post(self):
        self.manager.start()
        self.assertEqual(self.hass.timers, [])
        await self.manager.run(self.entity, confirm=False, manual=True)
        self.assertEqual(self.status(), "preview")
        self.assertEqual(self.meter.calls, [])
        self.assertEqual(self.hass.events[-1][1]["indications"], {"t1":110,"t2":210,"t3":310})
        self.assertFalse(self.manager.journal.root.exists())

    async def test_success_and_restart_block(self):
        await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.status(), "confirmed")
        self.assertEqual(len(self.meter.calls), 1)
        self.assertFalse(self.meter.calls[0]["ignore_periods"])
        self.assertFalse(self.meter.calls[0]["ignore_values"])
        other = self.Manager(self.hass, self.entry)
        with self.assertRaises(HAError):
            await other.run(self.entity, confirm=True, manual=True)
        self.assertEqual(len(self.meter.calls), 1)

    async def test_ack_without_readback_is_accepted_not_confirmed(self):
        async def accept_only(**kw):
            self.meter.calls.append(kw)
        self.meter.async_submit_indications = accept_only
        await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.status(), "accepted")
        other = self.Manager(self.hass, self.entry)
        with self.assertRaises(HAError):
            await other.run(self.entity, confirm=True, manual=True)
        self.assertEqual(len(self.meter.calls), 1)

    async def test_timeout_stays_blocked_after_restart(self):
        self.meter.timeout = True
        self.config["enabled"] = True
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.status(), "uncertain")
        self.assertEqual(len(self.meter.calls), 1)
        other = self.Manager(self.hass, self.entry)
        await other.run(self.entity, confirm=True, manual=False)
        self.assertEqual(len(self.meter.calls), 1)

    async def test_provider_already_received_and_unavailable_source_block(self):
        self.meter.last_indications_date = NOW.date()
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.hass.events[-1][1]["reason"], "already_submitted")
        self.meter.last_indications_date = date(2026,11,24)
        self.hass.states["sensor.z1"].state = "unavailable"
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.meter.calls, [])

    async def test_wrong_unit_and_stale_health_block(self):
        self.hass.states["sensor.z1"].attributes["unit_of_measurement"] = "W"
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.hass.states["sensor.z1"].attributes["unit_of_measurement"] = "kWh"
        self.config["health_source"] = "sensor.z1"
        self.hass.states["sensor.z1"].last_reported = NOW - timedelta(hours=3)
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.meter.calls, [])

    async def test_schedule_and_concurrent_manual_auto(self):
        self.config["enabled"] = True
        self.manager.start()
        self.assertEqual(len(self.hass.timers), 1)
        await asyncio.gather(
            self.manager._async_tick(NOW),
            self.manager.run(self.entity, confirm=True, manual=True),
            return_exceptions=True,
        )
        self.assertEqual(len(self.meter.calls), 1)

    async def test_journal_failure_prevents_write(self):
        def fail(*args):
            raise OSError("disk unavailable")
        self.manager.journal.claim = fail
        with self.assertRaises(HAError):
            await self.manager.run(self.entity, confirm=True, manual=True)
        self.assertEqual(self.meter.calls, [])
