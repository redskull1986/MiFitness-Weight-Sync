"""Config flow: Mi login (with captcha) + weight sensor selection."""
from __future__ import annotations

import base64
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector

from .const import (
    CONF_EXTRA_ENTITIES,
    CONF_REGION,
    CONF_WEIGHT_ENTITY,
    CONF_WEIGHT_UNIT,
    DOMAIN,
    EXTRA_METRICS,
    MASS_UNITS,
    REGIONS,
)
from .mi_account import MiAuthError, MiFitnessClient, resolve_region


def _metrics_schema(current: dict | None = None) -> dict:
    current = current or {}
    fields: dict = {}
    for key in EXTRA_METRICS:
        if current.get(key):
            fields[vol.Optional(key, default=current[key])] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor"])
            )
        else:
            fields[vol.Optional(key)] = selector.EntitySelector(
                selector.EntitySelectorConfig(domain=["sensor"])
            )
    return fields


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


def _region_schema(default: str = "de") -> dict:
    return {
        vol.Required(CONF_EMAIL): str,
        vol.Required(CONF_PASSWORD): str,
        vol.Required(CONF_REGION, default=default): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[
                    selector.SelectOptionDict(value=r, label=n)
                    for r, n in [
                        ("de", "Europe (de)"),
                        ("sg", "Singapore (sg)"),
                        ("us", "United States (us)"),
                        ("cn", "China (cn)"),
                        ("ru", "Russia (ru)"),
                        ("i2", "India (i2)"),
                    ]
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
        self._reauth_entry: config_entries.ConfigEntry | None = None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            from homeassistant.helpers.aiohttp_client import async_get_clientsession

            session = async_get_clientsession(self.hass)
            client = MiFitnessClient(
                session,
                {"deviceId": "", "region": resolve_region(user_input[CONF_REGION])},
            )
            try:
                await client.async_login_password(
                    user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
                )
            except MiAuthError as err:
                if err.captcha_url:
                    self._client = client
                    self._pending_login = user_input
                    self._captcha_url = err.captcha_url
                    return await self.async_step_captcha()
                if err.needs_verification:
                    self._client = client
                    self._pending_login = user_input
                    try:
                        await client.async_send_otp()
                    except MiAuthError as send_err:
                        self._last_error = str(send_err)
                        errors["base"] = "otp_send_failed"
                    else:
                        return await self.async_step_otp()
                else:
                    errors["base"] = "login_failed"
                    self._last_error = str(err)
            else:
                await self._async_claim_account(user_input[CONF_EMAIL])
                self._creds = client.creds
                self._form = user_input
                return await self._finish_reauth_or_continue()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(_region_schema()),
            errors=errors,
            description_placeholders={
                "error": getattr(self, "_last_error", ""),
            },
        )

    async def async_step_captcha(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        assert self._client is not None
        image_b64 = ""
        if user_input is not None and user_input.get("captcha_code"):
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
                    else:
                        return await self.async_step_otp()
                elif err.captcha_url:
                    self._captcha_url = err.captcha_url
                    errors["base"] = "captcha_wrong"
                else:
                    errors["base"] = "login_failed"
                    self._last_error = str(err)
            else:
                await self._async_claim_account(self._pending_login[CONF_EMAIL])
                self._creds = self._client.creds
                self._form = self._pending_login
                return await self._finish_reauth_or_continue()

        if self._captcha_url:
            try:
                image, _ick = await self._client.async_get_captcha_image(self._captcha_url)
                image_b64 = base64.b64encode(image).decode()
            except MiAuthError:
                errors["base"] = errors.get("base") or "captcha_fetch_failed"

        schema = vol.Schema({vol.Required("captcha_code"): str})
        return self.async_show_form(
            step_id="captcha",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "error": getattr(self, "_last_error", ""),
                "captcha_img": f"data:image/jpeg;base64,{image_b64}" if image_b64 else "",
                "captcha_url": self._captcha_url or "",
            },
        )

    async def async_step_otp(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        assert self._client is not None
        if user_input is not None:
            code = (user_input.get("verification_code") or "").strip()
            if not code:
                # empty submit = request a fresh code
                try:
                    await self._client.async_send_otp()
                    errors["base"] = "otp_resent"
                except MiAuthError as err:
                    errors["base"] = "otp_send_failed"
                    self._last_error = str(err)
            else:
                try:
                    await self._client.async_verify_otp(code)
                except MiAuthError as err:
                    errors["base"] = "otp_wrong"
                    self._last_error = str(err)
                else:
                    await self._async_claim_account(self._pending_login[CONF_EMAIL])
                    self._creds = self._client.creds
                    self._form = self._pending_login
                    return await self._finish_reauth_or_continue()
        schema = vol.Schema(
            {
                vol.Optional("verification_code", description={"suggested_value": ""}): str,
            }
        )
        return self.async_show_form(
            step_id="otp",
            data_schema=schema,
            errors=errors,
            description_placeholders={
                "error": getattr(self, "_last_error", ""),
                "email": self._pending_login.get(CONF_EMAIL, ""),
            },
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        """Perform a reauthentication after the Mi session expired.

        HA passes the config entry's data here, not a dict with an entry_id.
        Use the built-in helper to resolve the entry being reauthenticated.
        """
        self._reauth_entry = self._get_reauth_entry()
        if self._reauth_entry is None:
            return self.async_abort(reason="reauth_entry_gone")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Ask for the account password and refresh the stored session."""
        entry = self._reauth_entry
        errors: dict[str, str] = {}
        if user_input is not None:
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
            try:
                await client.async_login_password(
                    user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
                )
            except MiAuthError as err:
                if err.captcha_url:
                    self._client = client
                    self._pending_login = user_input
                    self._captcha_url = err.captcha_url
                    return await self.async_step_captcha()
                if err.needs_verification:
                    self._client = client
                    self._pending_login = user_input
                    try:
                        await client.async_send_otp()
                    except MiAuthError as send_err:
                        self._last_error = str(send_err)
                        errors["base"] = "otp_send_failed"
                    else:
                        return await self.async_step_otp()
                else:
                    errors["base"] = "login_failed"
                    self._last_error = str(err)
            else:
                await self.async_set_unique_id(user_input[CONF_EMAIL].strip().lower())
                self._abort_if_unique_id_mismatch()
                self._creds = client.creds
                self._form = user_input
                return await self._finish_reauth_or_continue()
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
                "error": getattr(self, "_last_error", ""),
            },
        )

    async def _finish_reauth_or_continue(self) -> FlowResult:
        """During reauth: store fresh credentials and reload; else continue setup."""
        if self._reauth_entry is not None:
            data = {
                **self._reauth_entry.data,
                CONF_EMAIL: self._form[CONF_EMAIL],
                "credentials": self._creds,
            }
            self.hass.config_entries.async_update_entry(self._reauth_entry, data=data)
            await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
            self._reauth_entry = None
            return self.async_abort(reason="reauth_successful")
        return await self.async_step_sensor()

    async def _async_claim_account(self, email: str) -> None:
        """Bind this flow to one account so duplicates cannot be created."""
        await self.async_set_unique_id(email.strip().lower())
        self._abort_if_unique_id_configured()

    async def async_step_sensor(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._weight_entity = user_input[CONF_WEIGHT_ENTITY]
            return await self.async_step_metrics()
        return self.async_show_form(
            step_id="sensor",
            data_schema=vol.Schema(_entity_schema()),
            errors=errors,
        )

    async def async_step_metrics(self, user_input: dict[str, Any] | None = None) -> FlowResult:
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
            "credentials": self._creds,
        }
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
    """Change the mirrored weight sensor."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if user_input is not None:
            # keep existing credentials and other data, update entity selection
            data = dict(self.config_entry.data)
            data[CONF_WEIGHT_ENTITY] = user_input[CONF_WEIGHT_ENTITY]
            data[CONF_WEIGHT_UNIT] = user_input.get(CONF_WEIGHT_UNIT, "auto")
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
            **_metrics_schema(self.config_entry.data.get(CONF_EXTRA_ENTITIES)),
        }
        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))
