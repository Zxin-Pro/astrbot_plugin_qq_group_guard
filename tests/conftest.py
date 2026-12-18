"""Test bootstrap: inject lightweight AstrBot stubs before plugin imports."""
from __future__ import annotations

import enum
import logging
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
TESTS = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from _helpers import FakeConfig, FakeContext, FakeRequest, FakeResponse  # noqa: E402


def _install_astrbot_stubs():
    if "astrbot" in sys.modules:
        return
    astrbot = types.ModuleType("astrbot")
    astrbot.__path__ = []
    api = types.ModuleType("astrbot.api")
    api.__path__ = []
    api.logger = logging.getLogger("astrbot")
    api.AstrBotConfig = FakeConfig

    event_mod = types.ModuleType("astrbot.api.event")

    class EventMessageType(enum.Flag):
        GROUP_MESSAGE = enum.auto()
        PRIVATE_MESSAGE = enum.auto()
        OTHER_MESSAGE = enum.auto()
        ALL = GROUP_MESSAGE | PRIVATE_MESSAGE | OTHER_MESSAGE

    class PlatformAdapterType(enum.Flag):
        QQOFFICIAL = enum.auto()
        QQOFFICIAL_WEBHOOK = enum.auto()

    class AstrMessageEvent:
        pass

    def identity_decorator(*args, **kwargs):
        def deco(func):
            return func

        return deco

    event_mod.EventMessageType = EventMessageType
    event_mod.PlatformAdapterType = PlatformAdapterType
    event_mod.AstrMessageEvent = AstrMessageEvent
    def llm_tool_decorator(*args, **kwargs):
        def deco(func):
            return func

        return deco

    event_mod.filter = types.SimpleNamespace(
        EventMessageType=EventMessageType,
        PlatformAdapterType=PlatformAdapterType,
        event_message_type=identity_decorator,
        platform_adapter_type=identity_decorator,
        command=identity_decorator,
        llm_tool=llm_tool_decorator,
        on_llm_request=llm_tool_decorator,
    )

    platform_mod = types.ModuleType("astrbot.api.platform")

    class MessageType(enum.Enum):
        GROUP_MESSAGE = "group"
        FRIEND_MESSAGE = "friend"
        OTHER_MESSAGE = "other"

    platform_mod.MessageType = MessageType

    star_mod = types.ModuleType("astrbot.api.star")

    class Star:
        def __init__(self, context=None, config=None):
            self.context = context
            if config is not None:
                self.config = config
            self.logger = logging.getLogger("astrbot")

    class Context:
        pass

    def register(*args, **kwargs):
        def deco(cls):
            return cls

        return deco

    star_mod.Star = Star
    star_mod.Context = Context
    star_mod.register = register

    web_mod = types.ModuleType("astrbot.api.web")

    def json_response(data=None, *, status_code=200, headers=None):
        return FakeResponse(data, status_code=status_code, headers=headers)

    def error_response(message, *, status_code=400, data=None, headers=None):
        return FakeResponse(
            {"status": "error", "message": str(message), "data": data},
            status_code=status_code,
            headers=headers,
        )

    web_mod.json_response = json_response
    web_mod.error_response = error_response
    web_mod.request = FakeRequest(username=None)

    util_mod = types.ModuleType("astrbot.api.util")
    util_mod.get_astrbot_data_path = lambda: tempfile.gettempdir()
    util_mod.get_astrbot_plugin_data_path = lambda *a, **k: tempfile.gettempdir()

    astrbot.api = api
    api.event = event_mod
    api.platform = platform_mod
    api.star = star_mod
    api.web = web_mod
    api.util = util_mod

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.platform"] = platform_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.web"] = web_mod
    sys.modules["astrbot.api.util"] = util_mod


_install_astrbot_stubs()


@pytest.fixture
def plugin_factory(tmp_path, monkeypatch):
    """Build a plugin instance backed by tmp_path (no loops started)."""
    import astrbot_plugin_qq_group_guard.main as main_mod
    from astrbot_plugin_qq_group_guard.defaults import default_config

    monkeypatch.setattr(main_mod, "get_data_dir", lambda plugin_name="": tmp_path)

    def _make(overrides=None):
        cfg = FakeConfig(default_config())
        if overrides:
            cfg.update(overrides)
        plugin = main_mod.QQGroupGuardPlugin(FakeContext(), cfg)
        return plugin

    return _make


@pytest.fixture
def plugin(plugin_factory):
    return plugin_factory()
