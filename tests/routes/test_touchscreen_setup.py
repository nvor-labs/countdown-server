"""Test how a touchscreen's owner's phone gets to its phone wizard: the version at pairing, and /device/<id>/setup.

The touchscreen's QR code says which version it runs. Pairing keeps that release's tag, and /device/<id>/setup sends
the phone to that tag's wizard (/wizard/<tag>/, which Caddy serves) once its bundle is unpacked, waiting for the fetch
until then (services/wizard_bundles.py, whose own tests are tests/services/test_wizard_bundles.py).
"""

from urllib.parse import parse_qs, urlparse

import pytest
from countdown_api import fixtures
from countdown_api.models import SetupWizardStatus

from broker.db import db
from broker.models import Device
from broker.services import pairing, wizard_bundles
from tests.conftest import USER
from tests.routes.test_pairing_token import token_for_secret
from tests.routes.test_touchscreen_soloist import KEY, _save
from tests.routes.test_touchscreen_spotify_sign_in import ASKED, CALLBACK_URL, CODE, SIGN_INS_URL
from tests.routes.test_touchscreens import SECRET, _auth, _paired, _registered

TAG = "v2.54.0-beta"
VERSION = f"{TAG}+5e8c0aa1b2c3d4e5f60718293a4b5c6d7e8f9012"
# The contract's examples of how a bundle stands (SetupWizardStatus), `wizard_ready` being TAG's for its own device.
WIZARD = fixtures.load("setup_wizard.json")
FETCHING, FAILED, NONE = WIZARD["wizard_fetching"], WIZARD["wizard_failed"], WIZARD["wizard_none"]


@pytest.fixture
def fetches(monkeypatch):
    """Keep the bundles' fetches from running: return the tags asked for, for a test to finish as it likes."""
    started = []
    monkeypatch.setattr(wizard_bundles, "_start", lambda _app, tag: started.append(tag))
    return started


def _pair_by_token(client, version=VERSION):
    body = {"token": token_for_secret(SECRET)} | ({"version": version} if version is not None else {})
    return client.post("/pair/token", json=body)


def _tag(app, device_id):
    with app.app_context():
        return db.session.get_one(Device, device_id).wizard_tag


def _unpacked(app, tag=TAG):
    """Put a bundle in place, as a fetch that worked leaves it."""
    with app.app_context():
        folder = wizard_bundles._root() / tag
    folder.mkdir(parents=True)
    (folder / "index.html").write_text("<!doctype html>")


def _wizard_paired(app, client, version=VERSION):
    device_id = _registered(app, client)
    assert _pair_by_token(client, version).status_code == 200
    return device_id


def _state(client, device_id, method="GET"):
    """Ask how the touchscreen's wizard stands, or post to try again; return the answer, a SetupWizardStatus."""
    body = WIZARD["empty"] if method == "POST" else None
    response = client.open(f"/device/{device_id}/setup/wizard", method=method, json=body)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    SetupWizardStatus.model_validate(response.get_json())
    return response.get_json()


def _ready(device_id):
    """Return the contract's example of a bundle that is ready, as it is for this touchscreen."""
    ready = WIZARD["wizard_ready"]
    assert ready["url"] == f"/wizard/{TAG}/?device={WIZARD['device_id']}"
    return ready | {"url": ready["url"].replace(WIZARD["device_id"], device_id)}


# --- the version at pairing -----------------------------------------------------------------------


def test_pairing_keeps_the_release_the_touchscreen_says_it_runs(app, client):
    device_id = _registered(app, client)

    response = _pair_by_token(client)

    assert response.get_json() == {"status": "paired", "type": "touchscreen", "device_id": device_id}
    assert _tag(app, device_id) == TAG


@pytest.mark.parametrize(
    "version",
    [
        None,
        "",
        "main",
        "2.54.0",
        "v2.54",
        "v2.54.0-rc1",
        "v2.54.0-beta/../..",
        "../v2.54.0",
        "V2.54.0",
        f"v2.54.0+{'c' * 200}",
    ],
)
def test_a_version_that_isnt_a_releases_pairs_with_no_wizard(app, client, version):
    device_id = _registered(app, client)

    assert _pair_by_token(client, version).status_code == 200

    assert _tag(app, device_id) is None


@pytest.mark.parametrize(
    ("version", "tag"),
    [
        ("v2.53.0+1ada1d2", "v2.53.0"),
        ("v2.54.0-beta.3+5e8c0aa", "v2.54.0-beta.3"),
        ("v10.0.12", "v10.0.12"),
        # A "+" the link didn't encode, as a query string reads it.
        ("v2.54.0-beta 5e8c0aa", "v2.54.0-beta"),
    ],
)
def test_the_tag_is_the_part_before_the_commit(version, tag):
    assert wizard_bundles.tag_of(version) == tag


def test_pairing_again_with_another_version_replaces_the_tag(app, client):
    device_id = _wizard_paired(app, client)

    _pair_by_token(client, "v2.55.0+0000000")
    assert _tag(app, device_id) == "v2.55.0"
    # And with none, as a link without one would: no version's wizard is kept from an earlier pairing.
    _pair_by_token(client, None)
    assert _tag(app, device_id) is None


def test_a_typed_code_carries_the_version_too(app, client):
    device_id = _registered(app, client)
    with app.app_context():
        code = pairing.issue_code(device_id)

    response = client.post("/pair/add", data={"code": code, "version": VERSION})

    # A touchscreen goes on to its setup, as one paired by its token does.
    assert (response.status_code, response.headers["Location"]) == (302, f"/device/{device_id}/setup")
    assert _tag(app, device_id) == TAG


def test_a_touchscreen_that_changes_hands_loses_its_wizard_until_it_is_paired_again(app, client):
    device_id = _wizard_paired(app, client)

    with app.app_context():
        pairing.claim(db.session.get_one(Device, device_id), "someone-new")
        db.session.commit()

    assert _tag(app, device_id) is None


def test_an_e_paper_screen_keeps_no_version(app, client, register_device):
    device_id, _ = register_device(SECRET)

    assert _pair_by_token(client).get_json()["type"] == "epaper"

    assert _tag(app, device_id) is None
    assert client.get(f"/device/{device_id}/setup").headers["Location"] == "/pair/done"


def test_the_pairing_page_has_what_its_script_sends_the_version_with(app, client):
    _registered(app, client)

    token = token_for_secret(SECRET)
    html = client.get(f"/pair/add?v={VERSION.replace('+', '%2B')}&t={token}").get_data(as_text=True)

    # The script reads ?v= from the link itself, and sends it with the token and, through the form's hidden field,
    # with a typed code (tests/browser/pair.test.cjs).
    assert f'<script src="/static/pair.js" data-token="{token}"' in html
    assert '<input type="hidden" name="version" id="code-version" value="">' in html


def test_the_screens_link_goes_on_to_pairing_with_all_it_carries(client):
    token = token_for_secret(SECRET)
    response = client.get(f"/pair?t={token}&code=ABC123&v={VERSION.replace('+', '%2B')}")

    assert response.status_code == 302
    target = urlparse(response.headers["Location"])
    assert target.path == "/pair/add"
    assert parse_qs(target.query) == {"t": [token], "code": ["ABC123"], "v": [VERSION]}


def test_the_screens_link_needs_the_login(anonymous_client):
    assert anonymous_client.get(f"/pair?t={token_for_secret(SECRET)}").status_code == 401


# --- /device/<id>/setup ---------------------------------------------------------------------------


def test_with_its_bundle_unpacked_the_phone_goes_to_the_wizard(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _unpacked(app)

    response = client.get(f"/device/{device_id}/setup")

    assert response.status_code == 303
    assert response.headers["Location"] == f"/wizard/{TAG}/?device={device_id}"
    assert fetches == []
    assert _state(client, device_id) == _ready(device_id)


def test_without_it_the_fetch_starts_once_and_the_page_waits(app, client, fetches):
    device_id = _wizard_paired(app, client)

    page = client.get(f"/device/{device_id}/setup")

    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    html = page.get_data(as_text=True)
    assert "/static/touchscreen_setup.css" in html
    assert '<div class="step" id="wizardWait">' in html
    assert '<div class="step" id="wizardFailed" hidden>' in html
    # Its script (tests/browser/wizard_wait.test.cjs) asks how the fetch stands, as it was still fetching.
    assert '<script src="/static/wizard_wait.js"' in html
    assert f'data-status-url="/device/{device_id}/setup/wizard" data-state="fetching"></script>' in html
    # Asked again, by the page or by a second phone, it is the same fetch.
    assert _state(client, device_id) == FETCHING
    assert client.get(f"/device/{device_id}/setup").status_code == 200
    assert fetches == [TAG]
    # Once it is in place the page is told where to go, and the setup's address goes there itself.
    _unpacked(app)
    assert _state(client, device_id) == _ready(device_id)
    assert client.get(f"/device/{device_id}/setup").status_code == 303


def test_a_fetch_that_failed_says_so_until_the_phone_tries_again(app, client, monkeypatch):
    device_id = _wizard_paired(app, client)
    attempts = []

    def fail(_tag):
        attempts.append(_tag)
        msg = "GitHub answered 404 for the archive"
        raise wizard_bundles.BundleError(msg)

    monkeypatch.setattr(wizard_bundles, "fetch", fail)
    monkeypatch.setattr(wizard_bundles, "_start", wizard_bundles._run)

    html = client.get(f"/device/{device_id}/setup").get_data(as_text=True)

    assert '<div class="step" id="wizardFailed">' in html
    assert '<div class="step" id="wizardWait" hidden>' in html
    assert "Try again" in html
    assert 'data-state="failed"></script>' in html
    # Neither the page's questions nor a reload fetch it again: only the button does.
    assert _state(client, device_id) == FAILED
    assert client.get(f"/device/{device_id}/setup").status_code == 200
    assert attempts == [TAG]
    assert _state(client, device_id, "POST") == FAILED
    assert attempts == [TAG, TAG]
    # No other version's wizard stands in, whatever else is unpacked.
    _unpacked(app, "v2.53.0")
    assert _state(client, device_id) == FAILED


def test_trying_again_is_json_from_the_sites_own_page(app, client, fetches):
    device_id = _wizard_paired(app, client)
    url = f"/device/{device_id}/setup/wizard"

    assert client.post(url, data={}).status_code == 400
    assert client.post(url, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert fetches == []


def test_a_touchscreen_that_sent_no_version_is_to_be_updated(app, client, fetches):
    device_id = _wizard_paired(app, client, version=None)

    page = client.get(f"/device/{device_id}/setup")

    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert '<div class="step" id="wizardNone">' in html
    assert "Your touchscreen needs an update." in html
    assert "scan the code on its screen again" in html
    assert '<div class="step" id="wizardWait" hidden>' in html
    assert 'data-state="none"></script>' in html
    assert _state(client, device_id) == NONE
    assert _state(client, device_id, "POST") == NONE
    assert fetches == []


def test_one_set_up_already_is_told_it_is_ready(app, client):
    device_id = _paired(app, client)
    assert _save(client, device_id).status_code == 204

    response = client.get(f"/device/{device_id}/setup")

    assert (response.status_code, response.headers["Location"]) == (302, "/pair/done")


def test_only_its_owner_sees_a_screens_setup(app, client, anonymous_client, fetches):
    device_id = _wizard_paired(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"

    for url in (f"/device/{device_id}/setup", f"/device/{device_id}/setup/wizard"):
        assert someone.get(url).status_code == 404
        assert anonymous_client.get(url).status_code == 401
    assert fetches == []


# --- back from Spotify -----------------------------------------------------------------------------


def test_spotify_sends_the_phone_back_to_the_setup(app, client, anonymous_client):
    device_id = _wizard_paired(app, client)
    sign_in = client.post(SIGN_INS_URL, json=ASKED, headers=_auth()).get_json()["id"]

    back = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})
    assert (back.status_code, back.headers["Location"]) == (302, f"/device/{device_id}/setup")


def test_a_touchscreen_with_a_key_is_set_up_so_its_pages_say_so(app, client, anonymous_client):
    device_id = _paired(app, client)
    assert _save(client, device_id).status_code == 204

    sign_in = client.post(SIGN_INS_URL, json=ASKED, headers=_auth()).get_json()["id"]
    page = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})
    assert page.status_code == 200
    assert "signed in on the touchscreen" in page.get_data(as_text=True)


# --- /device/<id>/soloist-key ----------------------------------------------------------------------


def test_with_no_key_the_phone_goes_to_the_wizards_key_step(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _unpacked(app)

    response = client.get(f"/device/{device_id}/soloist-key")

    assert response.status_code == 303
    assert response.headers["Location"] == f"/wizard/{TAG}/?device={device_id}&step=soloist_key"
    assert fetches == []


def test_with_no_key_and_no_bundle_yet_the_page_waits_for_the_key_step(app, client, fetches):
    device_id = _wizard_paired(app, client)

    page = client.get(f"/device/{device_id}/soloist-key")

    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    html = page.get_data(as_text=True)
    assert '<div class="step" id="wizardWait">' in html
    # Its script goes to the wizard at the key step once it is there (tests/browser/wizard_wait.test.cjs).
    assert (
        f'data-status-url="/device/{device_id}/setup/wizard" data-state="fetching"'
        ' data-step-query="&amp;step=soloist_key"></script>'
    ) in html
    assert fetches == [TAG]


def test_a_touchscreen_that_has_a_key_is_told_so(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _unpacked(app)
    assert _save(client, device_id, KEY).status_code == 204

    page = client.get(f"/device/{device_id}/soloist-key")

    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    html = page.get_data(as_text=True)
    assert "/static/touchscreen_setup.css" in html
    assert "Your touchscreen already has its key." in html
    assert KEY not in html


def test_one_that_sent_no_version_is_to_be_updated_for_its_key_too(app, client, fetches):
    device_id = _wizard_paired(app, client, version=None)

    html = client.get(f"/device/{device_id}/soloist-key").get_data(as_text=True)

    assert '<div class="step" id="wizardNone">' in html
    assert fetches == []


def test_only_its_owner_opens_a_touchscreens_key_page_and_an_e_paper_screen_has_none(
    app, client, anonymous_client, register_device, fetches
):
    device_id = _wizard_paired(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"
    epaper, _ = register_device("an-e-paper-screens-secret-0001")
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(epaper), USER) == epaper

    assert someone.get(f"/device/{device_id}/soloist-key").status_code == 404
    assert anonymous_client.get(f"/device/{device_id}/soloist-key").status_code == 401
    assert client.get(f"/device/{epaper}/soloist-key").status_code == 404
    assert fetches == []


# --- /device/<id>/location ------------------------------------------------------------------------


def _finished(client, device_id):
    """Have the touchscreen be set up: its key saved, and it says it has finished."""
    assert _save(client, device_id, KEY).status_code == 204
    assert client.put("/api/devices/setup", json={"finished": True}, headers=_auth()).status_code == 200


def test_a_set_up_touchscreens_location_code_goes_to_the_wizards_location_step(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _finished(client, device_id)
    _unpacked(app)

    response = client.get(f"/device/{device_id}/location")

    assert response.status_code == 303
    assert response.headers["Location"] == f"/wizard/{TAG}/?device={device_id}&step=location"
    assert fetches == []


def test_with_no_bundle_yet_the_location_page_waits_for_the_location_step(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _finished(client, device_id)

    page = client.get(f"/device/{device_id}/location")

    assert page.status_code == 200
    assert page.headers["Cache-Control"] == "no-store"
    assert 'data-state="fetching" data-step-query="&amp;step=location"></script>' in page.get_data(as_text=True)
    assert fetches == [TAG]


def test_a_touchscreen_still_being_set_up_goes_to_its_setup_from_the_location_code(app, client, fetches):
    device_id = _wizard_paired(app, client)
    _unpacked(app)

    response = client.get(f"/device/{device_id}/location")

    assert response.status_code == 303
    assert response.headers["Location"] == f"/wizard/{TAG}/?device={device_id}"


def test_only_its_owner_opens_a_touchscreens_location_page_and_an_e_paper_screen_has_none(
    app, client, anonymous_client, register_device, fetches
):
    device_id = _wizard_paired(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"
    epaper, _ = register_device("an-e-paper-screens-secret-0002")
    with app.app_context():
        assert pairing.redeem_code(pairing.issue_code(epaper), USER) == epaper

    assert someone.get(f"/device/{device_id}/location").status_code == 404
    assert anonymous_client.get(f"/device/{device_id}/location").status_code == 401
    assert client.get(f"/device/{epaper}/location").status_code == 404
    assert client.get("/device/no-such-device/location").status_code == 404
    assert fetches == []


def test_a_refused_sign_in_does_not_go_on(app, client, anonymous_client):
    _paired(app, client)
    sign_in = client.post(SIGN_INS_URL, json=ASKED, headers=_auth()).get_json()["id"]

    page = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "error": "access_denied"})

    assert page.status_code == 200
    assert "didn't sign you in" in page.get_data(as_text=True)


def test_an_unpaired_touchscreens_sign_in_does_not_go_on(app, client, anonymous_client):
    _registered(app, client)
    sign_in = client.post(SIGN_INS_URL, json=ASKED, headers=_auth()).get_json()["id"]

    page = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})

    assert page.status_code == 200
