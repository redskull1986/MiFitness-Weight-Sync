"""Diagnostics for Mi Fitness Weight Sync (Settings -> ... -> Download diagnostics).

Everything that identifies the account or allows access to it is redacted:
e-mail, user ids, device id and every token of the stored credentials.
"""
from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from . import MiFitnessConfigEntry
from .const import CONF_EXTRA_ENTITIES, CONF_TRIGGER_ENTITY, CONF_WEIGHT_ENTITY

TO_REDACT = {
    "email",
    "unique_id",
    "title",
    "credentials",
    "userId",
    "cUserId",
    "deviceId",
    "ssecurity",
    "serviceToken",
    "passToken",
    "password",
}


REDACTED = "**REDACTED**"


def _redact(data: Any) -> Any:
    """Copy of data with the value of every TO_REDACT key replaced.

    (Small local helper instead of homeassistant.components.diagnostics, so the
    integration needs no dependency on that component.)
    """
    if isinstance(data, dict):
        return {
            key: REDACTED if key in TO_REDACT else _redact(value)
            for key, value in data.items()
        }
    if isinstance(data, (list, tuple)):
        return [_redact(item) for item in data]
    return data


def _state_summary(hass: HomeAssistant, entity_id: str | None) -> dict[str, Any] | None:
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is None:
        return {"entity_id": entity_id, "exists": False}
    return {
        "entity_id": entity_id,
        "exists": True,
        "state": state.state,
        "unit_of_measurement": state.attributes.get("unit_of_measurement"),
        "last_changed": state.last_changed.isoformat(),
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: MiFitnessConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a config entry."""
    controller = entry.runtime_data
    data = dict(entry.data)
    credentials = data.get("credentials") or {}
    extras = data.get(CONF_EXTRA_ENTITIES) or {}
    return {
        "entry": _redact(
            {
                "title": entry.title,
                "unique_id": entry.unique_id,
                "version": entry.version,
                "data": data,
                "options": dict(entry.options),
            }
        ),
        # region and the *names* of the stored credential fields help to see
        # whether a login is complete, without revealing any value
        "region": credentials.get("region"),
        "credential_fields": sorted(k for k, v in credentials.items() if v),
        "sensors": {
            "weight": _state_summary(hass, data.get(CONF_WEIGHT_ENTITY)),
            "trigger": _state_summary(hass, data.get(CONF_TRIGGER_ENTITY)),
            "extras": {key: _state_summary(hass, ent) for key, ent in extras.items()},
        },
        "runtime": {
            "last_uploaded_kg": controller._last_value,
            "last_known_kg": controller._persisted_kg,
            "last_uploaded": list(controller._last_uploaded)
            if controller._last_uploaded
            else None,
            "upload_count": controller._upload_count,
        },
    }
