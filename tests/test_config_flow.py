"""Config-flow logic that does not need the real Home Assistant flow machinery."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("voluptuous")

from homeassistant.data_entry_flow import AbortFlow  # noqa: E402  (the test stand-in)

from custom_components.mi_fitness_sync.config_flow import MiFitnessSyncFlowHandler  # noqa: E402

CREDS = {"userId": "1", "serviceToken": "t", "deviceId": "d", "region": "de"}


def _flow(**form):
    flow = MiFitnessSyncFlowHandler()
    flow.hass = MagicMock()
    flow.hass.configured_unique_ids = set()
    flow.hass.config_entries.async_reload = AsyncMock()
    flow._creds = dict(CREDS)
    flow._form = {"email": "Me@Example.com", "password": "secret", "region": "de", **form}
    flow._pending_login = dict(flow._form)
    return flow


def _entry(unique_id="me@example.com", **data):
    return NS(entry_id="E1", unique_id=unique_id,
              data={"email": "me@example.com", "region": "de", "credentials": {"old": 1}, **data})


# ------------------------------------------------------------------ new setup
def test_new_setup_claims_the_account_forgets_the_password_and_shows_the_sensor_step():
    flow = _flow()
    result = asyncio.run(flow._finish_reauth_or_continue())
    assert result["step_id"] == "sensor"
    assert flow.unique_id == "me@example.com"
    assert "password" not in flow._form and "password" not in flow._pending_login


def test_setup_of_an_already_configured_account_is_rejected():
    flow = _flow()
    flow.hass.configured_unique_ids = {"me@example.com"}
    with pytest.raises(AbortFlow) as err:
        asyncio.run(flow._finish_reauth_or_continue())
    assert err.value.reason == "already_configured"


def test_sensor_and_metrics_steps_store_unit_trigger_and_extras():
    flow = _flow()
    form = asyncio.run(flow.async_step_sensor(
        {"weight_entity": "sensor.w", "weight_unit": "lb", "trigger_entity": "sensor.t"}))
    assert form["step_id"] == "metrics"
    created = asyncio.run(flow.async_step_metrics({"fat": "sensor.fat", "bone": ""}))
    data = created["data"]
    assert data["weight_entity"] == "sensor.w" and data["weight_unit"] == "lb"
    assert data["trigger_entity"] == "sensor.t"
    assert data["extra_entities"] == {"fat": "sensor.fat"}      # empty fields are dropped
    assert data["credentials"] == CREDS and "password" not in data


def test_trigger_and_unit_are_optional_in_the_setup():
    flow = _flow()
    asyncio.run(flow.async_step_sensor({"weight_entity": "sensor.w"}))
    data = asyncio.run(flow.async_step_metrics({}))["data"]
    assert data["weight_unit"] == "auto" and "trigger_entity" not in data
    assert "extra_entities" not in data


# ------------------------------------------------------------------ reauth
def test_reauth_updates_the_credentials_and_reloads():
    flow = _flow()
    entry = flow._stub_target = flow._account_entry = _entry()
    result = asyncio.run(flow._finish_reauth_or_continue())
    assert result == {"type": "abort", "reason": "reauth_successful"}
    new_data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert new_data["credentials"] == CREDS
    flow.hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


def test_reauth_with_a_different_account_is_rejected():
    flow = _flow(email="other@example.com")
    flow._stub_target = flow._account_entry = _entry()
    with pytest.raises(AbortFlow) as err:
        asyncio.run(flow._finish_reauth_or_continue())
    assert err.value.reason == "unique_id_mismatch"
    flow.hass.config_entries.async_update_entry.assert_not_called()


def test_reauth_adopts_the_unique_id_of_a_legacy_entry():
    flow = _flow()
    flow._account_entry = _entry(unique_id=None)
    flow._stub_target = NS(unique_id="me@example.com")           # what HA compares against
    asyncio.run(flow._finish_reauth_or_continue())
    first_call = flow.hass.config_entries.async_update_entry.call_args_list[0]
    assert first_call.kwargs == {"unique_id": "me@example.com"}


# ------------------------------------------------------------------ reconfigure
def test_reconfigure_changes_the_region_and_leaves_the_reload_to_the_update_listener():
    flow = _flow(region="us")
    flow._stub_target = flow._account_entry = _entry()
    flow._is_reconfigure = True
    result = asyncio.run(flow._finish_reauth_or_continue())
    assert result["reason"] == "reconfigure_successful"
    new_data = flow.hass.config_entries.async_update_entry.call_args.kwargs["data"]
    assert new_data["region"] == "us"
    # region changed -> the running entry's update listener reloads; no second reload here
    flow.hass.config_entries.async_reload.assert_not_awaited()


def test_reconfigure_with_only_new_credentials_reloads_explicitly():
    flow = _flow(email="me@example.com", region="de")
    flow._stub_target = flow._account_entry = _entry()
    flow._is_reconfigure = True
    asyncio.run(flow._finish_reauth_or_continue())
    flow.hass.config_entries.async_reload.assert_awaited_once()


def test_reconfigure_reloads_an_entry_that_is_not_loaded():
    flow = _flow(region="us")                      # region changes, but nobody listens
    entry = _entry()
    entry.state = NS(value="setup_error")
    flow._stub_target = flow._account_entry = entry
    flow._is_reconfigure = True
    asyncio.run(flow._finish_reauth_or_continue())
    flow.hass.config_entries.async_reload.assert_awaited_once()


def test_reconfigure_cannot_switch_to_another_account():
    flow = _flow(email="other@example.com")
    flow._stub_target = flow._account_entry = _entry()
    flow._is_reconfigure = True
    with pytest.raises(AbortFlow):
        asyncio.run(flow._finish_reauth_or_continue())


def test_reconfigure_form_is_prefilled_from_the_entry():
    flow = _flow()
    flow._stub_target = _entry(region="us")
    form = asyncio.run(flow.async_step_reconfigure())
    assert form["step_id"] == "reconfigure"
    assert form["placeholders"]["email"] == "me@example.com"


# ------------------------------------------------------------------ password handling
def test_removing_the_flow_drops_every_password_copy():
    flow = _flow()
    flow._client = MagicMock()
    flow.async_remove()
    assert "password" not in flow._form and "password" not in flow._pending_login
    flow._client.clear_challenge.assert_called_once()
