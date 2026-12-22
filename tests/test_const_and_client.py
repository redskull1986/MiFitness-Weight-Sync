"""Pure logic: unit conversion, RC4, cookies, JSON helpers, response codes."""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import json
import os
from email.utils import format_datetime

import pytest

from custom_components.mi_fitness_sync import mi_account as m
from custom_components.mi_fitness_sync.const import MASS_UNITS, to_kg


# ------------------------------------------------------------------ units
@pytest.mark.parametrize(
    ("value", "unit", "kg"),
    [(80.0, "kg", 80.0), (80000, "g", 80.0), (176.37, "lb", 80.0), (12.598, "st", 80.0),
     (2821.9, "oz", 80.0), (80.0, "KG", 80.0)],
)
def test_to_kg_converts_mass_units(value, unit, kg):
    assert to_kg(value, unit) == pytest.approx(kg, abs=0.05)


def test_unknown_or_missing_unit_is_treated_as_kg():
    # documented behaviour (README): unknown unit -> kg, unchanged
    assert to_kg(80.0, "N/A") == 80.0
    assert to_kg(80.0, None) == 80.0


def test_mass_units_listed():
    assert {"kg", "g", "lb", "lbs", "st", "oz"} <= set(MASS_UNITS)


# ------------------------------------------------------------------ crypto
def test_rc4_known_vector():
    assert m.rc4_plain(b"Key", b"Plaintext").hex().upper() == "BBF316E8D940AF0AD3"


def test_rc4_is_symmetric_with_and_without_skip():
    for _ in range(20):
        key, data = os.urandom(16), os.urandom(200)
        assert m.rc4_skip(key, m.rc4_skip(key, data)) == data
        assert m.rc4_plain(key, m.rc4_plain(key, data)) == data


def test_password_hash_is_upper_md5():
    assert m.hash_password("a") == "0CC175B9C0F1B6A831C399E269772661"


# ------------------------------------------------------------------ helpers
def test_as_int():
    assert m._as_int("5", -1) == 5
    assert m._as_int(0, -1) == 0
    assert m._as_int(None, -1) == -1
    assert m._as_int("abc", -1) == -1
    assert m._as_int([], 7) == 7


def test_load_json_object():
    assert m._load_json_object('&&&START&&&{"a": 1}') == {"a": 1}
    assert m._load_json_object("[1, 2]") is None
    assert m._load_json_object('"text"') is None
    assert m._load_json_object("not json") is None


def test_extract_service_token():
    f = m._extract_service_token
    assert f(["serviceToken=abc; Path=/", "x=1"]) == "abc"
    assert f(['miothealth_serviceToken="zz"; Path=/']) == "zz"
    assert f(["serviceToken=; Path=/"]) == ""
    assert f(["notserviceToken=1"]) == ""
    assert f(["serviceToken=one", "serviceToken=two"]) == "two"
    assert f([]) == ""


def test_resolve_region_defaults():
    assert m.resolve_region("") == m.resolve_region(None)
    assert m.resolve_region("de") == "de"


# ------------------------------------------------------------------ cookies
@pytest.fixture
def client():
    return m.MiFitnessClient(None, {})


def test_cookie_set_overwrite_and_delete(client):
    set_cookie = client._set_cookie_from_header
    set_cookie("passToken=abc; Domain=.xiaomi.com; Path=/")
    assert client._cookies["xiaomi.com"]["passToken"] == "abc"
    set_cookie("passToken=def; Max-Age=3600")
    assert client._cookies["xiaomi.com"]["passToken"] == "def"
    set_cookie("passToken=x; Max-Age=0; Domain=xiaomi.com")
    assert "passToken" not in client._cookies["xiaomi.com"]


@pytest.mark.parametrize("deleting", ["a=; Path=/", "a=EXPIRED", "a=deleted", "a=-"])
def test_cookie_values_that_mean_deletion(client, deleting):
    client._set_cookie_from_header("a=1")
    client._set_cookie_from_header(deleting)
    assert "a" not in client._cookies["xiaomi.com"]


def test_cookie_expires_and_max_age_precedence(client):
    past = format_datetime(dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc), usegmt=True)
    future = format_datetime(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1), usegmt=True)
    client._set_cookie_from_header("b=1")
    client._set_cookie_from_header(f"b=2; Expires={past}")
    assert "b" not in client._cookies["xiaomi.com"]
    client._set_cookie_from_header(f"b=3; Expires={future}")
    assert client._cookies["xiaomi.com"]["b"] == "3"
    client._set_cookie_from_header(f"b=4; Max-Age=100; Expires={past}")  # Max-Age wins
    assert client._cookies["xiaomi.com"]["b"] == "4"


def test_cookie_domain_scoping(client):
    client._set_cookie_from_header("e=1; Domain=sts-hlth.io.mi.com")
    assert client._cookies["sts-hlth.io.mi.com"]["e"] == "1"
    assert "e=1" in client._cookie_header("https://sts-hlth.io.mi.com/x")
    assert "e=1" not in client._cookie_header("https://account.xiaomi.com/x")


# ------------------------------------------------------------------ transport
class _Resp:
    def __init__(self, body, status=200, headers=None):
        self._body, self.status = body, status
        outer = headers or {}
        self.headers = type("H", (), {"getall": lambda s, k, d=None: outer.get(k, d or []),
                                      "get": lambda s, k, d=None: None})()

    async def text(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    def __init__(self, resp):
        self._resp = resp

    def post(self, *a, **k):
        return self._resp

    get = post


def test_post_form_stores_cookies_like_get():
    cookies = ["passToken=abc; Domain=.xiaomi.com", "ick=1"]
    session = _Session(_Resp("body", headers={"Set-Cookie": cookies}))
    c = m.MiFitnessClient(session, {})
    status, body, setc = asyncio.run(c._post_form("https://account.xiaomi.com/x", {"a": "b"}))
    assert (status, body) == (200, "body")
    assert c._cookies["xiaomi.com"] == {"passToken": "abc", "ick": "1"}


def _encrypted_client(payload):
    c = m.MiFitnessClient(_Session(_Resp(json.dumps(payload))), {})
    c.creds = {"ssecurity": base64.b64encode(b"k" * 16).decode(), "serviceToken": "t",
               "userId": "1", "region": "de"}
    return c


@pytest.mark.parametrize(
    ("payload", "expected"),
    [({"code": 0}, None), ({"code": "abc"}, m.MiApiError), ([1, 2], m.MiApiError),
     ({"code": 5, "message": "x"}, m.MiApiError), ({"code": 401}, m.MiAuthError),
     ({"code": 403}, m.MiAuthError)],
)
def test_encrypted_post_response_codes(payload, expected):
    c = _encrypted_client(payload)
    if expected is None:
        assert asyncio.run(c._encrypted_post("/x", {})) == payload
    else:
        with pytest.raises(expected):
            asyncio.run(c._encrypted_post("/x", {}))


def test_business_error_is_not_an_auth_error():
    with pytest.raises(m.MiApiError) as err:
        asyncio.run(_encrypted_client({"code": 5})._encrypted_post("/x", {}))
    assert not isinstance(err.value, m.MiAuthError)
