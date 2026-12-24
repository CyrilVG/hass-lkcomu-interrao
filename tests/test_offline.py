"""Offline tests of the two modified methods without Home Assistant installed."""
import asyncio
import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Coroutine, TypeVar
import logging
from unittest import IsolatedAsyncioTestCase, main

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "lkcomu_interrao"

class EnergosbytException(Exception): pass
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
        '_RT': TypeVar('_RT'),
    }
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), namespace)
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

if __name__ == '__main__':
    main()
