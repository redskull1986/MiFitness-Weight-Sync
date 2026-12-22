"""Small builders for fake Home Assistant states and events."""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace as NS


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def state(value, entity_id="sensor.weight", unit="kg", when=None):
    attrs = {"unit_of_measurement": unit} if unit else {}
    return NS(state=value, entity_id=entity_id, attributes=attrs,
              last_changed=when or now() + dt.timedelta(seconds=1))


def event(old, new):
    return NS(data={"old_state": old, "new_state": new})
