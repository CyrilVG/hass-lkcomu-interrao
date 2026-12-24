"""Offline tests of the two modified methods without Home Assistant installed."""
import asyncio
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Coroutine, TypeVar
import logging
from unittest import IsolatedAsyncioTestCase, TestCase, main
import runpy

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "lkcomu_interrao"

class EnergosbytException(Exception): pass
class TfaRequired(EnergosbytException): pass
class ConfigEntryAuthFailed(Exception): pass
class FakeVol:
    Schema = staticmethod(lambda x: x)
    Required = staticmethod(lambda x: x)
    All = staticmethod(lambda *x: x)
    Match = staticmethod(lambda x: x)

def extracted(path, name):
    tree = ast.parse(path.read_text())
    node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)
    namespace = {
        'vol': FakeVol, 'EnergosbytException': EnergosbytException,
        '_LOGGER': logging.getLogger('tests'),
        'ResponseCodes': SimpleNamespace(NOT_AUTHENTICATED=201),
        'Callable': Callable, 'Coroutine': Coroutine, 'Any': Any,
        '_RT': TypeVar('_RT'), 'asyncio': asyncio, '_AUTH_GATES': {},
        'TfaRequired': TfaRequired, 'ConfigEntryAuthFailed': ConfigEntryAuthFailed,
    }
    dependencies = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == '_AuthGate']
    exec(compile(ast.Module(body=dependencies + [node], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[name]

class API:
    tfa_device_token = 'test-device-token'
    def __init__(self):
        self.closed = False
        self.fail = True
        self.auth_count = 0
    async def async_authenticate(self, **kw):
        self.auth_count += 1
        if self.fail:
            raise EnergosbytException('wrong code')
    async def async_update_accounts(self):
        return {1: 'dummy account'}
    async def async_close(self):
        self.closed = True

class Flow:
    async def async_step_user(self):
        return 'user'
    async def async_step_select(self):
        return 'select'
    def async_show_form(self, **kw):
        return kw

class TestOffline(IsolatedAsyncioTestCase):
    async def test_sms_retry_and_token(self):
        step = extracted(ROOT / 'config_flow.py', 'async_step_tfa')
        flow = Flow()
        api = flow._pending_api = API()
        flow._pending_config = {'username': 'test'}
        flow.schema_user = {}
        failed = await step(flow, {'nn_tfa_code': '1234'})
        self.assertEqual(failed['step_id'], 'tfa')
        self.assertFalse(api.closed)
        self.assertIs(flow._pending_api, api)
        api.fail = False
        self.assertEqual(await step(flow, {'nn_tfa_code': '5678'}), 'select')
        self.assertTrue(api.closed)
        self.assertIsNone(flow._pending_api)
        self.assertEqual(flow._current_config['tfa_device_token'], 'test-device-token')
        self.assertNotIn('nn_tfa_code', flow._current_config)

    async def test_no_reauth_on_timeout(self):
        helper = extracted(ROOT / '_util.py', 'with_auto_auth')
        api = API()
        async def fail():
            raise EnergosbytException('timeout')
        with self.assertRaises(EnergosbytException):
            await helper(api, fail)
        self.assertEqual(api.auth_count, 0)

    async def test_reauth_on_expired_session(self):
        helper = extracted(ROOT / '_util.py', 'with_auto_auth')
        api = API()
        api.fail = False
        calls = 0
        async def getter():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise EnergosbytException('error', 201, 'not authenticated')
            return 42
        self.assertEqual(await helper(api, getter), 42)
        self.assertEqual(api.auth_count, 1)

    async def test_concurrent_expiration_one_login(self):
        helper = extracted(ROOT / '_util.py', 'with_auto_auth')
        api = API()
        api.fail = False
        initial_requests = 0
        started = asyncio.Event()
        async def getter():
            nonlocal initial_requests
            if api.auth_count == 0:
                initial_requests += 1
                if initial_requests == 3:
                    started.set()
                await started.wait()
                raise EnergosbytException('error', 201, 'not authenticated')
            return 42
        result = await asyncio.gather(*(helper(api, getter) for _ in range(3)))
        self.assertEqual(result, [42, 42, 42])
        self.assertEqual(api.auth_count, 1)

    async def test_expired_trust_does_not_repeat_sms_auth(self):
        helper = extracted(ROOT / '_util.py', 'with_auto_auth')
        api = API()
        async def auth():
            api.auth_count += 1
            raise TfaRequired('SMS required')
        api.async_authenticate = auth
        async def getter():
            raise EnergosbytException('error', 201, 'not authenticated')
        for _ in range(3):
            with self.assertRaises(ConfigEntryAuthFailed):
                await helper(api, getter)
        self.assertEqual(api.auth_count, 1)


class TestReadings(TestCase):
    funcs = runpy.run_path(str(ROOT / '_meter_values.py'))
    reading = staticmethod(funcs['monotonic_reading'])

    def test_latest_accepted(self):
        for last, today in [(100, 123), (220, 235), (321, 350)]:
            self.assertEqual(self.reading(today, last, None), today)

    def test_missing_or_invalid(self):
        for today, last in [(None, None), (None, 0), (float('nan'), -1), ('invalid', None)]:
            self.assertIsNone(self.reading(today, last, None))
        self.assertEqual(self.reading(0, None, None), 0)
        self.assertEqual(self.reading(None, 100, None), 100)

    def test_regression_after_disappearance(self):
        self.assertIsNone(self.reading(None, 100, 123))
        self.assertIsNone(self.reading(110, 105, 123))
        self.assertEqual(self.reading(None, 123, 123), 123)
        self.assertEqual(self.reading(125, 123, 123), 125)

    def test_reauth_translation(self):
        for path in [ROOT / 'strings.json', ROOT / 'translations/en.json', ROOT / 'translations/ru.json']:
            d = json.loads(path.read_text())
            self.assertTrue(d['config']['step']['tfa']['data']['nn_tfa_code'])
            self.assertTrue(d['config']['step']['reauth_confirm']['data']['password'])

    def test_write_is_not_replayed(self):
        tree = ast.parse((ROOT / 'sensor.py').read_text())
        node = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == 'async_service_push_indications')
        names = [n.id for n in ast.walk(node) if isinstance(n, ast.Name)]
        self.assertNotIn('with_auto_auth', names)
        self.assertEqual(sum(isinstance(n, ast.Attribute) and n.attr == 'async_submit_indications' for n in ast.walk(node)), 1)



class TestZoneEntity(IsolatedAsyncioTestCase):
    async def test_shared_snapshot_restore_and_recovery(self):
        class MockRestoreSensor:
            def __init__(self): pass
            async def async_added_to_hass(self): pass
            async def async_will_remove_from_hass(self): pass
            async def async_get_last_sensor_data(self):
                return SimpleNamespace(native_value=123, native_unit_of_measurement="kWh")
            @property
            def native_unit_of_measurement(self):
                return self._attr_native_unit_of_measurement
            def async_on_remove(self, callback):
                self.remove = callback
            def async_write_ha_state(self):
                self.written = getattr(self, "written", 0) + 1

        class Coordinator:
            last_update_success = True
            def __init__(self):
                self.data = {"meter": SimpleNamespace(zones={
                    "t1": SimpleNamespace(today_indication=None, last_indication=100, name="peak"),
                    "t2": SimpleNamespace(today_indication=200, last_indication=190, name="night"),
                })}
                self.callbacks = []
                self.refreshes = 0
            def async_add_listener(self, cb):
                self.callbacks.append(cb)
                return lambda: self.callbacks.remove(cb)
            async def async_request_refresh(self):
                self.refreshes += 1

        tree = ast.parse((ROOT / 'sensor.py').read_text())
        node = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'LkcomuMeterIndication')
        functions = runpy.run_path(str(ROOT / '_meter_values.py'))
        namespace = {
            **functions, "RestoreSensor": MockRestoreSensor,
            "SensorDeviceClass": SimpleNamespace(ENERGY="energy"),
            "SensorStateClass": SimpleNamespace(TOTAL_INCREASING="total_increasing"),
            "UnitOfEnergy": SimpleNamespace(KILO_WATT_HOUR="kWh"),
            "callback": lambda f: f, "slugify": str,
        }
        exec(compile(ast.Module(body=[node], type_ignores=[]), "sensor.py", "exec"), namespace)
        coordinator = Coordinator()
        parent = SimpleNamespace(_coordinator=coordinator, unique_id="dummy_meter",
                                 entity_id="sensor.dummy_meter", name="Meter", device_info={},
                                 _meter=SimpleNamespace(id="meter"))
        t1, t2 = (namespace['LkcomuMeterIndication'](parent, zone) for zone in ("t1", "t2"))
        await t1.async_added_to_hass()
        await t2.async_added_to_hass()
        self.assertFalse(t1._attr_available)
        self.assertEqual(t1._attr_native_value, 123)
        self.assertTrue(t2._attr_available)
        self.assertEqual(t2._attr_native_value, 200)
        self.assertEqual(coordinator.refreshes, 0)
        coordinator.data["meter"].zones["t1"].today_indication = 130
        for cb in coordinator.callbacks: cb()
        self.assertEqual(t1._attr_native_value, 130)
        self.assertTrue(t1._attr_available)
        coordinator.last_update_success = False
        for cb in coordinator.callbacks: cb()
        self.assertFalse(t1._attr_available)
        self.assertEqual(t1._attr_native_value, 130)
        await t1.async_update()
        self.assertEqual(coordinator.refreshes, 1)

if __name__ == '__main__':
    main()
