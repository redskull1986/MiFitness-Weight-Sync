"""Test setup.

The integration only needs a small part of Home Assistant at import time, so the
tests use light-weight stand-ins for those modules. That keeps the suite fast and
runnable with plain ``pytest`` (no Home Assistant installation needed). The stand-ins
mimic only the behaviour the integration relies on; real Home Assistant behaviour is
checked by hassfest/HACS in CI and by trying the integration in a live instance.
"""
from __future__ import annotations

import datetime as dt
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# ---------------------------------------------------------------- recorded calls
SCHEDULED: list[list] = []  # [delay, callback] of async_call_later
CANCELLED: list[list] = []
ISSUES: dict[str, dict] = {}
NOTIFICATIONS: list[dict] = []


def _mod(name: str, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class _Generic:
    def __class_getitem__(cls, item):
        return cls


class HomeAssistantError(Exception):
    def __init__(self, *args, translation_domain=None, translation_key=None,
                 translation_placeholders=None):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders


class AbortFlow(Exception):
    def __init__(self, reason, description_placeholders=None):
        super().__init__(reason)
        self.reason = reason


class ConfigFlow:
    """Minimal ConfigFlow: just the helpers the integration's flow calls."""

    def __init_subclass__(cls, domain=None, **kwargs):
        cls.domain = domain

    source = "user"
    unique_id = None

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self, **kwargs):
        if self.unique_id in getattr(self.hass, "configured_unique_ids", set()):
            raise AbortFlow("already_configured")

    def _abort_if_unique_id_mismatch(self, **kwargs):
        target = getattr(self, "_stub_target", None)
        if target is not None and target.unique_id != self.unique_id:
            raise AbortFlow("unique_id_mismatch")

    def _get_reauth_entry(self):
        return self._stub_target

    def _get_reconfigure_entry(self):
        return self._stub_target

    def async_abort(self, *, reason, **kwargs):
        return {"type": "abort", "reason": reason}

    def async_show_form(self, *, step_id, data_schema=None, errors=None,
                        description_placeholders=None, **kwargs):
        return {"type": "form", "step_id": step_id, "errors": errors or {},
                "placeholders": description_placeholders or {}, "schema": data_schema}

    def async_create_entry(self, *, title, data, **kwargs):
        return {"type": "create_entry", "title": title, "data": data}


class OptionsFlow:
    pass


def _install_home_assistant_stubs() -> None:
    for name in ("homeassistant", "homeassistant.helpers", "homeassistant.util",
                 "homeassistant.components"):
        _mod(name)
    pn = _mod("homeassistant.components.persistent_notification",
              async_create=lambda hass, message, title=None, notification_id=None:
              NOTIFICATIONS.append({"message": message, "title": title, "id": notification_id}))
    sys.modules["homeassistant.components"].persistent_notification = pn
    _mod("homeassistant.config_entries", ConfigEntry=_Generic, ConfigFlow=ConfigFlow,
         OptionsFlow=OptionsFlow, ConfigFlowResult=dict)
    sys.modules["homeassistant"].config_entries = sys.modules["homeassistant.config_entries"]
    _mod("homeassistant.data_entry_flow", AbortFlow=AbortFlow)
    _mod("homeassistant.const", CONF_EMAIL="email", CONF_PASSWORD="password",
         STATE_UNAVAILABLE="unavailable", STATE_UNKNOWN="unknown",
         Platform=NS(BUTTON="button"))
    _mod("homeassistant.core", CALLBACK_TYPE=object, Event=MagicMock(), EventStateChangedData=dict,
         HomeAssistant=object, callback=lambda f: f)
    _mod(
        "homeassistant.exceptions",
        ConfigEntryAuthFailed=type("ConfigEntryAuthFailed", (Exception,), {}),
        ConfigEntryNotReady=type("ConfigEntryNotReady", (Exception,), {}),
        HomeAssistantError=HomeAssistantError,
    )
    _mod("homeassistant.helpers.aiohttp_client", async_get_clientsession=MagicMock())

    def call_later(hass, delay, cb):
        item = [delay, cb]
        SCHEDULED.append(item)
        return lambda: CANCELLED.append(item)

    _mod("homeassistant.helpers.event", async_call_later=call_later,
         async_track_state_change_event=lambda hass, ids, cb: (lambda: None))
    _mod("homeassistant.helpers.storage", Store=MagicMock())
    _mod("homeassistant.helpers.start", async_at_started=lambda hass, cb: (lambda: None))

    def create_issue(hass, domain, issue_id, **kwargs):
        ISSUES[issue_id] = kwargs

    ir = _mod("homeassistant.helpers.issue_registry", async_create_issue=create_issue,
              async_delete_issue=lambda hass, domain, issue_id: ISSUES.pop(issue_id, None),
              IssueSeverity=NS(WARNING="warning"))
    sys.modules["homeassistant.helpers"].issue_registry = ir
    sel = _mod("homeassistant.helpers.selector", SelectOptionDict=dict,
               EntitySelector=lambda *a, **k: ("entity", a, k),
               EntitySelectorConfig=lambda **k: k,
               SelectSelector=lambda *a, **k: ("select", a, k),
               SelectSelectorConfig=lambda **k: k,
               SelectSelectorMode=NS(DROPDOWN="dropdown"))
    sys.modules["homeassistant.helpers"].selector = sel
    _mod("homeassistant.util.dt", as_local=lambda d: d,
         utcnow=lambda: dt.datetime.now(dt.timezone.utc))
    sys.modules["homeassistant.util"].dt = sys.modules["homeassistant.util.dt"]


_install_home_assistant_stubs()


@pytest.fixture(autouse=True)
def _reset_recordings():
    SCHEDULED.clear()
    CANCELLED.clear()
    ISSUES.clear()
    NOTIFICATIONS.clear()
    yield


@pytest.fixture
def scheduled():
    return SCHEDULED


@pytest.fixture
def cancelled():
    return CANCELLED


@pytest.fixture
def issues():
    return ISSUES


@pytest.fixture
def notifications():
    return NOTIFICATIONS


@pytest.fixture
def pkg():
    import custom_components.mi_fitness_sync as package
    return package


@pytest.fixture
def make_controller(pkg):
    """Controller on a fake hass whose states are a plain dict (entity_id -> state)."""

    def factory(states=None, trigger="sensor.last_time", extras=None, unit_override=None,
                language="en"):
        states = {} if states is None else states
        hass = MagicMock()
        hass.config.language = language
        hass.states.get.side_effect = states.get
        entry = MagicMock()
        entry.entry_id = "E1"
        data = {pkg.CONF_WEIGHT_ENTITY: "sensor.weight", "credentials": {}}
        if trigger:
            data[pkg.CONF_TRIGGER_ENTITY] = trigger
        if extras:
            data[pkg.CONF_EXTRA_ENTITIES] = extras
        if unit_override:
            data[pkg.CONF_WEIGHT_UNIT] = unit_override
        entry.data = data
        controller = pkg.WeightSyncController(hass, entry)
        controller.states = states
        return controller

    return factory
