"""Mi Fitness Weight Sync: mirror a HA weight sensor into Mi Fitness."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, STATE_UNAVAILABLE, STATE_UNKNOWN, Platform
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_EXTRA_ENTITIES,
    CONF_TRIGGER_ENTITY,
    CONF_WEIGHT_ENTITY,
    CONF_WEIGHT_UNIT,
    DOMAIN,
    EXTRA_METRICS,
    MASS_UNITS,
    METRIC_BOUNDS,
    RATE_METRICS,
    UPLOAD_DELAY_SECONDS,
    to_kg,
)
from .mi_account import MiApiError, MiAuthError, MiFitnessClient

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BUTTON]

# after a (re)start the weight sensor often comes back from unavailable/unknown
# with a fresh last_changed (restored/reconnected state); within this window such
# a value is not a new measurement if it equals the last known weight (or if no
# earlier weight is known at all)
RESTART_GRACE = timedelta(minutes=10)
STORAGE_VERSION = 1

# the same weight uploaded again within this many seconds is not a new measurement
DUPLICATE_WINDOW_SECONDS = 60

# trigger sensor: it counts as "the weight sensor itself reported this
# measurement" if the weight state changed this many seconds before/after it
TRIGGER_WEIGHT_WINDOW = 30.0

# transient Mi cloud errors (network, rate limit, 5xx): retry up to 3 times
# after these delays (seconds), i.e. 4 attempts in total
UPLOAD_RETRY_DELAYS = (30, 120, 300)


class UploadLostError(Exception):
    """A measurement cannot be uploaded and retrying would not help."""


def _missing_sensors_issue_id(entry: ConfigEntry) -> str:
    return f"missing_sensors_{entry.entry_id}"


def _store_key(entry: ConfigEntry) -> str:
    # holds the last weight the sensor reported; the name "last_upload" is kept
    # so that data stored by earlier versions is still found
    return f"{DOMAIN}.{entry.entry_id}.last_upload"

type MiFitnessConfigEntry = ConfigEntry[WeightSyncController]

class WeightSyncController:
    """Listens for weight sensor changes and uploads them to Mi Fitness."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.client = MiFitnessClient(
            async_get_clientsession(hass), entry.data["credentials"]
        )
        self._unsub: CALLBACK_TYPE | None = None
        # optional trigger sensor (a change = new measurement, even with an
        # unchanged weight)
        self._trigger_unsub: CALLBACK_TYPE | None = None
        self._trigger_cancels: set[CALLBACK_TYPE] = set()
        self._last_weight_change: float | None = None
        self._issue_open = False
        # uploads run strictly one after another; a running request is never
        # cancelled (the server may already have processed it)
        self._upload_lock = asyncio.Lock()
        self._last_uploaded: tuple[float, int] | None = None
        self._upload_count = 0
        self._debounce_cancel: CALLBACK_TYPE | None = None
        self._setup_time: datetime = dt_util.utcnow()
        self._baseline: tuple[float, datetime] | None = None
        # last weight the sensor reported, persisted so it survives a restart
        self._store: Store = Store(hass, STORAGE_VERSION, _store_key(entry))
        self._persisted_kg: float | None = None
        self._pending: tuple[float, datetime, float, str | None] | None = None
        self._last_value: float | None = None
        self._last_time = 0.0
        self._extra_entities: dict[str, str] = entry.data.get(CONF_EXTRA_ENTITIES, {})
        # snapshot of the entry data to detect credentials-only updates
        # (token rotation) in the update listener
        self.entry_snapshot: dict[str, Any] = dict(entry.data)

    def _async_persist_creds(self) -> None:
        """Store rotated session credentials in the config entry.

        async_refresh_session only updates the in-memory creds; without
        this, a HA restart would reload the stale (rotated) tokens and a
        rotated passToken would force a full re-login.
        """
        creds = dict(self.client.creds)
        if creds == self.entry.data.get("credentials"):
            return
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, "credentials": creds}
        )

    async def async_setup(self) -> None:
        # validate session once; try refresh if expired
        try:
            await self.client.async_verify()
        except MiAuthError:
            try:
                await self.client.async_refresh_session()
                self._async_persist_creds()
                await self.client.async_verify()
            except MiAuthError as err:
                # HA puts the entry in an error state and starts the reauth
                # flow itself; unlike ConfigEntryNotReady there are no
                # periodic setup retries while the user solves captcha/OTP
                raise ConfigEntryAuthFailed(
                    f"Mi Fitness session invalid, please re-authenticate: {err}"
                ) from err
            except MiApiError as err:
                # the refresh/verify itself hit a temporary cloud problem;
                # a sibling "except MiApiError" below would NOT catch this
                raise ConfigEntryNotReady(f"Mi cloud not reachable: {err}") from err
        except MiApiError as err:
            # cloud overloaded/unreachable: temporary, retry without reauth
            raise ConfigEntryNotReady(f"Mi cloud not reachable: {err}") from err

        entity = self.entry.data[CONF_WEIGHT_ENTITY]

        stored = await self._store.async_load()
        if isinstance(stored, dict) and isinstance(stored.get("kg"), (int, float)):
            self._persisted_kg = float(stored["kg"])

        # baseline: the state present at (re)start must not be re-synced
        self._setup_time = dt_util.utcnow()
        baseline = self.hass.states.get(entity)
        self._baseline = None
        if baseline is not None and baseline.state not in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        ):
            try:
                self._baseline = (
                    float(baseline.state),
                    baseline.last_changed or dt_util.utcnow(),
                )
            except (TypeError, ValueError):
                self._baseline = None

        self._unsub = async_track_state_change_event(
            self.hass, [entity], self._on_state_changed
        )
        trigger = self.entry.data.get(CONF_TRIGGER_ENTITY)
        if trigger and trigger != entity:
            self._trigger_unsub = async_track_state_change_event(
                self.hass, [trigger], self._on_trigger_changed
            )
        self.entry.async_on_unload(self._stop_listening)
        # sensors of other integrations may load after this one: check once
        # Home Assistant has fully started
        self.entry.async_on_unload(async_at_started(self.hass, self._async_check_sensors))

    @callback
    def _async_check_sensors(self, _hass: HomeAssistant | None = None) -> None:
        """Show a repair issue while a configured sensor does not exist."""
        entity_ids = [self.entry.data[CONF_WEIGHT_ENTITY]]
        if trigger := self.entry.data.get(CONF_TRIGGER_ENTITY):
            entity_ids.append(trigger)
        entity_ids.extend(self._extra_entities.values())
        missing = [e for e in entity_ids if self.hass.states.get(e) is None]
        issue_id = _missing_sensors_issue_id(self.entry)
        if missing:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="missing_sensors",
                translation_placeholders={"entities": ", ".join(missing)},
            )
            self._issue_open = True
        elif self._issue_open:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self._issue_open = False

    @callback
    def _stop_listening(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        if self._trigger_unsub:
            self._trigger_unsub()
            self._trigger_unsub = None
        for cancel in list(self._trigger_cancels):
            cancel()
        self._trigger_cancels.clear()
        if self._debounce_cancel:
            self._debounce_cancel()
            self._debounce_cancel = None

    @callback
    def _on_state_changed(self, event: Event[EventStateChangedData]) -> None:
        if self._issue_open:
            self._async_check_sensors()
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if old_state is not None and old_state.state == new_state.state:
            # only attributes changed (last_changed stays the same): that is
            # not a new measurement and would re-upload the old weight
            return
        try:
            value = float(new_state.state)
        except (TypeError, ValueError):
            return
        if value <= 0:
            return

        when: datetime = new_state.last_changed or dt_util.utcnow()
        # ignore restored/stale states from before this (re)start: a restart
        # must never trigger a sync (would create duplicate entries)
        if when < self._setup_time:
            return
        if (
            self._baseline is not None
            and value == self._baseline[0]
            and when == self._baseline[1]
        ):
            self._baseline = None
            return

        unit = self._resolve_weight_unit(
            new_state.entity_id, new_state.attributes.get("unit_of_measurement")
        )
        if unit is None:
            return
        kg = round(to_kg(value, unit), 2)
        self._last_weight_change = time.monotonic()

        # restart/reconnect echo: right after (re)start the sensor returns from
        # unavailable/unknown (or appears new) with a fresh last_changed. That is
        # not a new measurement if it shows the weight seen last time - or if no
        # earlier weight is known at all (then we cannot tell, so do not upload).
        came_back = old_state is None or old_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        known_kg = self._persisted_kg
        in_grace = dt_util.utcnow() - self._setup_time < RESTART_GRACE
        _LOGGER.debug(
            "Weight update from %s: %s -> %s (last_changed %s, last known %s kg, "
            "came_back=%s, in_startup_window=%s)",
            new_state.entity_id,
            old_state.state if old_state is not None else None,
            new_state.state,
            when.isoformat(),
            known_kg,
            came_back,
            in_grace,
        )
        is_echo = (
            came_back
            and in_grace
            and (known_kg is None or abs(kg - known_kg) < 0.01)
        )
        self._remember_seen_weight(kg)
        if is_echo:
            _LOGGER.info(
                "Ignoring %.2f kg from %s: the sensor came back right after a "
                "restart or reconnect (last known weight: %s kg), not a new measurement",
                kg,
                new_state.entity_id,
                known_kg,
            )
            return

        now = time.monotonic()
        if (
            self._last_value is not None
            and abs(kg - self._last_value) < 0.01
            and now - self._last_time < DUPLICATE_WINDOW_SECONDS
        ):
            return

        # debounce: wait UPLOAD_DELAY_SECONDS before uploading so that
        # quickly following updates (e.g. scale stabilization) are merged
        self._pending = (kg, when, value, unit)
        if self._debounce_cancel:
            self._debounce_cancel()
            self._debounce_cancel = None
        self._debounce_cancel = async_call_later(
            self.hass, UPLOAD_DELAY_SECONDS, self._async_debounced_upload
        )

    @callback
    def _on_trigger_changed(self, event: Event[EventStateChangedData]) -> None:
        """The optional trigger sensor changed: a new measurement happened.

        Needed for a weight identical to the previous one, which produces no
        state change of the weight sensor itself.
        """
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or new_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return
        if old_state is not None and old_state.state == new_state.state:
            return  # attribute-only change, not a new measurement
        when: datetime = new_state.last_changed or dt_util.utcnow()
        if when < self._setup_time:
            return
        came_back = old_state is None or old_state.state in (
            STATE_UNAVAILABLE,
            STATE_UNKNOWN,
        )
        if came_back and dt_util.utcnow() - self._setup_time < RESTART_GRACE:
            _LOGGER.info(
                "Ignoring trigger sensor %s: it came back right after a restart or "
                "reconnect, not a new measurement",
                new_state.entity_id,
            )
            return

        trigger_time = time.monotonic()
        holder: dict[str, Any] = {}

        @callback
        def _fire(_now: datetime) -> None:
            self._trigger_cancels.discard(holder["cancel"])
            self._async_trigger_fire(new_state.entity_id, trigger_time, when)

        # wait like the debounce does: the weight sensor may still update
        holder["cancel"] = async_call_later(self.hass, UPLOAD_DELAY_SECONDS, _fire)
        self._trigger_cancels.add(holder["cancel"])

    @callback
    def _async_trigger_fire(
        self, trigger_entity: str, trigger_time: float, when: datetime
    ) -> None:
        if (
            self._last_weight_change is not None
            and self._last_weight_change >= trigger_time - TRIGGER_WEIGHT_WINDOW
        ):
            _LOGGER.debug(
                "Trigger sensor %s: the weight sensor reported this measurement "
                "itself, nothing to do",
                trigger_entity,
            )
            return
        entity = self.entry.data[CONF_WEIGHT_ENTITY]
        state = self.hass.states.get(entity)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            _LOGGER.warning(
                "Trigger sensor %s changed, but the weight sensor %s is %s: "
                "nothing uploaded",
                trigger_entity,
                entity,
                "missing" if state is None else state.state,
            )
            return
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            value = 0.0
        if value <= 0:
            _LOGGER.warning(
                "Trigger sensor %s changed, but the weight sensor %s has no valid "
                "weight (%r): nothing uploaded",
                trigger_entity,
                entity,
                state.state,
            )
            return
        unit = self._resolve_weight_unit(entity, state.attributes.get("unit_of_measurement"))
        if unit is None:
            return
        kg = round(to_kg(value, unit), 2)
        if (
            self._last_value is not None
            and abs(kg - self._last_value) < 0.01
            and time.monotonic() - self._last_time < DUPLICATE_WINDOW_SECONDS
        ):
            _LOGGER.debug(
                "Trigger sensor %s: %.2f kg was uploaded a moment ago, skipped",
                trigger_entity,
                kg,
            )
            return
        _LOGGER.info(
            "Trigger sensor %s reported a new measurement; uploading the unchanged "
            "weight %.2f kg",
            trigger_entity,
            kg,
        )
        self._start_upload(kg, when, value, unit)

    def _remember_seen_weight(self, kg: float) -> None:
        """Persist the last weight the sensor reported (survives restarts)."""
        if self._persisted_kg is not None and abs(kg - self._persisted_kg) < 0.001:
            return
        self._persisted_kg = kg
        self._store.async_delay_save(lambda: {"kg": kg}, 1)

    def _resolve_weight_unit(self, entity_id: str, sensor_unit: str | None) -> str | None:
        """Unit to interpret the weight value in, or None if it is unknown.

        A configured unit override wins. A sensor without unit_of_measurement
        is skipped (guessing kg could upload a wrong weight).
        """
        override = self.entry.data.get(CONF_WEIGHT_UNIT)
        if override and override != "auto":
            return override
        unit = (sensor_unit or "").strip()
        if not unit:
            _LOGGER.error(
                "Weight sensor %s has no unit_of_measurement, measurement skipped. "
                "Give the sensor a unit or set a fixed weight unit in the "
                "integration options",
                entity_id,
            )
            return None
        return unit

    @callback
    def _async_debounced_upload(self, _now: Any) -> None:
        self._debounce_cancel = None
        if self._pending is None:
            return
        kg, when, raw_value, raw_unit = self._pending
        self._pending = None
        self._start_upload(kg, when, raw_value, raw_unit)

    def _start_upload(
        self, kg: float, when: datetime, raw_value: float | None, raw_unit: str | None
    ) -> None:
        # background task: it may wait minutes for a retry and must neither
        # block Home Assistant's shutdown nor startup; the config entry cancels
        # it automatically when it is unloaded
        self.entry.async_create_background_task(
            self.hass,
            self._async_upload(kg, when, raw_value, raw_unit),
            name=f"{DOMAIN} upload {kg:.2f} kg",
        )

    async def async_manual_sync(self) -> None:
        """Manually upload the current weight (used by the sync button).

        Problems are raised as HomeAssistantError so that the user sees them in
        the UI right after pressing the button (not only in the log).
        """
        entity = self.entry.data[CONF_WEIGHT_ENTITY]
        state = self.hass.states.get(entity)

        def _error(key: str, state_text: str) -> HomeAssistantError:
            return HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key=key,
                translation_placeholders={"entity": entity, "state": state_text},
            )

        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            raise _error("sync_sensor_unavailable", "missing" if state is None else state.state)
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            raise _error("sync_sensor_not_numeric", state.state) from None
        if value <= 0:
            raise _error("sync_sensor_not_positive", state.state)
        unit = self._resolve_weight_unit(
            entity, state.attributes.get("unit_of_measurement")
        )
        if unit is None:
            raise _error("sync_sensor_no_unit", state.state)
        kg = round(to_kg(value, unit), 2)
        when = state.last_changed or dt_util.utcnow()
        raw_value, raw_unit = value, unit
        # cancel any pending debounced upload, we sync right now
        if self._debounce_cancel:
            self._debounce_cancel()
            self._debounce_cancel = None
        self._start_upload(kg, when, raw_value, raw_unit)

    def _async_collect_extras(self) -> dict[str, tuple[float, str | None]]:
        """Read current values of the optional body-composition sensors."""
        extras: dict[str, tuple[float, str | None]] = {}
        for key, entity_id in self._extra_entities.items():
            state = self.hass.states.get(entity_id)
            if state is None:
                _LOGGER.warning(
                    "Extra sensor %s (%s) does not exist, value skipped", entity_id, key
                )
                continue
            if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                _LOGGER.warning(
                    "Extra sensor %s (%s) is %s, value skipped",
                    entity_id, key, state.state,
                )
                continue
            try:
                value = float(state.state)
            except (TypeError, ValueError):
                _LOGGER.warning(
                    "Extra sensor %s (%s) has a non-numeric state %r, value skipped",
                    entity_id, key, state.state,
                )
                continue
            if not value > 0:
                _LOGGER.warning(
                    "Extra sensor %s (%s) reports %s (must be greater than 0), "
                    "value skipped",
                    entity_id, key, state.state,
                )
                continue
            extras[key] = (value, state.attributes.get("unit_of_measurement"))
        return extras

    async def _async_upload(
        self,
        kg: float,
        when: datetime,
        raw_weight: float | None = None,
        raw_unit: str | None = None,
    ) -> None:
        """Upload one measurement: queue behind running uploads, retry on errors."""
        ts = int(when.timestamp())
        # collect the extra body values once: a retry minutes later must not
        # pick up the values of a newer measurement
        extras, detail = self._prepare_extras(kg, self._async_collect_extras())
        attempts = len(UPLOAD_RETRY_DELAYS) + 1
        for attempt in range(1, attempts + 1):
            if attempt > 1 and self._last_uploaded == (kg, ts):
                _LOGGER.debug(
                    "Retry of %.2f kg not needed, the measurement was uploaded meanwhile",
                    kg,
                )
                return
            generation = self._upload_count
            async with self._upload_lock:
                if self._upload_count != generation and self._last_uploaded == (kg, ts):
                    _LOGGER.debug(
                        "Skipping duplicate upload of %.2f kg (same measurement was "
                        "just uploaded by a concurrent request)",
                        kg,
                    )
                    return
                # the lock is released while waiting for the next attempt, so
                # newer measurements are not blocked by a retrying one
                try:
                    error = await self._async_upload_locked(
                        kg, when, raw_weight, raw_unit, extras, detail
                    )
                except UploadLostError as lost:
                    _LOGGER.error(
                        "The measurement of %.2f kg (%s) was not uploaded to Mi "
                        "Fitness: %s. Please enter it manually in the Mi Fitness app.",
                        kg,
                        dt_util.as_local(when).strftime("%Y-%m-%d %H:%M"),
                        lost,
                    )
                    self._notify_upload_failed(kg, when, str(lost))
                    return
            if error is None:
                return
            if attempt == attempts:
                _LOGGER.error(
                    "Could not upload %.2f kg (%s) to Mi Fitness after %d attempts "
                    "(last error: %s). Please enter this measurement manually in "
                    "the Mi Fitness app.",
                    kg,
                    dt_util.as_local(when).strftime("%Y-%m-%d %H:%M"),
                    attempts,
                    error,
                )
                self._notify_upload_failed(kg, when, str(error), attempts)
                return
            delay = UPLOAD_RETRY_DELAYS[attempt - 1]
            _LOGGER.warning(
                "Mi cloud error while uploading %.2f kg (attempt %d of %d): %s - "
                "retrying in %d s",
                kg,
                attempt,
                attempts,
                error,
                delay,
            )
            await asyncio.sleep(delay)

    def _notify_upload_failed(
        self, kg: float, when: datetime, reason: str, attempts: int | None = None
    ) -> None:
        """Persistent notification: the user has to enter this measurement manually."""
        when_text = dt_util.as_local(when).strftime("%Y-%m-%d %H:%M")
        if str(self.hass.config.language).startswith("de"):
            title = "Mi Fitness Weight Sync: Upload fehlgeschlagen"
            tries = f" nach {attempts} Versuchen" if attempts else ""
            message = (
                f"Die Messung **{kg:.2f} kg** vom **{when_text}** konnte{tries} "
                f"nicht zu Mi Fitness hochgeladen werden (Grund: {reason}). "
                "Bitte trage sie manuell in der Mi-Fitness-App nach."
            )
        else:
            title = "Mi Fitness Weight Sync: upload failed"
            tries = f" after {attempts} attempts" if attempts else ""
            message = (
                f"The measurement of **{kg:.2f} kg** from **{when_text}** could "
                f"not be uploaded to Mi Fitness{tries} (reason: {reason}). "
                "Please enter it manually in the Mi Fitness app."
            )
        persistent_notification.async_create(
            self.hass,
            message,
            title=title,
            notification_id=(
                f"{DOMAIN}_upload_failed_{self.entry.entry_id}_{int(when.timestamp())}"
            ),
        )

    def _prepare_extras(
        self, kg: float, raw_extras: dict[str, tuple[float, str | None]]
    ) -> tuple[dict[str, float], list[str]]:
        """Convert the raw extra sensor readings to what Mi expects.

        Runs once per measurement (not per retry) so that skipped values are
        reported only once. Returns (cloud fields, human readable details).
        """
        extras: dict[str, float] = {}
        detail: list[str] = []
        for key, (value, unit) in raw_extras.items():
            if key not in EXTRA_METRICS:
                continue
            # Mi's *_rate keys expect PERCENTAGES (Mi derives the kg display
            # from weight itself). Convert mass-based sensor readings to %.
            unit_name = (unit or "").strip()
            is_mass_unit = unit_name.lower() in MASS_UNITS
            original = value
            # only % (or no unit) and mass units make sense for the rate
            # metrics, only mass units (or no unit) for bone mass; anything
            # else (kcal, points, ...) would be uploaded as a wrong value
            if not is_mass_unit and (
                (key in RATE_METRICS and unit_name not in ("", "%"))
                or (key == "bone" and unit_name != "")
            ):
                expected = (
                    f"% or a mass unit ({', '.join(MASS_UNITS)})"
                    if key in RATE_METRICS
                    else f"a mass unit ({', '.join(MASS_UNITS)})"
                )
                _LOGGER.warning(
                    "Skipping %s reading %s: unit '%s' is not supported (expected %s)",
                    key,
                    original,
                    unit_name,
                    expected,
                )
                detail.append(f"{key}: {original}{unit_name} -> SKIPPED (unsupported unit)")
                continue
            if key in RATE_METRICS and is_mass_unit:
                if kg > 0:
                    value = round(to_kg(value, unit) / kg * 100, 1)
                    detail.append(f"{key}: {original}{unit or ''} -> {value}% (auto)")
                else:
                    detail.append(f"{key}: {original}{unit or ''} -> {value} (no weight)")
            elif is_mass_unit:
                # absolute mass metric (e.g. bone mass): Mi expects kg
                value = round(to_kg(value, unit), 2)
                detail.append(f"{key}: {original}{unit or ''} -> {value} kg (auto)")
            else:
                detail.append(f"{key}: {value}{unit or ''} (as-is)")
            lo, hi = METRIC_BOUNDS.get(key, (0.0, float("inf")))
            if not (lo <= value <= hi):
                _LOGGER.warning(
                    "Skipping implausible %s reading %s%s (allowed %.0f-%.0f)",
                    key,
                    original,
                    unit or '',
                    lo,
                    hi,
                )
                detail.append(f"{key}: {original}{unit or ''} -> SKIPPED (out of range {lo}-{hi})")
                continue
            extras[EXTRA_METRICS[key]] = value
        return extras, detail

    async def _async_upload_locked(
        self,
        kg: float,
        when: datetime,
        raw_weight: float | None = None,
        raw_unit: str | None = None,
        extras: dict[str, float] | None = None,
        detail: list[str] | None = None,
    ) -> MiApiError | None:
        """One upload attempt. Returns the MiApiError if a retry makes sense."""
        extras = extras or {}
        detail = detail or []
        # last_changed and utcnow() are UTC-aware, so utcoffset() would
        # always be 0 and Mi Fitness would store the wrong zone. Convert
        # to HA's local timezone first (same instant, local wall clock).
        local_when = dt_util.as_local(when)
        tz_offset = int(local_when.utcoffset().total_seconds()) if local_when.utcoffset() else 0
        tz_units = int(tz_offset / 900)
        ts = int(when.timestamp())
        for attempt in (0, 1):
            try:
                await self.client.async_upload_weight(kg, ts, tz_units, tz_offset, extras)
            except MiAuthError as err:
                if attempt == 0:
                    _LOGGER.debug("Mi upload failed (%s), refreshing session", err)
                    try:
                        await self.client.async_refresh_session()
                        self._async_persist_creds()
                        continue
                    except MiAuthError as refresh_err:
                        _LOGGER.error(
                            "Mi session refresh failed, please re-authenticate: %s",
                            refresh_err,
                        )
                        self.hass.async_create_task(
                            self.entry.async_start_reauth(self.hass)
                        )
                        raise UploadLostError(
                            f"the Mi session expired and re-authentication is "
                            f"required ({refresh_err})"
                        ) from refresh_err
                    except MiApiError as refresh_err:
                        # temporary cloud problem while refreshing: tokens may
                        # still be fine, do NOT re-authenticate
                        _LOGGER.debug(
                            "Mi cloud API error during session refresh: %s", refresh_err
                        )
                        return refresh_err
                _LOGGER.error("Could not upload weight to Mi Fitness: %s", err)
                self.hass.async_create_task(
                    self.entry.async_start_reauth(self.hass)
                )
                raise UploadLostError(
                    f"Mi Fitness rejected the login, re-authentication is required ({err})"
                ) from err
            except MiApiError as err:
                # rate limit / 5xx / network: tokens are fine, do NOT
                # re-authenticate; the caller retries
                return err
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("Unexpected error uploading weight to Mi Fitness")
                raise UploadLostError(f"unexpected error: {err!r}") from err
            self._last_value = kg
            self._last_time = time.monotonic()
            self._last_uploaded = (kg, ts)
            self._upload_count += 1
            _LOGGER.debug("Uploaded weight %.2f kg (+%d extras) to Mi Fitness", kg, len(extras))
            if _LOGGER.isEnabledFor(logging.DEBUG):
                weight_info = "n/a"
                if raw_weight is not None:
                    override = self.entry.data.get(CONF_WEIGHT_UNIT)
                    unit_mode = "fixed unit" if override and override != "auto" else "auto"
                    weight_info = f"{raw_weight}{raw_unit or ''} -> {kg} kg ({unit_mode})"
                _LOGGER.debug(
                    "Mi upload details: time=%s, weight=%s, extras: %s",
                    local_when.isoformat(),
                    weight_info,
                    "; ".join(detail) if detail else "none",
                )
            return


def _async_ensure_unique_id(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Entries created before the unique_id fix have none; add it (reauth needs it)."""
    email = (entry.data.get(CONF_EMAIL) or "").strip().lower()
    if entry.unique_id or not email:
        return
    if hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, email) is not None:
        # another entry already uses this account; leave this one alone
        return
    hass.config_entries.async_update_entry(entry, unique_id=email)


async def async_setup_entry(hass: HomeAssistant, entry: MiFitnessConfigEntry) -> bool:
    _async_ensure_unique_id(hass, entry)
    controller = WeightSyncController(hass, entry)
    await controller.async_setup()
    entry.runtime_data = controller

    # reload the entry when its options (sensor selection) change so that
    # new entity selections take effect immediately
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def _without_credentials(data: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in data.items() if k != "credentials"}


async def _async_update_listener(hass: HomeAssistant, entry: MiFitnessConfigEntry) -> None:
    controller = getattr(entry, "runtime_data", None)
    if controller is not None:
        snapshot = getattr(controller, "entry_snapshot", None)
        if (
            snapshot is not None
            and _without_credentials(entry.data) == _without_credentials(snapshot)
        ):
            # token rotation only: the running controller already uses the
            # fresh credentials, a reload would interrupt the upload retry
            controller.entry_snapshot = dict(entry.data)
            return
        controller.entry_snapshot = dict(entry.data)
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete the persisted last-upload data together with the entry."""
    await Store(hass, STORAGE_VERSION, _store_key(entry)).async_remove()
    ir.async_delete_issue(hass, DOMAIN, _missing_sensors_issue_id(entry))


async def async_unload_entry(hass: HomeAssistant, entry: MiFitnessConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        controller = entry.runtime_data
        controller._stop_listening()
        ir.async_delete_issue(hass, DOMAIN, _missing_sensors_issue_id(entry))
    return unload_ok
