"""Behaviour of WeightSyncController (state handling, uploads, retries, notifications)."""
from __future__ import annotations

import asyncio
import datetime as dt
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.mi_fitness_sync.mi_account import MiApiError, MiAuthError
from tests.helpers import event, now, state

WHEN = dt.datetime(2026, 12, 21, 10, 15, tzinfo=dt.timezone.utc)


# ------------------------------------------------------------------ weight sensor events
def test_new_weight_schedules_a_debounced_upload(make_controller, scheduled, pkg):
    c = make_controller()
    c._on_state_changed(event(state("80.0"), state("80.3")))
    assert [delay for delay, _ in scheduled] == [pkg.UPLOAD_DELAY_SECONDS]
    assert c._last_weight_change is not None


def test_attribute_only_change_is_ignored(make_controller, scheduled):
    c = make_controller()
    c._on_state_changed(event(state("80.3"), state("80.3")))
    assert not scheduled


def test_zero_unavailable_and_text_states_are_ignored(make_controller, scheduled):
    c = make_controller()
    for value in ("0", "-1", "unavailable", "unknown", "abc"):
        c._on_state_changed(event(state("80.0"), state(value)))
    assert not scheduled


def test_sensor_without_unit_is_skipped_with_error(make_controller, scheduled, caplog):
    c = make_controller()
    c._on_state_changed(event(state("80.0", unit=None), state("80.3", unit=None)))
    assert not scheduled
    assert "no unit_of_measurement" in caplog.text


def test_fixed_unit_overrides_a_missing_unit(make_controller, scheduled):
    c = make_controller(unit_override="kg")
    c._on_state_changed(event(state("80.0", unit=None), state("80.3", unit=None)))
    assert len(scheduled) == 1


# ------------------------------------------------------------------ restart echo
def test_restart_echo_with_same_weight_is_ignored(make_controller, scheduled):
    c = make_controller()
    c._persisted_kg = 80.3
    c._on_state_changed(event(state("unavailable"), state("80.3")))
    assert not scheduled


def test_restart_echo_without_any_known_weight_is_ignored(make_controller, scheduled):
    c = make_controller()
    c._on_state_changed(event(None, state("80.3")))
    assert not scheduled


def test_clearly_different_weight_after_restart_is_uploaded(make_controller, scheduled):
    c = make_controller()
    c._persisted_kg = 80.3
    c._on_state_changed(event(state("unavailable"), state("85.0")))
    assert len(scheduled) == 1


def test_echo_protection_ends_after_the_startup_window(make_controller, scheduled, pkg):
    c = make_controller()
    c._persisted_kg = 80.3
    c._setup_time = now() - pkg.RESTART_GRACE - dt.timedelta(minutes=1)
    c._on_state_changed(event(state("unavailable"), state("80.3")))
    assert len(scheduled) == 1


# ------------------------------------------------------------------ trigger sensor
def _trigger(c, old="11:00", new="12:53"):
    c._on_trigger_changed(
        event(state(old, "sensor.last_time", None), state(new, "sensor.last_time", None))
    )


def test_trigger_uploads_an_unchanged_weight(make_controller, scheduled, pkg):
    c = make_controller(states={"sensor.weight": state("80.3")})
    c._start_upload = MagicMock()
    _trigger(c)
    assert [delay for delay, _ in scheduled] == [pkg.UPLOAD_DELAY_SECONDS]
    scheduled[0][1](None)
    assert c._start_upload.call_args.args[0] == 80.3


def test_trigger_does_nothing_if_the_weight_sensor_reported_itself(make_controller, scheduled):
    c = make_controller(states={"sensor.weight": state("80.3")})
    c._start_upload = MagicMock()
    c._on_state_changed(event(state("80.0"), state("80.3")))
    scheduled.clear()
    _trigger(c)
    scheduled[0][1](None)
    c._start_upload.assert_not_called()


def test_trigger_attribute_only_change_and_restart_echo_are_ignored(make_controller, scheduled):
    c = make_controller(states={"sensor.weight": state("80.3")})
    _trigger(c, "12:53", "12:53")
    c._on_trigger_changed(
        event(state("unavailable", "sensor.last_time"), state("12:53", "sensor.last_time"))
    )
    assert not scheduled


@pytest.mark.parametrize(
    ("weight", "message"),
    [(state("unavailable"), "unavailable"), (state("abc"), "no valid weight"), (None, "missing")],
)
def test_trigger_with_unusable_weight_sensor_warns(
    make_controller, scheduled, caplog, weight, message
):
    c = make_controller(states={"sensor.weight": weight} if weight else {})
    c._start_upload = MagicMock()
    _trigger(c)
    scheduled[0][1](None)
    c._start_upload.assert_not_called()
    assert message in caplog.text


def test_stopping_cancels_pending_trigger_timers(make_controller, scheduled, cancelled):
    c = make_controller(states={"sensor.weight": state("80.3")})
    _trigger(c)
    c._stop_listening()
    assert len(cancelled) == 1 and not c._trigger_cancels


# ------------------------------------------------------------------ extras
def _prepare(c, kg=80.0, **raw):
    return c._prepare_extras(kg, {k: v for k, v in raw.items()})


@pytest.mark.parametrize(
    ("key", "value", "unit", "expected"),
    [
        ("fat", 20.0, "%", {"body_fat_rate": 20.0}),
        ("fat", 20.0, None, {"body_fat_rate": 20.0}),
        ("fat", 16.0, "kg", {"body_fat_rate": 20.0}),      # 16 kg of 80 kg = 20 %
        ("fat", 500.0, "kcal", {}),                        # foreign unit: skipped
        ("muscle", 50.0, "points", {}),
        ("bone", 3.2, "kg", {"bone_mass": 3.2}),
        ("bone", 3200.0, "g", {"bone_mass": 3.2}),
        ("bone", 3.2, "%", {}),                            # % makes no sense for bone mass
        ("visceral_fat", 12.0, "level", {"visceral_fat": 12.0}),
        ("fat", 200.0, "%", {}),                           # implausible: out of range
    ],
)
def test_extras_unit_rules(make_controller, key, value, unit, expected):
    extras, _ = _prepare(make_controller(), **{key: (value, unit)})
    assert extras == pytest.approx(expected, abs=0.06) if expected else extras == {}


def test_skipped_extras_are_reported_once_in_the_details(make_controller, caplog):
    _, detail = _prepare(make_controller(), fat=(500.0, "kcal"))
    assert "SKIPPED" in detail[0]
    assert "unit 'kcal' is not supported" in caplog.text


# ------------------------------------------------------------------ uploads
class FakeClient:
    def __init__(self, failures=(), **kw):
        self.failures = list(failures)
        self.calls = []
        self.creds = {"k": "v"}
        self.refresh = AsyncMock(side_effect=kw.get("refresh_error"))

    async def async_upload_weight(self, *args):
        self.calls.append(args)
        if self.failures:
            failure = self.failures.pop(0)
            if failure is not None:
                raise failure

    async def async_refresh_session(self):
        await self.refresh()


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []

    async def fake_sleep(delay):
        recorded.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    return recorded


def _upload(c, kg=85.0):
    asyncio.run(c._async_upload(kg, WHEN, kg, "kg"))


def test_successful_upload_needs_no_retry(make_controller, sleeps, notifications):
    c = make_controller()
    c.client = FakeClient()
    _upload(c)
    assert len(c.client.calls) == 1 and not sleeps and not notifications
    assert c._last_uploaded == (85.0, int(WHEN.timestamp()))


def test_transient_errors_are_retried_with_growing_delays(
    make_controller, sleeps, notifications, pkg
):
    c = make_controller()
    c.client = FakeClient([MiApiError("boom1"), MiApiError("boom2"), MiApiError("boom3")])
    _upload(c)
    assert len(c.client.calls) == 4                      # 1 attempt + 3 retries
    assert sleeps == list(pkg.UPLOAD_RETRY_DELAYS)
    assert not notifications                             # the 4th attempt worked


def test_exhausted_retries_log_an_error_and_notify(make_controller, sleeps, notifications, caplog):
    c = make_controller(language="de")
    c.client = FakeClient([MiApiError(f"boom{i}") for i in range(4)])
    _upload(c)
    assert len(c.client.calls) == 4
    assert "enter this measurement manually" in caplog.text
    assert len(notifications) == 1
    message = notifications[0]["message"]
    assert "85.00 kg" in message and "nach 4 Versuchen" in message
    assert notifications[0]["title"].startswith("Mi Fitness Weight Sync: Upload fehlgeschlagen")


def test_english_notification_text(make_controller, sleeps, notifications):
    c = make_controller(language="en")
    c.client = FakeClient([MiApiError("x")] * 4)
    _upload(c)
    assert "after 4 attempts" in notifications[0]["message"]


def test_extras_are_prepared_once_not_per_retry(make_controller, sleeps, caplog):
    c = make_controller(states={"sensor.fat": state("500", "sensor.fat", "kcal")},
                        extras={"fat": "sensor.fat"})
    c.client = FakeClient([MiApiError("x")] * 3)
    _upload(c)
    assert caplog.text.count("unit 'kcal' is not supported") == 1


def test_expired_session_is_refreshed_and_the_upload_repeated(
    make_controller, sleeps, notifications
):
    c = make_controller()
    c.client = FakeClient([MiAuthError("expired"), None])
    _upload(c)
    assert len(c.client.calls) == 2 and c.client.refresh.await_count == 1 and not notifications


def test_failed_refresh_starts_reauth_and_notifies(make_controller, sleeps, notifications):
    c = make_controller()
    c.client = FakeClient([MiAuthError("expired")], refresh_error=MiAuthError("rejected"))
    _upload(c)
    c.entry.async_start_reauth.assert_called_once()
    assert len(notifications) == 1 and "re-authentication" in notifications[0]["message"]


def test_unexpected_error_notifies_instead_of_vanishing(make_controller, sleeps, notifications):
    c = make_controller()
    c.client = FakeClient([RuntimeError("bug")])
    _upload(c)
    assert len(notifications) == 1 and "unexpected error" in notifications[0]["message"]
    assert not sleeps                                    # no pointless retry


def test_refresh_hitting_a_cloud_error_is_retried(make_controller, sleeps, notifications):
    c = make_controller()
    c.client = FakeClient([MiAuthError("expired"), None], refresh_error=MiApiError("down"))
    _upload(c)
    # first refresh fails with a cloud error -> retry later; the next attempt works
    assert sleeps and not notifications


def test_uploads_run_as_entry_background_tasks(make_controller):
    c = make_controller()
    c.entry.async_create_background_task = MagicMock(
        side_effect=lambda hass, coro, name: coro.close()
    )
    c._start_upload(80.3, WHEN, 80.3, "kg")
    assert "80.30 kg" in c.entry.async_create_background_task.call_args.kwargs["name"]


# ------------------------------------------------------------------ manual sync
@pytest.mark.parametrize(
    ("weight", "key"),
    [(None, "sync_sensor_unavailable"), (state("unavailable"), "sync_sensor_unavailable"),
     (state("abc"), "sync_sensor_not_numeric"), (state("-3"), "sync_sensor_not_positive"),
     (state("80.3", unit=None), "sync_sensor_no_unit")],
)
def test_manual_sync_reports_problems_in_the_ui(make_controller, weight, key):
    c = make_controller(states={"sensor.weight": weight} if weight else {})
    c._start_upload = MagicMock()
    with pytest.raises(Exception) as err:
        asyncio.run(c.async_manual_sync())
    assert err.value.translation_key == key
    assert err.value.translation_placeholders["entity"] == "sensor.weight"
    c._start_upload.assert_not_called()


def test_manual_sync_uploads_a_valid_weight(make_controller):
    c = make_controller(states={"sensor.weight": state("80.3", when=WHEN)})
    c._start_upload = MagicMock()
    asyncio.run(c.async_manual_sync())
    assert c._start_upload.call_args.args[:2] == (80.3, WHEN)


# ------------------------------------------------------------------ missing sensors (repairs)
def test_missing_sensor_creates_and_fixes_a_repair_issue(make_controller, issues):
    c = make_controller(states={"sensor.weight": state("80.3")})        # trigger sensor is gone
    c._async_check_sensors()
    placeholders = issues["missing_sensors_E1"]["translation_placeholders"]
    assert "sensor.last_time" in placeholders["entities"]
    c.states["sensor.last_time"] = state("12:00", "sensor.last_time", None)
    c._async_check_sensors()
    assert not issues and not c._issue_open


def test_all_sensors_present_creates_no_issue(make_controller, issues):
    c = make_controller(states={"sensor.weight": state("80.3"),
                                "sensor.last_time": state("12:00", "sensor.last_time", None)})
    c._async_check_sensors()
    assert not issues


# ------------------------------------------------------------------ unique id migration
def test_entries_without_unique_id_get_one(pkg):
    hass, entry = MagicMock(), MagicMock()
    entry.unique_id, entry.data = None, {"email": " Me@Example.com "}
    hass.config_entries.async_entry_for_domain_unique_id.return_value = None
    pkg._async_ensure_unique_id(hass, entry)
    hass.config_entries.async_update_entry.assert_called_once_with(
        entry, unique_id="me@example.com"
    )


def test_existing_or_duplicate_unique_id_is_left_alone(pkg):
    hass, entry = MagicMock(), MagicMock()
    entry.unique_id, entry.data = "x@y.z", {"email": "x@y.z"}
    pkg._async_ensure_unique_id(hass, entry)
    entry.unique_id = None
    hass.config_entries.async_entry_for_domain_unique_id.return_value = object()
    pkg._async_ensure_unique_id(hass, entry)
    hass.config_entries.async_update_entry.assert_not_called()


def test_unload_stops_listening_and_clears_the_issue(make_controller, pkg, issues):
    c = make_controller()
    c._stop_listening = MagicMock()
    entry = MagicMock(runtime_data=c, entry_id="E1")
    hass = MagicMock()
    hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    issues["missing_sensors_E1"] = {}
    assert asyncio.run(pkg.async_unload_entry(hass, entry)) is True
    c._stop_listening.assert_called_once()
    assert not issues
