"""NRK's client (broker/clients/nrk.py) against `responses`: renewing radio.nrk.no's session, and the psapi calls.

What NRK answers here is made up in the shapes radio.nrk.no's pages read (the session) and psapi.nrk.no answers (the
manifests).
"""

import json
from typing import TYPE_CHECKING, Any

import pytest
import responses

from broker.clients import nrk

if TYPE_CHECKING:
    import requests

REFRESH = "https://radio.nrk.no/_auth/web/session/token/refresh"
TOKEN_ANSWER = {
    "authState": "loggedIn",
    "version": 2,
    "accessToken": "access-1",
    "idToken": "id-1",
    "expiresIn": 3600,
    "userInfo": {"sub": "nrk-sub-1", "name": "Someone"},
    "identities": [],
    "h": "h-2",
}


def _json(request: requests.PreparedRequest) -> Any:
    body = request.body
    assert isinstance(body, str | bytes)
    return json.loads(body)


def _cookie(request: requests.PreparedRequest) -> str:
    cookie = request.headers["Cookie"]
    assert isinstance(cookie, str)
    return cookie


@responses.activate
def test_renew_swaps_the_cookies_for_a_token_and_keeps_what_nrk_set(monkeypatch):
    monkeypatch.setattr(nrk.time, "time", lambda: 1_000)
    responses.post(
        REFRESH,
        json=TOKEN_ANSWER,
        headers={"Set-Cookie": "nrk-auth-v2=session-3; Path=/_auth/web; Secure; HttpOnly"},
    )

    session = nrk.renew("Cookie: nrk.login=1; nrk-auth-v2=session-1; nrk-auth-h=h-1")

    assert (session.access_token, session.user_id, session.expires_at) == ("access-1", "nrk-sub-1", 4_600)
    assert session.cookie == "nrk.login=1; nrk-auth-v2=session-3; nrk-auth-h=h-1"
    request = responses.calls[0].request
    assert _cookie(request) == "nrk.login=1; nrk-auth-v2=session-1; nrk-auth-h=h-1"
    assert request.headers["X-Auth-CSRF"] == "1"


def test_no_cookies_are_refused_without_asking_nrk():
    with pytest.raises(nrk.SessionRefusedError):
        nrk.renew("just-a-value")


@pytest.mark.parametrize(
    ("header", "cookies"),
    [
        ("a=1; b=2", {"a": "1", "b": "2"}),
        ("Cookie: a=1;b=x=y;", {"a": "1", "b": "x=y"}),
        (" a = 1 ; empty= ; noequals", {"a": "1"}),
        # A browser lists the one with the longer path first.
        ("a=new; a=old", {"a": "new"}),
    ],
)
def test_a_cookie_header_is_read_by_name(header, cookies):
    assert nrk.parse_cookies(header) == cookies


@responses.activate
def test_a_session_nrk_signed_out_is_refused():
    responses.post(REFRESH, status=401)

    with pytest.raises(nrk.SessionRefusedError):
        nrk.renew("nrk-auth-v2=session-1")


@responses.activate
def test_a_logged_out_answer_is_refused():
    responses.post(REFRESH, json={"authState": "loggedOut", "version": 2})

    with pytest.raises(nrk.SessionRefusedError):
        nrk.renew("nrk-auth-v2=session-1")


@responses.activate
def test_a_token_answer_missing_a_part_is_an_error():
    responses.post(REFRESH, json={**TOKEN_ANSWER, "userInfo": {}})

    with pytest.raises(nrk.NrkError):
        nrk.renew("nrk-auth-v2=session-1")


@responses.activate
def test_nrk_down_is_an_error_that_names_no_secret():
    responses.post(REFRESH, status=503)

    with pytest.raises(nrk.NrkError) as raised:
        nrk.renew("nrk-auth-v2=secret-cookie")

    assert "secret-cookie" not in str(raised.value)


@responses.activate
def test_an_episodes_progress_is_asked_for_by_show_and_episode_with_the_token():
    url = "https://psapi.nrk.no/radio/userdata/nrk-sub-1/progress/podcastepisode/dagsnytt_atten%7Cl_1"
    responses.get(url, json={"progress": "finished"})

    assert nrk.episode_progress("access-1", "nrk-sub-1", "dagsnytt_atten", "l_1") == {"progress": "finished"}
    assert responses.calls[0].request.headers["Authorization"] == "Bearer access-1"


@responses.activate
def test_an_episode_not_started_has_no_progress():
    url = "https://psapi.nrk.no/radio/userdata/nrk-sub-1/progress/podcastepisode/dagsnytt_atten%7Cl_1"
    responses.get(url, status=404)

    assert nrk.episode_progress("access-1", "nrk-sub-1", "dagsnytt_atten", "l_1") is None


@responses.activate
def test_a_position_is_put_as_radio_nrk_no_puts_it():
    url = "https://psapi.nrk.no/radio/userdata/nrk-sub-1/progress/podcastepisode/dagsnytt_atten%7Cl_1"
    responses.put(url, status=204)

    nrk.put_progress("access-1", "nrk-sub-1", "dagsnytt_atten", "l_1", "PT17M37S")

    assert _json(responses.calls[0].request) == {"position": "PT17M37S", "startPlaybackPosition": "PT17M37S"}


@responses.activate
def test_a_refused_token_is_a_refused_session():
    responses.get("https://psapi.nrk.no/radio/userdata/nrk-sub-1/progress/podcastepisode/show%7Cep", status=401)

    with pytest.raises(nrk.SessionRefusedError):
        nrk.episode_progress("access-1", "nrk-sub-1", "show", "ep")


@responses.activate
def test_a_missing_episode_is_not_found():
    responses.get("https://psapi.nrk.no/playback/manifest/podcast/nope", status=404)

    with pytest.raises(nrk.NotFoundError):
        nrk.manifest("nope")


RADIO = {"nrk.login": "1", "nrk-auth-v2": "s-1"}


@pytest.mark.parametrize(
    "pasted",
    [
        "Cookie: nrk.login=1; nrk-auth-v2=s-1",
        json.dumps(
            [
                {"name": "nrk.login", "value": "1", "domain": ".nrk.no"},
                {"name": "nrk-auth-v2", "value": "s-1", "domain": "radio.nrk.no"},
                {"name": "idp", "value": "x", "domain": "innlogging.nrk.no"},
            ]
        ),
        json.dumps({"cookies": [{"name": "nrk.login", "value": "1"}, {"name": "nrk-auth-v2", "value": "s-1"}]}),
        json.dumps(RADIO),
        (
            "# Netscape HTTP Cookie File\n"
            ".nrk.no\tTRUE\t/\tTRUE\t0\tnrk.login\t1\n"
            "#HttpOnly_radio.nrk.no\tFALSE\t/\tTRUE\t0\tnrk-auth-v2\ts-1\n"
            "innlogging.nrk.no\tFALSE\t/\tTRUE\t0\tidp\tx\n"
        ),
        "Name\tValue\tDomain\nnrk.login\t1\t.nrk.no\nnrk-auth-v2\ts-1\tradio.nrk.no\nidp\tx\tinnlogging.nrk.no\n",
        "nrk.login\t1\nnrk-auth-v2\ts-1",
    ],
)
def test_pasted_cookies_are_read_in_any_shape_keeping_radio_nrk_nos(pasted):
    assert nrk.read_pasted_cookies(pasted) == RADIO


def test_pasted_cookies_keep_those_the_token_refresh_is_sent():
    pasted = [
        {"name": "nrk.login", "value": "old", "domain": "radio.nrk.no", "path": "/auth"},
        {"name": "nrk.login", "value": "1", "domain": "radio.nrk.no", "path": "/_auth"},
        {"name": "nrk.login", "value": "root", "domain": "radio.nrk.no", "path": "/"},
        {"name": "nrk-auth-v2", "value": "s-1", "domain": "radio.nrk.no", "path": "/_auth/web"},
        {"name": "other", "value": "x", "domain": "radio.nrk.no", "path": "/_auth/webby"},
    ]
    netscape = "".join(f"radio.nrk.no\tFALSE\t{c['path']}\tTRUE\t0\t{c['name']}\t{c['value']}\n" for c in pasted)
    table = "".join(f"{c['name']}\t{c['value']}\t{c['domain']}\t{c['path']}\n" for c in pasted)

    for text in (json.dumps(pasted), netscape, table):
        assert nrk.read_pasted_cookies(text) == RADIO


@pytest.mark.parametrize("pasted", ["", "[not json", "[1, 2]", "just-a-value"])
def test_nothing_usable_reads_as_no_cookies(pasted):
    assert nrk.read_pasted_cookies(pasted) == {}
