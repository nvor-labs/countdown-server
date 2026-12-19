"""Test the look of the pages a touchscreen's setup sends its owner's phone through, and of no other page.

The pairing page for a touchscreen's token, the wait for its wizard, the Spotify sign-in's answer, a Soloist key it
already has and "ready" look like the setup the touchscreen shows beside them (templates/touchscreen_base.html). The
same pairing page for an e-paper screen, and the rest of the settings site, look as they always have
(templates/base.html).
"""

import pytest

from tests.routes.test_pairing_token import SCREEN_SECRET, token_for_secret
from tests.routes.test_touchscreen_soloist import _save
from tests.routes.test_touchscreen_spotify_sign_in import CALLBACK_URL
from tests.routes.test_touchscreens import SECRET, _paired, _register

STYLESHEET = "/static/touchscreen_setup.css"
# Only base.html has the settings site's logo and its webfonts.
SITE_MARKS = ("countdown-pill.svg", "fonts.googleapis.com")
# The pairing page's script, the same one whichever look the page has.
PAIR_SCRIPT = '<script src="/static/pair.js"'


def _is_setup_look(html):
    return STYLESHEET in html and not any(mark in html for mark in SITE_MARKS)


def _is_site_look(html):
    return STYLESHEET not in html and all(mark in html for mark in SITE_MARKS)


def _html(response):
    assert response.status_code == 200
    return response.get_data(as_text=True)


# --- the pairing page -----------------------------------------------------------------------------


def test_the_pairing_page_for_a_registered_touchscreens_token_looks_like_its_setup(client):
    assert _register(client).status_code == 201

    html = _html(client.get(f"/pair/add?t={token_for_secret(SECRET)}"))

    assert _is_setup_look(html)
    # The same page underneath: its words, its script and its fallback form.
    assert "Connecting to your device…" in html
    assert PAIR_SCRIPT in html
    assert 'data-settings-url="/device"' in html
    assert 'action="/pair/add"' in html
    assert 'name="code"' in html


def test_the_pairing_page_for_an_e_paper_screens_token_looks_as_it_did(client, register_device):
    register_device(SCREEN_SECRET)

    html = _html(client.get(f"/pair/add?t={token_for_secret()}"))

    assert _is_site_look(html)
    assert PAIR_SCRIPT in html


@pytest.mark.parametrize("query", ["", f"?t={token_for_secret()}", "?t=not-a-token", "?code=ABC234"])
def test_the_pairing_page_with_no_registered_touchscreen_to_go_by_looks_as_it_did(client, query):
    assert _is_site_look(_html(client.get(f"/pair/add{query}")))


def test_a_wrong_code_is_refused_on_the_settings_sites_own_page(client):
    assert _register(client).status_code == 201

    html = _html(client.post("/pair/add", data={"code": "NOPE12"}))

    assert _is_site_look(html)
    assert "That code is invalid or has expired." in html


# --- the pages after it ---------------------------------------------------------------------------


def test_the_wait_for_the_wizard_looks_like_the_setup(app, client):
    _paired(app, client)

    html = _html(client.get("/device/setup"))

    assert _is_setup_look(html)
    assert "One moment…" in html
    assert 'class="mark is-problem"' in html


def test_the_ready_page_looks_like_the_setup(app, client):
    _paired(app, client)

    html = _html(client.get("/pair/done"))

    assert _is_setup_look(html)
    assert "Your screen is ready." in html
    assert 'class="mark"' in html


def test_the_spotify_sign_ins_answer_looks_like_the_setup(anonymous_client):
    spent = _html(anonymous_client.get("/spotify/sign-in", query_string={"id": "no-such-sign-in"}))
    assert _is_setup_look(spent)
    assert "This code has expired." in spent

    assert _is_setup_look(_html(anonymous_client.get(CALLBACK_URL, query_string={"state": "none", "code": "x"})))


def test_the_soloist_key_page_for_a_touchscreen_that_has_one_looks_like_the_setup(app, client):
    device_id = _paired(app, client)
    assert _save(client, device_id).status_code == 204

    saved = _html(client.get(f"/device/{device_id}/soloist-key"))

    assert _is_setup_look(saved)
    assert "already has its key" in saved
    assert 'class="mark"' in saved


def test_the_setup_pages_name_no_app(app, client, anonymous_client):
    device_id = _paired(app, client)
    pages = [
        client.get(f"/pair/add?t={token_for_secret(SECRET)}"),
        client.get("/device/setup"),
        client.get("/pair/done"),
        anonymous_client.get("/spotify/sign-in"),
    ]
    # Once it has its key, which ends its setup.
    assert _save(client, device_id).status_code == 204
    pages.append(client.get(f"/device/{device_id}/soloist-key"))

    for page in pages:
        assert "max mix" not in _html(page).lower()


# --- every other page -----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/about", "/device", "/account"])
def test_the_settings_sites_own_pages_look_as_they_did(app, client, path):
    _paired(app, client)

    assert STYLESHEET not in _html(client.get(path))
