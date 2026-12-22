"""Xiaomi (Mi Fitness) account client: login, session refresh, weight upload.

Port of the auth/data protocol used by "Better Mi Fitness Sync"
(https://github.com/ilyasaftr/better-mi-fitness-sync), miclient module.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import aiohttp

from .const import (
    ACCOUNT_HOST,
    AUTH_KEY,
    REGIONS,
    SID,
    STS_CALLBACK,
    UPLOAD_SID,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

# every request to the Xiaomi cloud: give up after 30 seconds in total
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)

# country code (upper case) -> cloud region, for codes that are not a region key
_COUNTRY_TO_REGION = {
    "CN": "cn", "IN": "i2", "RU": "ru",
    "US": "us", "BR": "us", "CA": "us", "MX": "us",
    "DE": "de", "GB": "de", "FR": "de", "IT": "de", "ES": "de",
    "NL": "de", "PL": "de", "SE": "de", "NO": "de", "DK": "de",
    "FI": "de", "AT": "de", "CH": "de", "BE": "de",
}


def strip_json_prefix(body: str) -> str:
    return body.removeprefix("&&&START&&&").strip()


def _extract_service_token(set_cookie_headers: list[str]) -> str:
    """Value of the serviceToken cookie in Set-Cookie headers ('' if absent)."""
    token = ""
    for header in set_cookie_headers:
        name, _, value = header.split(";", 1)[0].partition("=")
        name = name.strip()
        if (name == "serviceToken" or name.endswith("_serviceToken")) and value.strip():
            token = value.strip().strip('"')
    return token


def _load_json_object(body: str) -> dict[str, Any] | None:
    """Parse a (possibly prefixed) JSON body; None if it is not a JSON object."""
    try:
        obj = json.loads(strip_json_prefix(body))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def hash_password(password: str) -> str:
    """Xiaomi's passport login expects the upper-case MD5 hex digest of the password.

    MD5 is dictated by the server API (the hash is only a request field, sent over
    TLS); it is not used to protect anything locally.
    """
    return hashlib.md5(password.encode()).hexdigest().upper()


def generate_device_id() -> str:
    return "wb_" + secrets.token_hex(16)


def resolve_region(code: str | None) -> str:
    c = (code or "").strip().lower()
    if c in REGIONS:
        return c
    return _COUNTRY_TO_REGION.get((code or "").strip().upper(), "sg")


def health_host(region: str) -> str:
    r = resolve_region(region)
    return "hlth.io.mi.com" if r == "cn" else f"{r}.hlth.io.mi.com"


def friendly_login_error(code: int, desc: str) -> str:
    return {
        70016: (
            "Incorrect email or password, or too many attempts. "
            "Wait a few minutes and try again."
        ),
        70022: "Login rate-limited by Xiaomi. Wait a few minutes and try again.",
        81003: "Captcha required - try again.",
        87001: "Two-factor/captcha challenge - solve the picture and retry.",
    }.get(code, f"Login failed (code {code}): {desc}")


class MiAuthError(Exception):
    """Login/session error with optional captcha challenge."""

    def __init__(
        self,
        message: str,
        code: int | None = None,
        captcha_url: str | None = None,
        needs_verification: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.captcha_url = captcha_url
        self.needs_verification = needs_verification


class MiApiError(Exception):
    """Mi cloud API/transport error (rate limit, 5xx, ...) - NOT an auth problem.

    Raising this instead of MiAuthError keeps the integration from starting
    a full re-login when the tokens are still valid and the cloud is only
    overloaded or briefly unreachable.
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


def _as_int(value: Any, default: int) -> int:
    """int(value), but a missing or non-numeric value yields `default`."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# business codes in the JSON body that really mean "session invalid"
AUTH_BUSINESS_CODES = (401, 403)


# ---------------------------------------------------------------- RC4/RC4 signing
def _rc4(key: bytes, data: bytes, skip: int) -> bytes:
    """RC4; the first `skip` keystream bytes are discarded.

    RC4 is not a choice but part of Xiaomi's fitness-cloud protocol (request and
    response bodies are RC4-encrypted with the signed nonce as key); it gives no
    security of its own, the transport is protected by TLS.
    """
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) % 256
        s[i], s[j] = s[j], s[i]
    out = bytearray()
    i = j = 0
    for n in range(skip + len(data)):
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        if n >= skip:
            out.append(data[n - skip] ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def rc4_skip(key: bytes, data: bytes) -> bytes:
    """RC4 with Xiaomi's 1024-byte keystream skip."""
    return _rc4(key, data, 1024)


def rc4_plain(key: bytes, data: bytes) -> bytes:
    """Standard RC4 without keystream skip (some Mi endpoints use this)."""
    return _rc4(key, data, 0)


class MiFitnessClient:
    """Encrypted Mi health API client with Xiaomi passport session handling."""

    def __init__(self, session: aiohttp.ClientSession, credentials: dict[str, Any]) -> None:
        self._http = session
        self.creds: dict[str, Any] = dict(credentials)
        # per-domain cookie store: {domain_suffix: {name: value}}
        self._cookies: dict[str, dict[str, str]] = {}
        self._challenge: dict[str, Any] | None = None
        # per-instance state (must not live on the class)
        self._last_p_ur: str = ""
        self._verify_page_url: str = ""

    # ------------------------------------------------------------------ cookies
    def _seed_device_cookies(self) -> None:
        dev = self.creds.get("deviceId", "")
        if not dev:
            return
        for dom in ("xiaomi.com", "sts-hlth.io.mi.com"):
            store = self._cookies.setdefault(dom, {})
            store.setdefault("deviceId", dev)
            store.setdefault("PassportDeviceId", dev)

    def _set_cookie_from_header(self, set_cookie: str) -> None:
        parts = [p.strip() for p in set_cookie.split(";")]
        name, sep, value = parts[0].partition("=")
        name = name.strip()
        if not sep or not name:
            return
        value = value.strip().strip('"')
        domain = "xiaomi.com"
        delete = value.lower() in ("", "-", "expired", "deleted", "null")
        max_age_seen = False
        expires_in_past = False
        for attr in parts[1:]:
            key, _, val = attr.partition("=")
            key = key.strip().lower()
            val = val.strip()
            if key == "domain":
                domain = val.lstrip(".").lower() or domain
            elif key == "max-age":
                try:
                    max_age_seen = True
                    if int(val) <= 0:
                        delete = True
                except ValueError:
                    max_age_seen = False
            elif key == "expires":
                try:
                    exp = parsedate_to_datetime(val)
                except (TypeError, ValueError):
                    continue
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                expires_in_past = exp <= datetime.now(timezone.utc)
        # Max-Age takes precedence over Expires (RFC 6265)
        if expires_in_past and not max_age_seen:
            delete = True
        if delete:
            # a deletion must remove the stored cookie, not just be ignored
            store = self._cookies.get(domain)
            if store is not None:
                store.pop(name, None)
            return
        self._cookies.setdefault(domain, {})[name] = value

    def _store_cookies(self, set_cookie_headers: list[str]) -> None:
        for header in set_cookie_headers:
            self._set_cookie_from_header(header)

    def clear_challenge(self) -> None:
        """Drop the pending login challenge (it holds the plaintext password)."""
        self._challenge = None

    def _cookie_header(self, url: str) -> str:
        host = urlparse(url).hostname or ""
        parts: list[str] = []
        for dom, store in self._cookies.items():
            if host == dom or host.endswith("." + dom.lstrip(".")):
                parts.extend(f"{k}={v}" for k, v in store.items())
        return "; ".join(parts)

    def _cookie(self, domain: str, name: str) -> str:
        return self._cookies.get(domain, {}).get(name, "")

    # ------------------------------------------------------------------- http
    async def _get(
        self, url: str, *, allow_redirects: bool = False, max_redirects: int = 1
    ) -> tuple[int, str, list[str], str | None]:
        status, body, setc, location = 0, "", [], None
        current = url
        for _ in range(max_redirects + 1):
            try:
                async with self._http.get(
                    current,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Cookie": self._cookie_header(current),
                    },
                    allow_redirects=False,
                    timeout=REQUEST_TIMEOUT,
                ) as resp:
                    status = resp.status
                    body = await resp.text()
                    setc = resp.headers.getall("Set-Cookie", [])
                    self._store_cookies(setc)
                    location = resp.headers.get("Location")
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                raise MiApiError(
                    f"Network error requesting {urlparse(current).hostname}: {err}"
                ) from err
            if allow_redirects and location and status in (301, 302, 303, 307, 308):
                current = urljoin(current, location)
                continue
            break
        return status, body, setc, location

    async def _post_form(
        self, url: str, form: dict[str, str], extra_headers: dict[str, str] | None = None
    ) -> tuple[int, str, list[str]]:
        data = urlencode(form)
        headers = {
            "User-Agent": USER_AGENT,
            "Cookie": self._cookie_header(url),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        if extra_headers:
            headers.update(extra_headers)
        try:
            async with self._http.post(
                url,
                data=data,
                headers=headers,
                allow_redirects=False,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                body = await resp.text()
                setc = resp.headers.getall("Set-Cookie", [])
                # same cookie handling as _get(): a browser stores the cookies
                # of POST responses as well (and honours their deletions)
                self._store_cookies(setc)
                return status, body, setc
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MiApiError(
                f"Network error requesting {urlparse(url).hostname}: {err}"
            ) from err

    # ------------------------------------------------------------------ login
    async def async_login_password(
        self, email: str, password: str, *, capt_code: str = "", capt_ick: str = ""
    ) -> None:
        """Full password login. Raises MiAuthError (with captcha_url when needed)."""
        device_id = self.creds.get("deviceId") or generate_device_id()
        self.creds["deviceId"] = device_id
        self._seed_device_cookies()

        # 1. meta login triplet (server-issued, fallback synthesized)
        _, body, _, _ = await self._get(f"{ACCOUNT_HOST}/pass/serviceLogin?sid={SID}&_json=true")
        meta = self._parse_meta(body)
        if meta is None:
            meta = {"sign": "", "qs": f"?sid={SID}&_json=true", "callback": STS_CALLBACK}

        # remember challenge for captcha retry (same session binding)
        self._challenge = {
            "email": email,
            "password": password,
            "meta": meta,
            "deviceId": device_id,
            "capt_ick": capt_ick,
        }

        auth = await self._post_service_login_auth2(
            email, password, meta, capt_code=capt_code
        )
        await self._handle_auth_response(auth, device_id)

    def _parse_meta(self, body: str) -> dict[str, str] | None:
        obj = _load_json_object(body)
        if obj is None:
            return None
        sign, qs, callback = obj.get("_sign", ""), obj.get("qs", ""), obj.get("callback", "")
        if sign and qs and callback:
            return {"sign": sign, "qs": qs, "callback": callback}
        return None

    async def _post_service_login_auth2(
        self,
        email: str,
        password: str,
        meta: dict[str, str],
        *,
        capt_code: str = "",
    ) -> dict[str, Any]:
        form: dict[str, str] = {
            "sid": SID,
            "hash": hash_password(password),
            "callback": meta["callback"],
            "qs": meta["qs"],
            "user": email,
            "_json": "true",
            "_locale": "en",
        }
        if capt_code:
            form["captCode"] = capt_code
        if meta["sign"]:
            form["_sign"] = meta["sign"]
        _, body, _ = await self._post_form(
            f"{ACCOUNT_HOST}/pass/serviceLoginAuth2", form
        )
        auth = _load_json_object(body)
        if auth is None:
            raise MiAuthError("serviceLoginAuth2 returned non-JSON")
        return auth

    async def _handle_auth_response(self, auth: dict[str, Any], device_id: str) -> None:
        code = _as_int(auth.get("code"), -1)
        if code != 0:
            desc = auth.get("desc") or auth.get("description") or ""
            captcha_path = str(auth.get("captchaUrl") or "")
            if captcha_path and captcha_path.lower() != "null" and code in (87001, 70016):
                url = (
                    captcha_path
                    if captcha_path.startswith("http")
                    else f"{ACCOUNT_HOST}{captcha_path}"
                )
                raise MiAuthError(friendly_login_error(code, desc), code=code, captcha_url=url)
            raise MiAuthError(friendly_login_error(code, desc), code=code)

        security_status = _as_int(auth.get("securityStatus"), 0)
        notification = str(auth.get("notificationUrl") or "")
        if security_status != 0 or notification:
            if notification and not notification.startswith("http"):
                notification = f"{ACCOUNT_HOST}{notification}"
            if self._challenge is not None:
                self._challenge["notification"] = notification
            raise MiAuthError(
                "Xiaomi requires e-mail verification for this login. "
                "A verification code has been sent to your e-mail address.",
                needs_verification=True,
            )

        await self._exchange_location(auth, device_id)

    async def _exchange_location(self, auth: dict[str, Any], device_id: str) -> None:
        location = auth.get("location")
        if not location:
            raise MiAuthError("Login succeeded but no location URL was returned")
        if not location.startswith("http"):
            location = f"{ACCOUNT_HOST}{location}"
        user_id = str(auth.get("userId") or "")
        ssecurity = str(auth.get("ssecurity") or "")
        nonce = str(auth.get("nonce") or "")
        pass_token = str(auth.get("passToken") or "") or self._cookie("xiaomi.com", "passToken")
        if not pass_token:
            raise MiAuthError(
                "Login succeeded but no passToken - the session could not be stored for refresh"
            )
        c_user = str(auth.get("cUserId") or auth.get("encryptedUserId") or "") or self._cookie(
            "xiaomi.com", "cUserId"
        )

        # ssecurity must be present BEFORE the signed STS call
        if not ssecurity:
            ssecurity = await self._harvest_ssecurity(user_id, pass_token)
        if not ssecurity:
            raise MiAuthError("Login yielded no ssecurity")

        # Signed STS grant: clientSign = base64(sha1("nonce=<nonce>&<ssecurity>"))
        service_token = ""
        region = ""
        if nonce:
            sign = base64.b64encode(
                hashlib.sha1(f"nonce={nonce}&{ssecurity}".encode()).digest()
            ).decode()
            sep = "&" if "?" in location else "?"
            signed_url = f"{location}{sep}clientSign={sign}&_userIdNeedEncrypt=true"
            service_token, region = await self._follow_collect_service_token(signed_url)
        if not service_token:
            service_token, region = await self._follow_collect_service_token(location)
        if not service_token:
            raise MiAuthError("STS did not yield a serviceToken")

        p_ur = self._last_p_ur or ""
        self.creds.update(
            userId=str(user_id),
            ssecurity=ssecurity,
            serviceToken=service_token,
            passToken=pass_token,
            deviceId=device_id,
            region=resolve_region(p_ur or region),
            cUserId=str(c_user),
        )
        self._seed_device_cookies()
        self._challenge = None

    async def _harvest_ssecurity(self, user_id: str, pass_token: str) -> str:
        self._seed_device_cookies()
        store = self._cookies.setdefault("xiaomi.com", {})
        if user_id:
            store["userId"] = str(user_id)
        store["passToken"] = pass_token
        _, body, _, _ = await self._get(
            f"{ACCOUNT_HOST}/pass/serviceLogin?sid={SID}&_json=true"
        )
        obj = _load_json_object(body)
        if obj is None:
            return ""
        return str(obj.get("ssecurity") or "")

    async def _follow_collect_service_token(self, url: str) -> tuple[str, str]:
        """Follow STS redirects manually, collect serviceToken cookie + region hint."""
        service_token = ""
        region = ""
        current = url
        for _ in range(12):
            status, _, setc, location = await self._get(current)
            # only the host is logged: the URL carries nonce/signature values
            _LOGGER.debug(
                "STS follow: host=%s -> %s, cookies=%s", urlparse(current).hostname,
                status, [c.split(";", 1)[0].split("=")[0] for c in setc],
            )
            service_token = _extract_service_token(setc) or service_token
            qs = parse_qs(urlparse(current).query)
            if qs.get("p_ur"):
                region = qs["p_ur"][0]
            if region:
                self._last_p_ur = region
            if location and status in (301, 302, 303, 307, 308):
                current = urljoin(current, location)
                continue
            break
        return service_token, region

    # ----------------------------------------------------------------- captcha
    async def async_get_captcha_image(self, captcha_url: str) -> tuple[bytes, str]:
        """Download captcha picture. Returns (image_bytes, ick)."""
        body_bytes = b""
        ick = ""
        try:
            async with self._http.get(
                captcha_url,
                headers={"User-Agent": USER_AGENT, "Cookie": self._cookie_header(captcha_url)},
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                body_bytes = await resp.read()
                for c in resp.headers.getall("Set-Cookie", []):
                    self._set_cookie_from_header(c)
                    if c.lower().startswith("ick="):
                        ick = c.split(";", 1)[0].split("=", 1)[1]
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MiApiError(
                f"Network error requesting {urlparse(captcha_url).hostname}: {err}"
            ) from err
        if not body_bytes:
            raise MiAuthError("Captcha image download was empty - refresh and try again")
        if not ick:
            ick = self._cookie("xiaomi.com", "ick")
        if not ick:
            raise MiAuthError("Captcha session expired - refresh and try again")
        return body_bytes, ick

    async def async_login_with_captcha(self, code: str) -> None:
        """Retry password login with the solved captcha on the same session."""
        ch = self._challenge
        if not ch:
            raise MiAuthError("No pending login challenge - start a new login")
        auth = await self._post_service_login_auth2(
            ch["email"], ch["password"], ch["meta"], capt_code=code
        )
        await self._handle_auth_response(auth, ch["deviceId"])

    # --------------------------------------------------------------------- OTP
    @staticmethod
    def _parse_context(url: str) -> str:
        m = re.search(r"[?&]context=([^&]+)", url or "")
        return m.group(1) if m else ""

    async def _warm_verification_session(self, notification: str) -> None:
        if not notification:
            return
        try:
            await self._get(notification)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Verification warm-up (notification page) failed, ignored: %s", err)
        context = self._parse_context(notification)
        if context:
            try:
                await self._get(
                    f"{ACCOUNT_HOST}/identity/list?sid={SID}&supportedMask=0"
                    f"&_locale=en_US&context={context}"
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Verification warm-up (identity list) failed, ignored: %s", err)
        try:
            await self._get(f"{ACCOUNT_HOST}/identity/auth/verifyEmail?_flag=8&_json=true")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Verification warm-up (verifyEmail page) failed, ignored: %s", err)
        self._verify_page_url = notification.replace(
            "/identity/authStart", "/identity/verifyEmail"
        ).replace("/fe/service/identity/authStart", "/fe/service/identity/verifyEmail")

    def _verify_headers(self, notification: str) -> dict[str, str]:
        return {
            "Referer": self._verify_page_url or notification,
            "X-Requested-With": "XMLHttpRequest",
        }

    async def async_send_otp(self) -> None:
        """Trigger Xiaomi's verification e-mail."""
        ch = self._challenge
        if not ch or not ch.get("notification"):
            raise MiAuthError("No verification session from Xiaomi - start a new login")
        notification = ch["notification"]
        await self._warm_verification_session(notification)
        _, body, _ = await self._post_form(
            f"{ACCOUNT_HOST}/identity/auth/sendEmailTicket?_dc={int(time.time() * 1000)}",
            {"retry": "0", "icode": "", "_json": "true"},
            extra_headers=self._verify_headers(notification),
        )
        obj = _load_json_object(body)
        if obj is None:
            raise MiAuthError("sendEmailTicket returned non-JSON")
        code = _as_int(obj.get("code"), -1)
        if code != 0:
            raise MiAuthError(
                f"Could not send verification e-mail (code {code}): "
                f"{obj.get('desc') or obj.get('description') or ''}"
            )

    async def async_verify_otp(self, code: str) -> None:
        """Verify the e-mail code, bind the device as trusted and finish login."""
        ch = self._challenge
        if not ch:
            raise MiAuthError("No pending login challenge - start a new login")
        notification = ch.get("notification", "")
        await self._warm_verification_session(notification)
        _, body, setc = await self._post_form(
            f"{ACCOUNT_HOST}/identity/auth/verifyEmail?_dc={int(time.time() * 1000)}",
            {"_flag": "8", "ticket": code.strip(), "trust": "true", "_json": "true"},
            extra_headers=self._verify_headers(notification),
        )
        obj = _load_json_object(body)
        if obj is None:
            raise MiAuthError("verifyEmail returned non-JSON")
        vcode = _as_int(obj.get("code"), -1)
        if vcode != 0:
            detail = obj.get("desc") or obj.get("description") or ""
            raise MiAuthError(f"Verification failed (code {vcode}): {detail}")

        # Identity redirects after successful verification
        location = str(obj.get("location") or "")
        if location:
            if not location.startswith("http"):
                location = f"{ACCOUNT_HOST}{location}"
            try:
                await self._follow_collect_service_token(location)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Following the verification redirect failed, ignored: %s", err)
        else:
            context = self._parse_context(notification)
            if context:
                try:
                    await self._get(
                        f"{ACCOUNT_HOST}/identity/list?sid={SID}&supportedMask=0"
                        f"&_locale=en_US&context={context}"
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Identity list after verification failed, ignored: %s", err)

        # Capture step1Token + fresh triplet for device trust binding
        step1_token = ""
        for c in setc:
            if c.lower().startswith("step1token="):
                step1_token = c.split(";", 1)[0].split("=", 1)[1]
        meta = ch["meta"]
        fresh_sign = str(obj.get("_sign") or "")
        fresh_qs = str(obj.get("qs") or "")
        fresh_cb = str(obj.get("callback") or "")
        if fresh_sign and fresh_qs and fresh_cb:
            meta = {"sign": fresh_sign, "qs": fresh_qs, "callback": fresh_cb}
        inline_user = str(obj.get("userId") or "")
        inline_pass = str(obj.get("passToken") or "")
        if inline_user:
            self._cookies.setdefault("xiaomi.com", {})["userId"] = inline_user
        if inline_pass:
            self._cookies.setdefault("xiaomi.com", {})["passToken"] = inline_pass
        user_id = inline_user or ch["email"]

        # 1) device trust binding via loginStep2 (APK XMPassport.loginByStep2)
        if step1_token and meta:
            try:
                self._seed_device_cookies()
                self._cookies.setdefault("xiaomi.com", {})["step1Token"] = step1_token
                _, body, _ = await self._post_form(
                    f"{ACCOUNT_HOST}/pass/loginStep2",
                    {
                        "user": user_id,
                        "code": code.strip(),
                        "_sign": meta["sign"],
                        "qs": meta["qs"],
                        "callback": meta["callback"],
                        "trust": "true",
                        "sid": SID,
                        "_json": "true",
                        "_locale": "en",
                    },
                )
                obj2 = _load_json_object(body)
                if obj2 is not None and _as_int(obj2.get("code"), -1) == 0:
                    await self._exchange_location(obj2, ch["deviceId"])
                    self._challenge = None
                    return
            except MiAuthError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "Trusted-session login failed, falling back to a password login: %s", err
                )

        # 2) fall back to a plain password login on the now-trusted session
        try:
            await self.async_login_password(ch["email"], ch["password"])
            self._challenge = None
            return
        except MiAuthError as err:
            if err.needs_verification:
                raise MiAuthError(
                    "The e-mail code was accepted, but Xiaomi still requires verification "
                    "for this session. Sign in once in the Mi Fitness app, then try again."
                ) from err
            raise

    # ----------------------------------------------------------------- refresh
    async def async_refresh_session(self) -> None:
        """Renew serviceToken/ssecurity from the stored passToken."""
        self._seed_device_cookies()
        user_id = str(self.creds.get("userId") or "")
        pass_token = str(self.creds.get("passToken") or "")
        device_id = str(self.creds.get("deviceId") or "")
        if not pass_token or not user_id or not device_id:
            raise MiAuthError("No stored passToken - sign in again")

        # passToken login rides on userId+passToken cookies (APK loginByPassToken)
        store = self._cookies.setdefault("xiaomi.com", {})
        store["userId"] = user_id
        store["passToken"] = pass_token

        _, body, setc, _ = await self._get(
            f"{ACCOUNT_HOST}/pass/serviceLogin?sid={SID}&_json=true"
            f"&callback={STS_CALLBACK}&d={device_id}"
        )
        obj = _load_json_object(body)
        if obj is None:
            raise MiAuthError("Session refresh returned non-JSON")
        code = _as_int(obj.get("code"), -1)
        if code not in (0,):
            if code == 70016:
                raise MiAuthError("Saved Mi session was rejected - sign in again", code=code)
            raise MiAuthError(friendly_login_error(code, str(obj.get("desc", ""))), code=code)
        if _as_int(obj.get("securityStatus"), 0) != 0:
            raise MiAuthError("Xiaomi requires re-verification to renew the session")

        ssecurity = str(obj.get("ssecurity") or "")
        location = str(obj.get("location") or "")
        if location and not location.startswith("http"):
            location = f"{ACCOUNT_HOST}{location}"
        nonce = str(obj.get("nonce") or "")
        new_pass = str(obj.get("passToken") or "") or pass_token

        # ssecurity must be present BEFORE the signed STS call
        if not ssecurity:
            ssecurity = await self._harvest_ssecurity(user_id, new_pass)
        if not ssecurity:
            raise MiAuthError("Session refresh missing ssecurity")

        # serviceToken may arrive directly on the serviceLogin response
        service_token = _extract_service_token(setc)

        region = ""
        if location:
            if ssecurity and nonce:
                sign = base64.b64encode(
                    hashlib.sha1(f"nonce={nonce}&{ssecurity}".encode()).digest()
                ).decode()
                sep = "&" if "?" in location else "?"
                service_token, region = await self._follow_collect_service_token(
                    f"{location}{sep}clientSign={sign}&_userIdNeedEncrypt=true"
                )
            if not service_token:
                service_token, region = await self._follow_collect_service_token(location)
        if not service_token:
            _LOGGER.debug(
                "Mi session refresh: no serviceToken. serviceLogin code=%s, "
                "location host=%s, cookies seen=%s",
                code,
                urlparse(location).hostname if location else "",
                [c.split(";", 1)[0].split("=")[0] for c in setc],
            )
            raise MiAuthError("Session refresh did not yield a serviceToken")

        self.creds.update(
            serviceToken=service_token,
            ssecurity=ssecurity,
            passToken=new_pass,
            region=resolve_region(self._last_p_ur or region or self.creds.get("region")),
        )
        self._seed_device_cookies()

    # ------------------------------------------------------------- encrypted API
    def _build_encrypted_form(
        self, path: str, plaintext: str
    ) -> tuple[dict[str, str], str]:
        ssecurity = self.creds["ssecurity"]
        minutes = int(time.time() / 60) & 0xFFFFFFFF
        nonce_bytes = secrets.token_bytes(8) + minutes.to_bytes(4, "big")
        nonce = base64.b64encode(nonce_bytes).decode()
        signed_nonce = base64.b64encode(
            hashlib.sha256(
                base64.b64decode(ssecurity) + base64.b64decode(nonce)
            ).digest()
        ).decode()
        key = base64.b64decode(signed_nonce)

        rc4_hash_plain = base64.b64encode(
            hashlib.sha1(f"POST&{path}&data={plaintext}&{signed_nonce}".encode()).digest()
        ).decode()
        rc4_hash = base64.b64encode(rc4_skip(key, rc4_hash_plain.encode())).decode()
        data = base64.b64encode(rc4_skip(key, plaintext.encode())).decode()
        signature = base64.b64encode(
            hashlib.sha1(
                f"POST&{path}&data={data}&rc4_hash__={rc4_hash}&{signed_nonce}".encode()
            ).digest()
        ).decode()
        form = {
            "_nonce": nonce,
            "data": data,
            "rc4_hash__": rc4_hash,
            "signature": signature,
        }
        return form, signed_nonce

    async def _encrypted_post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        host = health_host(self.creds.get("region", "sg"))
        plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        form, signed_nonce = self._build_encrypted_form(path, plaintext)
        url = f"https://{host}{path}"
        identity = (
            f"cUserId={self.creds.get('cUserId')}"
            if self.creds.get("cUserId")
            else f"userId={self.creds.get('userId')}"
        )
        cookie = "; ".join(
            [
                f"serviceToken={self.creds.get('serviceToken')}",
                identity,
                f"PassportDeviceId={self.creds.get('deviceId')}",
                "locale=en",
                f"auth_key={AUTH_KEY}",
            ]
        )
        try:
            async with self._http.post(
                url,
                data=urlencode(form),
                headers={
                    "User-Agent": USER_AGENT,
                    "Cookie": cookie,
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                status = resp.status
                body = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MiApiError(
                f"Network error requesting {urlparse(url).hostname}: {err}"
            ) from err
        if status in (401, 403):
            raise MiAuthError("Mi cloud rejected the session (expired)")
        if status == 429:
            raise MiApiError("Mi cloud rate limit (HTTP 429)", code=429)
        if status < 200 or status > 299:
            raise MiApiError(f"Mi cloud HTTP {status}: {body[:160]}", code=status)
        # Response decryption: try RC4 with skip (app variant), then without,
        # then accept a plain-JSON body.
        sn_key = base64.b64decode(signed_nonce)
        obj = None
        try:
            raw = base64.b64decode(body.strip())
            for fn in (rc4_skip, rc4_plain):
                try:
                    obj = json.loads(fn(sn_key, raw).decode("utf-8", "replace"))
                    break
                except ValueError:
                    obj = None
        except ValueError:
            pass
        if obj is None:
            try:
                obj = json.loads(body)
                _LOGGER.debug(
                    "Mi response was not RC4-encrypted (body starts with): %s", body[:200]
                )
            except ValueError:
                _LOGGER.debug(
                    "Undecryptable Mi response (body starts with): %s", body[:200]
                )
                if body.startswith("<") or "login" in body.lower():
                    raise MiAuthError("Session may be expired (undecryptable response)")
                raise MiApiError("Failed to decrypt Mi response")
        if not isinstance(obj, dict):
            raise MiApiError(f"Unexpected Mi cloud response format ({type(obj).__name__})")
        raw_code = obj.get("code", 0)
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            # a non-numeric code is not "success": report it instead of
            # silently treating the call as OK
            raise MiApiError(f"Mi cloud returned a non-numeric code {raw_code!r}") from None
        if code not in (0,):
            message = f"Mi cloud business error (code {code}): {obj.get('message', '')}"
            if code in AUTH_BUSINESS_CODES:
                raise MiAuthError(message, code=code)
            # any other business error (validation, rate limit, ...) says
            # nothing about the session: do not trigger a re-login for it
            raise MiApiError(message, code=code)
        return obj

    # ------------------------------------------------------------------ public API
    async def async_verify(self) -> None:
        """Validate the session with a cheap authenticated call."""
        await self._encrypted_post(
            "/app/v1/data/get_latest_fitness_data",
            {"params": [{"key": "weight", "limit": 1}]},
        )

    async def async_upload_weight(
        self,
        weight_kg: float,
        timestamp: int,
        tz_units: int,
        zone_offset: int,
        extras: dict[str, float] | None = None,
    ) -> None:
        """Upload one weight measurement, mirroring the app's Health Connect sync.

        `extras` may contain optional body-composition values using the Mi
        value-JSON keys (body_fat_rate, muscle_rate, water_rate, protein_rate,
        visceral_fat, bone_mass).
        """
        value_obj: dict[str, Any] = {
            "weight": weight_kg,
            "time": timestamp,
            "timezone": tz_units,
        }
        for key, val in (extras or {}).items():
            value_obj[key] = val
        value = json.dumps(value_obj, separators=(",", ":"))
        payload = {
            "phone_id": self.creds.get("deviceId") or UPLOAD_SID,
            "data_list": [
                {
                    "sid": UPLOAD_SID,
                    "key": "weight",
                    "time": timestamp,
                    "value": value,
                    "zone_offset": zone_offset,
                    "zone_name": "",
                }
            ],
        }
        await self._encrypted_post("/app/v1/data/up_fitness_data", payload)
