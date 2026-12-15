"""Shared fakes for plugin tests (no AstrBot runtime required)."""
from __future__ import annotations

import copy


class FakeResponse:
    def __init__(self, data=None, *, status_code: int = 200, headers=None):
        self.payload = data
        self.body = data
        self.data = data
        self.status_code = int(status_code)
        self.headers = headers or {}


class FakeQuery:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key, default=None, type=None):
        if key not in self.data:
            return default
        value = self.data[key]
        if type is None:
            return value
        try:
            return type(value)
        except (TypeError, ValueError):
            return default


class FakeRequest:
    def __init__(self, username="admin", query=None, json_body=None, method="GET"):
        self.username = username
        self.query = FakeQuery(query)
        self._json_body = json_body
        self.method = method

    async def json(self, default=None):
        if self._json_body is None:
            return default
        return self._json_body


class FakeConfig(dict):
    """AstrBotConfig-like dict with an async saver and failure injection."""

    def __init__(self, initial=None, *, fail_saves: int = 0):
        super().__init__(initial or {})
        self.save_calls = 0
        self.fail_saves = int(fail_saves)
        self.saved_snapshots = []

    async def save_config_async(self, replace_config=None, indent=2):
        self.save_calls += 1
        if self.fail_saves > 0:
            self.fail_saves -= 1
            raise RuntimeError("simulated save failure")
        self.saved_snapshots.append(copy.deepcopy(dict(self)))
        return True

    def save_config(self, replace_config=None, indent=2):
        self.save_calls += 1
        if self.fail_saves > 0:
            self.fail_saves -= 1
            raise RuntimeError("simulated save failure")
        self.saved_snapshots.append(copy.deepcopy(dict(self)))
        return True


class FakeContext:
    def __init__(self):
        import types

        self.web_apis = []
        self.platform_manager = types.SimpleNamespace(platform_insts=[])

    def register_web_api(self, route, handler, methods, desc):
        self.web_apis.append((route, handler, list(methods), desc))

    def get_provider_by_id(self, provider_id):
        return None

    async def get_using_provider_async(self, *args, **kwargs):
        return None

    def get_using_provider(self, *args, **kwargs):
        return None

    def get_platform_inst(self, platform_id):
        return None
