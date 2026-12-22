"""Config flow: Mi login (with captcha) + weight sensor selection."""
from __future__ import annotations

import base64
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_EXTRA_ENTITIES,
    CONF_REGION,
    CONF_WEIGHT_ENTITY,
    CONF_TRIGGER_ENTITY,
    CONF_WEIGHT_UNIT,
    DOMAIN,
    EXTRA_METRICS,
    MASS_UNITS,
    REGION_LABELS,
)
from . import _without_credentials
from .mi_account import MiApiError, MiAuthError, MiFitnessClient, resolve_region


def _metrics_schema(current: dict | None = None) -> dict:
    current = current or {}
    fields: dict = {}
    for key in EXTRA_METRICS:
        # suggested_value (not default): the field is pre-filled, but clearing
        # it really removes the sensor; a default would be re-applied on submit
        field = (
            vol.Optional(key, description={"suggested_value": current[key]})
            if current.get(key)
            else vol.Optional(key)
        )
        fields[field] = selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["sensor"])
        )
    return fields


def _trigger_schema(current: str | None = None) -> dict:
    """Optional sensor whose change means 'new measurement' (see README)."""
    field = (
        vol.Optional(CONF_TRIGGER_ENTITY, description={"suggested_value": current})
        if current
        else vol.Optional(CONF_TRIGGER_ENTITY)
    )
    return {
        field: selector.EntitySelector(
            selector.EntitySelectorConfig(domain=["sensor", "binary_sensor"])
        )
    }


def _weight_unit_schema(current: str | None = None) -> dict:
    options = [selector.SelectOptionDict(value="auto", label="auto")]
    options += [selector.SelectOptionDict(value=u, label=u) for u in MASS_UNITS]
    field = vol.Optional(CONF_WEIGHT_UNIT, description={"suggested_value": current or "auto"})
    return {
        field: selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=options,
                mode=selector.SelectSelectorMode.DROPDOWN,
                custom_value=False,
            )
        )
    }


def _region_schema(default: str = "de", email: str | None = None) -> dict:
    return {
        (vol.Required(CONF_EMAIL, default=email) if email else vol.Required(CONF_EMAIL)): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_REGION, default=default): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=r, label=n)
                    for r, n in REGION_LABELS
                ],
                mode=selector.SelectSelectorMode.DROPDOWN,
            )
        ),
    }


def _entity_schema(current: str | None = None) -> dict:
    sel = selector.EntitySelector(
        selector.EntitySelectorConfig(domain=["sensor"])
    )
    field = vol.Required(CONF_WEIGHT_ENTITY, default=current) if current else vol.Required(CONF_WEIGHT_ENTITY)
    return {field: sel}


class MiFitnessSyncFlowHandler(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the Mi Fitness Weight Sync config flow."""

    VERSION = 1

    def __init__(self) -> None:
        self._client: MiFitnessClient | None = None
        self._creds: dict[str, Any] = {}
        self._form: dict[str, Any] = {}
        self._captcha_url: str | None = None
        self._pending_login: dict[str, Any] = {}
        self._weight_entity: str = ""
        self._weight_unit: str = "auto"
        self._trigger_entity: str = ""
        self._last_error: str = ""
        # entry being reauthenticated or reconfigured (None during a new setup)
        self._account_entry: config_entries.ConfigEntry | None = None
        self._is_reconfigure = False

    async def _async_try_login(
        self, client: MiFitnessClient, login_data: dict[str, Any]
    ) -> tuple[dict[str, str], ConfigFlowResult | None]:
        """Run a password login and route captcha/2FA challenges.

        Returns (errors, result). result is set when the flow must show the
        captcha/OTP step or is already finished; errors is set when the
        caller has to re-show its own form. On success the fresh credentials
        are already stored in self._creds / self._form.
        """
        errors: dict[str, str] = {}
        try:
            await client.async_login_password(
                login_data[CONF_EMAIL], login_data[CONF_PASSWORD]
            )
        except MiAuthError as err:
            if err.captcha_url:
                self._client = client
                self._pending_login = login_data
                self._captcha_url = err.captcha_url
                return {}, await self.async_step_captcha()
            if err.needs_verification:
                self._client = client
                self._pending_login = login_data
                try:
                    await client.async_send_otp()
                except MiAuthError as send_err:
                    self._last_error = str(send_err)
                    errors["base"] = "otp_send_failed"
                except MiApiError as send_err:
                    self._last_error = str(send_err)
                    errors["base"] = "cannot_connect"
                else:
                    return {}, await self.async_step_otp()
            else:
                errors["base"] = "login_failed"
                self._last_error = str(err)
            return errors, None
        except MiApiError as err:
            # network problem / cloud overloaded: not a credentials problem
            self._last_error = str(err)
            return {"base": "cannot_connect"}, None
        self._creds = client.creds
        self._form = login_data
        return {}, await self._finish_reauth_or_continue()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._last_error = ""
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            client = MiFitnessClient(
                session,
                {"deviceId": "", "region": resolve_region(user_input[CONF_REGION])},
            )
            errors, result = await self._async_try_login(client, user_input)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_region_schema()),
            errors=errors,
            description_placeholders={
                "error": self._last_error,
            },
        )

    async def async_step_captcha(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._client is not None
        image_b64 = ""
        if user_input is not None and user_input.get("captcha_code"):
            self._last_error = ""
            try:
                await self._client.async_login_with_captcha(user_input["captcha_code"].strip())
            except MiAuthError as err:
                if err.needs_verification:
                    # captcha was solved, but Xiaomi additionally demands
                    # e-mail verification: request the OTP and hand over to
                    # the OTP step (same handling as in async_step_user)
                    try:
                        await self._client.async_send_otp()
                    except MiAuthError as send_err:
                        self._last_error = str(send_err)
                        errors["base"] = "otp_send_failed"
                    except MiApiError as send_err:
                        self._last_error = str(send_err)
                        errors["base"] = "cannot_connect"
                    else:
                        return await self.async_step_otp()
                elif err.captcha_url:
                    self._captcha_url = err.captcha_url
                    errors["base"] = "captcha_wrong"
                else:
                    errors["base"] = "login_failed"
                    self._last_error = str(err)
            except MiApiError as err:
                errors["base"] = "cannot_connect"
                self._last_error = str(err)
            else:
                self._creds = self._client.creds
                self._form = self._pending_login
                return await self._finish_reauth_or_continue()

        if self._captcha_url:
            try:
                image, _ = await self._client.async_get_captcha_image(self._captcha_url)
                image_b64 = base64.b64encode(image).decode()
            except MiAuthError:
                errors["base"] = errors.get("base") or "captcha_fetch_failed"
            except MiApiError as err:
                errors["base"] = errors.get("base") or "cannot_connect"
                self._last_error = str(err)

        schema = vol.Schema({vol.Required("captcha_code"): str})
        return self.async_show_form(
            step_id="captcha",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "error": self._last_error,
                "captcha_img": f"data:image/jpeg;base64,{image_b64}" if image_b64 else "",
                "captcha_url": self._captcha_url or "",
            },
        )

    async def async_step_otp(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self._async_handle_otp("otp", user_input)

    async def async_step_otp_resent(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Same form as 'otp', shown after a new code was requested.

        A separate step id carries the (translated) "new code was sent" notice
        in its description instead of showing it as a red form error.
        """
        return await self._async_handle_otp("otp_resent", user_input)

    async def _async_handle_otp(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        assert self._client is not None
        if user_input is not None:
            self._last_error = ""
            code = (user_input.get("verification_code") or "").strip()
            if not code:
                # empty submit = request a fresh code
                try:
                    await self._client.async_send_otp()
                    step_id = "otp_resent"
                except MiAuthError as err:
                    errors["base"] = "otp_send_failed"
                    self._last_error = str(err)
                except MiApiError as err:
                    errors["base"] = "cannot_connect"
                    self._last_error = str(err)
            else:
                try:
                    await self._client.async_verify_otp(code)
                except MiAuthError as err:
                    errors["base"] = "otp_wrong"
                    self._last_error = str(err)
                except MiApiError as err:
                    errors["base"] = "cannot_connect"
                    self._last_error = str(err)
                else:
                    self._creds = self._client.creds
                    self._form = self._pending_login
                    return await self._finish_reauth_or_continue()
        schema = vol.Schema(
            {
                vol.Optional("verification_code", description={"suggested_value": ""}): str,
            }
        )
        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "error": self._last_error,
                "email": self._pending_login.get(CONF_EMAIL, ""),
            },
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Perform a reauthentication after the Mi session expired.

        HA passes the config entry's data here, not a dict with an entry_id.
        Use the built-in helper to resolve the entry being reauthenticated.
        """
        self._account_entry = self._get_account_entry()
        return await self.async_step_reauth_confirm()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in again, e.g. to change the region or to renew the session.

        The account must stay the same: a different e-mail ends in the
        unique_id mismatch abort instead of silently switching accounts.
        """
        entry = self._get_reconfigure_entry()
        self._account_entry = entry
        self._is_reconfigure = True
        errors: dict[str, str] = {}
        if user_input is not None:
            self._last_error = ""
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            old_creds = entry.data.get("credentials", {})
            client = MiFitnessClient(
                session,
                {
                    "deviceId": old_creds.get("deviceId", ""),
                    "region": resolve_region(user_input[CONF_REGION]),
                },
            )
            errors, result = await self._async_try_login(client, user_input)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                _region_schema(
                    default=entry.data.get(CONF_REGION, "de"),
                    email=entry.data.get(CONF_EMAIL),
                )
            ),
            errors=errors,
            description_placeholders={
                "email": entry.data.get(CONF_EMAIL, ""),
                "error": self._last_error,
            },
        )

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the account password and refresh the stored session."""
        entry = self._account_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            self._last_error = ""
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            old_creds = entry.data.get("credentials", {})
            client = MiFitnessClient(
                session,
                {
                    "deviceId": old_creds.get("deviceId", ""),
                    "region": resolve_region(entry.data[CONF_REGION]),
                },
            )
            errors, result = await self._async_try_login(client, user_input)
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_EMAIL, default=entry.data.get(CONF_EMAIL, "")
                    ): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "email": entry.data.get(CONF_EMAIL, ""),
                "error": self._last_error,
            },
        )

    def _forget_password(self) -> None:
        """Drop every copy of the plaintext password this flow still holds."""
        self._form = {k: v for k, v in self._form.items() if k != CONF_PASSWORD}
        self._pending_login = {
            k: v for k, v in self._pending_login.items() if k != CONF_PASSWORD
        }
        if self._client is not None:
            self._client.clear_challenge()

    @callback
    def async_remove(self) -> None:
        """Flow finished, aborted or removed: do not keep the password around."""
        self._forget_password()

    async def _finish_reauth_or_continue(self) -> ConfigFlowResult:
        """During reauth: store fresh credentials and reload; else continue setup."""
        # login succeeded: the password is not needed any more (only the
        # session credentials are stored)
        self._forget_password()
        if self._account_entry is not None:
            # the reauthenticated account must stay the one the entry is
            # bound to; silently switching accounts would corrupt unique_id
            email = self._form[CONF_EMAIL].strip().lower()
            stored_email = (self._account_entry.data.get(CONF_EMAIL) or "").strip().lower()
            if self._account_entry.unique_id is None and email == stored_email:
                # entry predates the unique_id fix: adopt the (unchanged) account;
                # a different e-mail still hits the mismatch abort below
                self.hass.config_entries.async_update_entry(
                    self._account_entry, unique_id=email
                )
            await self.async_set_unique_id(email)
            self._abort_if_unique_id_mismatch()
            entry = self._account_entry
            data = {
                **entry.data,
                CONF_EMAIL: self._form[CONF_EMAIL],
                "credentials": self._creds,
            }
            if self._is_reconfigure:
                data[CONF_REGION] = resolve_region(self._form[CONF_REGION])
            # the update listener of a running entry reloads it when anything
            # but the credentials changed; reload here only if it will not
            # (credentials only, or the entry is not loaded and has no listener)
            entry_loaded = getattr(getattr(entry, "state", None), "value", "loaded") == "loaded"
            listener_reloads = (
                entry_loaded
                and _without_credentials(entry.data) != _without_credentials(data)
            )
            self.hass.config_entries.async_update_entry(entry, data=data)
            if not self._is_reconfigure or not listener_reloads:
                await self.hass.config_entries.async_reload(entry.entry_id)
            self._account_entry = None
            return self.async_abort(
                reason="reconfigure_successful" if self._is_reconfigure else "reauth_successful"
            )
        # new setup: bind the flow to this account (also for logins without
        # captcha/OTP) so duplicates are rejected; not used during reauth,
        # where the entry itself already owns the unique_id
        await self._async_claim_account(self._form[CONF_EMAIL])
        return await self.async_step_sensor()

    async def _async_claim_account(self, email: str) -> None:
        """Bind this flow to one account so duplicates cannot be created."""
        await self.async_set_unique_id(email.strip().lower())
        self._abort_if_unique_id_configured()

    async def async_step_sensor(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._weight_entity = user_input[CONF_WEIGHT_ENTITY]
            self._weight_unit = user_input.get(CONF_WEIGHT_UNIT) or "auto"
            self._trigger_entity = user_input.get(CONF_TRIGGER_ENTITY) or ""
            return await self.async_step_metrics()
        schema = {
            **_entity_schema(),
            **_weight_unit_schema(),
            **_trigger_schema(),
        }
        return self.async_show_form(step_id="sensor", data_schema=vol.Schema(schema))

    async def async_step_metrics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Optional body-composition sensors; all fields may be left empty."""
        if user_input is None:
            return self.async_show_form(
                step_id="metrics",
                data_schema=vol.Schema(_metrics_schema()),
            )
        data = {
            CONF_EMAIL: self._form[CONF_EMAIL],
            CONF_REGION: resolve_region(self._form[CONF_REGION]),
            CONF_WEIGHT_ENTITY: self._weight_entity,
            CONF_WEIGHT_UNIT: self._weight_unit,
            "credentials": self._creds,
        }
        if self._trigger_entity:
            data[CONF_TRIGGER_ENTITY] = self._trigger_entity
        extras = {k: v for k, v in user_input.items() if v}
        if extras:
            data[CONF_EXTRA_ENTITIES] = extras
        return self.async_create_entry(
            title=f"Mi Fitness ({data[CONF_EMAIL]})", data=data
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return MiFitnessSyncOptionsFlow()


class MiFitnessSyncOptionsFlow(config_entries.OptionsFlow):
    """Change the weight sensor, units, trigger sensor and optional body values."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            # keep existing credentials and other data, update entity selection
            data = dict(self.config_entry.data)
            data[CONF_WEIGHT_ENTITY] = user_input[CONF_WEIGHT_ENTITY]
            data[CONF_WEIGHT_UNIT] = user_input.get(CONF_WEIGHT_UNIT, "auto")
            if user_input.get(CONF_TRIGGER_ENTITY):
                data[CONF_TRIGGER_ENTITY] = user_input[CONF_TRIGGER_ENTITY]
            else:
                data.pop(CONF_TRIGGER_ENTITY, None)
            extras = {
                k: v
                for k, v in user_input.items()
                if k in EXTRA_METRICS and v
            }
            if extras:
                data[CONF_EXTRA_ENTITIES] = extras
            else:
                data.pop(CONF_EXTRA_ENTITIES, None)
            self.hass.config_entries.async_update_entry(self.config_entry, data=data)
            return self.async_create_entry(title="", data={})
        current = self.config_entry.data.get(CONF_WEIGHT_ENTITY)
        schema = {
            **_entity_schema(current),
            **_weight_unit_schema(self.config_entry.data.get(CONF_WEIGHT_UNIT)),
            **_trigger_schema(self.config_entry.data.get(CONF_TRIGGER_ENTITY)),
            **_metrics_schema(self.config_entry.data.get(CONF_EXTRA_ENTITIES)),
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
