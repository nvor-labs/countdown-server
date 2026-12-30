"""Test a touchscreen's setup that it and its owner's phone both follow: GET and PUT /api/devices/setup and the phone.

A touchscreen takes part by reporting (PUT), first as soon as it has registered, with its first Spotify sign-in's
challenge. From then on the broker works out the step, both ask for it, and the phone's wizard acts on it through
its API (/device/<id>/setup/api/..., test_touchscreen_setup_api.py has the location step's).
"""

from datetime import UTC, datetime, timedelta

import pytest
from countdown_api import fixtures
from countdown_api.models import SetupError, SetupSoloistKeyRequest, SetupSpotifyTarget, SetupStatus
from sqlalchemy import delete

from broker.db import db
from broker.models import Device, SoloistKey, SpotifySignIn, TouchscreenSetup
from broker.services import pairing, touchscreen_setup
from tests.conftest import USER
from tests.routes.test_touchscreen_soloist import KEY, KEY_URL
from tests.routes.test_touchscreen_spotify_sign_in import CALLBACK_URL, CODE, SIGN_INS_URL
from tests.routes.test_touchscreens import TOUCHSCREEN, _auth, _registered

SETUP_URL = "/api/devices/setup"
START = TOUCHSCREEN["setup_start"]
DEVICE_NAME = TOUCHSCREEN["setup_soloist_report"]["soloist_device"]
# The contract's examples of what the phone wizard's API takes and answers.
WIZARD = fixtures.load("setup_wizard.json")


def _report(client, body):
    response = client.put(SETUP_URL, json=body, headers=_auth())
    assert response.status_code == 200
    return SetupStatus.model_validate(response.get_json())


def _status(client):
    response = client.get(SETUP_URL, headers=_auth())
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    return SetupStatus.model_validate(response.get_json())


def _pair(app, client, device_id):
    with app.app_context():
        code = pairing.issue_code(device_id)
    assert client.post("/pair/add", data={"code": code}).status_code == 302


def _following(app, client, start=START):
    """Register the contract's touchscreen, have it report as it does at once, and pair it; return its device id."""
    device_id = _registered(app, client)
    assert _report(client, start).step == "account"
    _pair(app, client, device_id)
    return device_id


def _phone(client, device_id):
    return client.get(f"/device/{device_id}/setup")


def _api(client, device_id, path, body=None):
    """Call the phone wizard's API as its page does: JSON, from the site's own page."""
    return client.post(
        f"/device/{device_id}/setup/api/{path}", json=body or {}, headers={"Sec-Fetch-Site": "same-origin"}
    )


def _to_spotify(client, device_id):
    """Have the phone's wizard ask where to sign in at the Spotify step; return the id of the sign-in it is sent to."""
    response = _api(client, device_id, "spotify", WIZARD["empty"])
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    # The contract's SetupSpotifyTarget, as its example: the address of a sign-in on this site, as a path.
    answer, example = response.get_json(), WIZARD["spotify_target"]
    SetupSpotifyTarget.model_validate(answer)
    assert answer.keys() == example.keys()
    prefix = "/spotify/sign-in?id="
    assert example["url"].startswith(prefix)
    assert answer["url"].startswith(prefix)
    assert len(answer["url"]) == len(example["url"])
    return answer["url"].removeprefix(prefix)


def _refused(response, error):
    """Whether the wizard's call was refused as the contract's example of the error: its status and its SetupError."""
    example = WIZARD["errors"][error]
    SetupError.model_validate(response.get_json())
    return (response.status_code, response.get_json()) == (example["status"], example["body"])


def _skip(client, device_id):
    return _api(client, device_id, "location/skip")


def _signed_in(client, anonymous_client, device_id):
    """Take the phone to Spotify and back, and have the touchscreen take the code; return the sign-in's id.

    The touchscreen has yet to say it has exchanged the code (_spotify_done).
    """
    sign_in = _to_spotify(client, device_id)
    back = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})
    assert back.headers["Location"] == f"/device/{device_id}/setup"
    taken = client.get(f"{SIGN_INS_URL}/{sign_in}", headers=_auth())
    assert taken.get_json() == {"status": "done", "code": CODE}
    return sign_in


def _spotify_done(client, anonymous_client, device_id):
    """Go through Spotify, as far as the Soloist key: the touchscreen takes the code and says it has signed in."""
    _signed_in(client, anonymous_client, device_id)
    assert _report(client, TOUCHSCREEN["setup_spotify_report"]).step == "soloist_key"


def _key_saved(client, anonymous_client, device_id):
    """Go through Spotify and the Soloist key, as far as the step the touchscreen's Soloist signs in at."""
    _spotify_done(client, anonymous_client, device_id)
    assert _api(client, device_id, "soloist-key", {"api_key": KEY}).status_code == 204


# --- taking part ----------------------------------------------------------------------------------


def test_a_touchscreen_that_has_reported_nothing_takes_no_part(app, client):
    _registered(app, client)

    response = client.get(SETUP_URL, headers=_auth())

    assert response.status_code == 404
    assert response.get_json()["error"]


def test_its_first_report_comes_before_it_is_paired_and_keeps_its_challenge(app, client):
    device_id = _registered(app, client)

    status = _report(client, START)

    assert status == SetupStatus.model_validate(TOUCHSCREEN["setup_account"])
    assert _status(client).step == "account"
    with app.app_context():
        setup = db.session.get_one(TouchscreenSetup, device_id)
        assert (setup.spotify_client_id, setup.spotify_code_challenge, setup.spotify_scope) == (
            START["spotify"]["client_id"],
            START["spotify"]["code_challenge"],
            START["spotify"]["scope"],
        )


def test_an_empty_report_only_says_it_takes_part(app, client):
    _registered(app, client)

    assert _report(client, {}).step == "account"


def test_a_report_keeps_what_it_leaves_out(app, client):
    device_id = _following(app, client)
    _report(client, {"soloist_device": DEVICE_NAME})

    status = _report(client, {"phone_paired": True})

    assert status.soloist_device == DEVICE_NAME
    with app.app_context():
        setup = db.session.get_one(TouchscreenSetup, device_id)
        assert setup.phone_paired
        assert setup.spotify_code_challenge == START["spotify"]["code_challenge"]


def test_a_report_that_isnt_one_is_refused(app, client):
    _registered(app, client)

    for wrong in ({"step": "done"}, {"finished": "yes"}, {"soloist_device": ""}, {"spotify": {"client_id": "x"}}):
        assert client.put(SETUP_URL, json=wrong, headers=_auth()).status_code == 400
    assert client.put(SETUP_URL, data="not json", headers=_auth()).status_code == 400
    assert client.get(SETUP_URL, headers=_auth()).status_code == 404


def test_an_e_paper_screen_has_no_setup(register_device, anonymous_client):
    _, secret = register_device()

    assert anonymous_client.get(SETUP_URL, headers=_auth(secret)).status_code == 409
    assert anonymous_client.put(SETUP_URL, json={}, headers=_auth(secret)).status_code == 409


def test_both_need_the_device_or_its_owner(app, client, anonymous_client):
    device_id = _following(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"

    # Its owner's phone asks with their login, on the settings site.
    owners = client.get(SETUP_URL, query_string={"device_id": device_id})
    assert owners.status_code == 200
    assert owners.get_json()["step"] == "spotify"
    assert client.get(SETUP_URL).status_code == 400
    assert someone.get(SETUP_URL, query_string={"device_id": device_id}).status_code == 404
    assert anonymous_client.get(SETUP_URL, query_string={"device_id": device_id}).status_code == 401
    # Only the touchscreen reports.
    assert client.put(SETUP_URL, json={}).status_code == 401
    assert anonymous_client.put(SETUP_URL, json={}, headers=_auth("not-its-secret-at-all")).status_code == 401


# --- the steps, in order --------------------------------------------------------------------------


def test_the_whole_setup_runs_in_step_from_pairing_to_done(app, client, anonymous_client):
    device_id = _following(app, client)
    # Paired: the phone hasn't got to Spotify yet, so there is no sign-in to tell the touchscreen of.
    assert _status(client) == SetupStatus(step="spotify")

    # The phone goes straight on to Spotify, on a sign-in the broker made from the touchscreen's challenge.
    sign_in = _to_spotify(client, device_id)
    told = _status(client)
    assert told.step == "spotify"
    assert told.spotify_sign_in is not None
    assert told.spotify_sign_in.id == sign_in
    assert str(told.spotify_sign_in.redirect_uri).endswith(CALLBACK_URL)
    assert 0 < told.spotify_sign_in.expires_in <= 600
    with app.app_context():
        made = db.session.get_one(SpotifySignIn, sign_in)
        assert (made.device_id, made.code_challenge) == (device_id, START["spotify"]["code_challenge"])
    # Asking again doesn't make another.
    assert _to_spotify(client, device_id) == sign_in

    # Back from Spotify the phone waits, on the same step, while the touchscreen takes the code.
    back = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "code": CODE})
    assert back.headers["Location"] == f"/device/{device_id}/setup"
    waiting = _api(client, device_id, "spotify")
    assert (waiting.status_code, waiting.get_json()) == (200, {"url": None})
    # The touchscreen is still told which sign-in, to take its code.
    assert _status(client).spotify_sign_in.id == sign_in
    assert client.get(f"{SIGN_INS_URL}/{sign_in}", headers=_auth()).get_json() == {"status": "done", "code": CODE}
    assert _status(client) == SetupStatus(step="spotify")

    # The touchscreen exchanges the code and says it has, which ends the step: the owner pastes the touchscreen's key.
    assert _report(client, TOUCHSCREEN["setup_spotify_report"]).step == "soloist_key"
    assert _status(client) == SetupStatus(step="soloist_key")
    assert _refused(_api(client, device_id, "spotify"), "not_at_step")
    assert _refused(_api(client, device_id, "soloist-key", {"api_key": ""}), "invalid")
    assert _api(client, device_id, "soloist-key", {"api_key": f" {KEY}\n"}).status_code == 204
    assert client.get(KEY_URL, headers=_auth()).get_json()["api_key"] == KEY

    # Its Soloist signs in when they pick it in Spotify, by the name the touchscreen reported.
    assert _report(client, {"soloist_device": DEVICE_NAME}).step == "soloist_sign_in"
    assert _status(client).soloist_device == DEVICE_NAME

    # Then where it is, which the owner may leave for later (test_touchscreen_setup_api.py has the rest).
    located = _report(client, TOUCHSCREEN["setup_soloist_report"])
    assert located == SetupStatus.model_validate(TOUCHSCREEN["setup_location"])
    assert _skip(client, device_id).status_code == 204

    # Then Bluetooth, which the touchscreen does.
    assert _status(client).step == "presence"

    done = _report(client, TOUCHSCREEN["setup_finish"])
    assert done == SetupStatus.model_validate(TOUCHSCREEN["setup_done"])
    assert _phone(client, device_id).headers["Location"] == "/pair/done"


def test_every_step_shows_until_the_touchscreen_says_it_has_finished(app, client, anonymous_client):
    device_id = _following(app, client)
    _key_saved(client, anonymous_client, device_id)
    _report(client, {"soloist_signed_in": True})
    _skip(client, device_id)

    # Its phone paired is the last step, so the setup is done with it, and stays done.
    assert _report(client, {"phone_paired": True}).step == "done"
    assert _report(client, {"phone_paired": False}).step == "presence"
    assert _report(client, {"finished": True}).step == "done"
    assert _report(client, {"soloist_signed_in": False}).step == "done"


def test_finishing_ends_the_setup_wherever_it_was(app, client):
    device_id = _following(app, client)

    assert _report(client, {"finished": True}).step == "done"

    assert _phone(client, device_id).headers["Location"] == "/pair/done"
    with app.app_context():
        first = db.session.get_one(TouchscreenSetup, device_id).finished_at
    # Said again, it finished when it first said so; taken back, it is being set up again.
    _report(client, {"finished": True})
    with app.app_context():
        assert db.session.get_one(TouchscreenSetup, device_id).finished_at == first
    assert _report(client, {"finished": False}).step == "spotify"


def test_skipping_the_location_twice_changes_nothing(app, client):
    device_id = _following(app, client)
    _skip(client, device_id)
    with app.app_context():
        first = db.session.get_one(TouchscreenSetup, device_id).location_done_at

    _skip(client, device_id)

    with app.app_context():
        assert db.session.get_one(TouchscreenSetup, device_id).location_done_at == first


def test_a_touchscreen_can_ask_for_its_location_ahead_of_its_turn(app, client):
    device_id = _registered(app, client)
    _report(client, TOUCHSCREEN["setup_on_screen_report"])
    # Not before someone owns it: only its owner's phone can answer.
    assert _report(client, TOUCHSCREEN["setup_location_wanted_report"]).step == "account"
    _pair(app, client, device_id)
    assert _status(client).step == "spotify"

    asked = _report(client, TOUCHSCREEN["setup_location_wanted_report"])
    assert asked.model_dump(mode="json", exclude_none=True) == TOUCHSCREEN["setup_location_early"]
    # The step's own calls are open to the phone, and it is back where it was once they have answered.
    located = client.get(f"/device/{device_id}/setup/api/location", headers={"Sec-Fetch-Site": "same-origin"})
    assert located.status_code == 200
    assert _skip(client, device_id).status_code == 204
    assert client.get(SETUP_URL, headers=_auth()).get_json() == TOUCHSCREEN["setup_location_done_early"]

    # Asked again, it changes nothing: they have said.
    assert _report(client, TOUCHSCREEN["setup_location_wanted_report"]).step == "spotify"


def test_a_touchscreen_can_take_back_that_it_asks_for_its_location(app, client):
    _following(app, client)
    assert _report(client, {"location_wanted": True}).step == "location"
    assert _report(client, {"location_wanted": False}).step == "spotify"


def test_a_location_asked_for_early_is_not_asked_for_in_its_turn(app, client, anonymous_client):
    device_id = _following(app, client)
    _report(client, {"location_wanted": True})
    _skip(client, device_id)
    _key_saved(client, anonymous_client, device_id)

    status = _report(client, TOUCHSCREEN["setup_soloist_report"])
    assert (status.step, status.location_wanted, status.location_done) == ("presence", None, True)


def test_only_its_owner_skips_a_screens_location(app, client, anonymous_client):
    device_id = _following(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"

    assert _skip(someone, device_id).status_code == 404
    assert _skip(anonymous_client, device_id).status_code == 401
    with app.app_context():
        assert db.session.get_one(TouchscreenSetup, device_id).location_done_at is None


# --- the Spotify step's corners --------------------------------------------------------------------


def test_the_phone_waits_while_the_touchscreen_has_reported_no_challenge(app, client):
    device_id = _following(app, client, start={})

    waiting = _api(client, device_id, "spotify")

    assert (waiting.status_code, waiting.get_json()) == (200, WIZARD["spotify_waiting"])
    SetupSpotifyTarget.model_validate(waiting.get_json())
    assert _status(client) == SetupStatus(step="spotify")
    # Once it has, the phone goes on.
    _report(client, START)
    assert _to_spotify(client, device_id)


def test_a_sign_in_that_lapses_is_made_again(app, client):
    device_id = _following(app, client)
    first = _to_spotify(client, device_id)
    with app.app_context():
        db.session.get_one(SpotifySignIn, first).expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.session.commit()
    assert _status(client) == SetupStatus(step="spotify")

    second = _to_spotify(client, device_id)

    assert second != first
    assert _status(client).spotify_sign_in.id == second


def test_the_phone_signs_in_again_if_the_touchscreen_never_catches_up(app, client, anonymous_client):
    device_id = _following(app, client)
    first = _signed_in(client, anonymous_client, device_id)
    assert _api(client, device_id, "spotify").get_json() == {"url": None}
    with app.app_context():
        setup = db.session.get_one(TouchscreenSetup, device_id)
        setup.spotify_answered_at = datetime.now(UTC) - touchscreen_setup.ANSWER_WAIT - timedelta(seconds=1)
        db.session.commit()

    again = _to_spotify(client, device_id)

    assert again != first


def test_a_refused_sign_in_can_be_tried_again_from_the_phone(app, client, anonymous_client):
    device_id = _following(app, client)
    sign_in = _to_spotify(client, device_id)

    page = anonymous_client.get(CALLBACK_URL, query_string={"state": sign_in, "error": "access_denied"})

    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "didn't sign you in" in html
    assert f'href="/device/{device_id}/setup"' in html
    assert 'id="closePage"' not in html
    # The touchscreen is told it failed, and the phone's next go is a new sign-in at once.
    assert client.get(f"{SIGN_INS_URL}/{sign_in}", headers=_auth()).get_json()["status"] == "failed"
    assert _to_spotify(client, device_id) != sign_in


def _own_sign_in(client):
    """Have the touchscreen start a sign-in of its own, with a verifier it has not reported; return its id."""
    asked = {**TOUCHSCREEN["spotify_sign_in_request"], "code_challenge": "o" * 43}
    assert asked["code_challenge"] != START["spotify"]["code_challenge"]
    return client.post(SIGN_INS_URL, json=asked, headers=_auth()).get_json()["id"]


def test_a_sign_in_the_touchscreen_started_itself_is_not_the_phones(app, client):
    device_id = _following(app, client)

    own = _own_sign_in(client)

    # The status names only a sign-in the touchscreen can finish with the verifier it reported, whichever is newer.
    assert _status(client) == SetupStatus(step="spotify")
    phones = _to_spotify(client, device_id)
    assert phones != own
    assert _own_sign_in(client) != own
    assert _status(client).spotify_sign_in.id == phones


@pytest.mark.parametrize(
    ("answer", "says"), [({"code": CODE}, "You're signed in"), ({"error": "access_denied"}, "didn't sign you in")]
)
def test_a_sign_in_the_touchscreen_started_itself_ends_where_it_was_opened(app, client, anonymous_client, answer, says):
    device_id = _following(app, client)

    page = anonymous_client.get(CALLBACK_URL, query_string={"state": _own_sign_in(client), **answer})

    # Not sent on to the phone's wizard, which would ask whoever is at the touchscreen to sign in to Countdown.
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert says in html
    assert f"/device/{device_id}/setup" not in html


def test_a_refused_sign_in_on_a_touchscreen_that_takes_no_part_ends_as_before(app, client, anonymous_client):
    device_id = _registered(app, client)
    _pair(app, client, device_id)
    asked = client.post(SIGN_INS_URL, json=TOUCHSCREEN["spotify_sign_in_request"], headers=_auth())

    page = anonymous_client.get(CALLBACK_URL, query_string={"state": asked.get_json()["id"], "error": "access_denied"})

    html = page.get_data(as_text=True)
    assert "You can close this page." in html
    assert "Try again" not in html


def test_the_phone_is_told_that_the_touchscreen_signs_in_on_its_own_screen(app, client):
    device_id = _registered(app, client)
    _report(client, START)
    assert _report(client, TOUCHSCREEN["setup_on_screen_report"]).spotify_on_screen

    # Pairing starts the rest of its setup over, but its new owner's phone reads this one at once.
    _pair(app, client, device_id)
    phone = client.get(SETUP_URL, query_string={"device_id": device_id})
    assert phone.get_json() == TOUCHSCREEN["setup_on_screen"]

    # Left out for one that doesn't, as it was before it said.
    _report(client, {"spotify_on_screen": False})
    assert client.get(SETUP_URL, headers=_auth()).get_json() == {"step": "spotify"}


def test_the_phone_is_told_that_the_email_it_has_is_the_right_one(app, client):
    device_id = _registered(app, client)
    _report(client, TOUCHSCREEN["setup_on_screen_report"])
    _pair(app, client, device_id)

    status = _report(client, TOUCHSCREEN["setup_email_confirmed_report"])
    assert status.model_dump(mode="json", exclude_none=True) == TOUCHSCREEN["setup_email_confirmed"]
    phone = client.get(SETUP_URL, query_string={"device_id": device_id})
    assert phone.get_json() == TOUCHSCREEN["setup_email_confirmed"]


def test_the_wizard_offers_the_email_its_owner_is_signed_in_with(app, client):
    device_id = _following(app, client)
    email = WIZARD["spotify_target_with_email"]["email"]

    client.environ_base["HTTP_REMOTE_EMAIL"] = email
    answer = _api(client, device_id, "spotify").get_json()

    SetupSpotifyTarget.model_validate(answer)
    assert answer["email"] == email
    # Only the wizard's own call says it, never the status the touchscreen reads too.
    assert email not in client.get(SETUP_URL, headers=_auth()).get_data(as_text=True)


def test_spotify_ends_only_when_the_touchscreen_says_it_has_signed_in(app, client, anonymous_client):
    device_id = _following(app, client)
    _signed_in(client, anonymous_client, device_id)

    # Taking the code isn't enough: the touchscreen has yet to exchange it.
    assert _status(client).step == "spotify"
    assert _report(client, {"spotify_signed_in": False}).step == "spotify"
    assert _report(client, TOUCHSCREEN["setup_spotify_report"]).step == "soloist_key"
    # A report that leaves it out keeps it.
    assert _report(client, {}).step == "soloist_key"


def test_a_touchscreen_that_already_has_a_key_skips_its_step(app, client, anonymous_client):
    device_id = _following(app, client)
    assert _api(client, device_id, "soloist-key", {"api_key": KEY}).status_code == 204
    assert _status(client).step == "spotify"

    _signed_in(client, anonymous_client, device_id)

    assert _report(client, TOUCHSCREEN["setup_spotify_report"]).step == "soloist_sign_in"


def test_a_key_lost_after_its_step_takes_the_setup_back_to_it(app, client, anonymous_client):
    device_id = _following(app, client)
    _key_saved(client, anonymous_client, device_id)
    assert _status(client).step == "soloist_sign_in"
    with app.app_context():
        db.session.execute(delete(SoloistKey).where(SoloistKey.device_id == device_id))
        db.session.commit()

    assert _status(client).step == "soloist_key"


# --- a change of owner ----------------------------------------------------------------------------


def test_a_touchscreen_that_changes_hands_starts_its_setup_over(app, client, anonymous_client):
    device_id = _following(app, client)
    _key_saved(client, anonymous_client, device_id)
    _report(client, {"soloist_signed_in": True, "phone_paired": True, "finished": True})
    _report(client, {"location_wanted": True, "spotify_email_confirmed": True})
    _skip(client, device_id)

    with app.app_context():
        device = db.session.get_one(Device, device_id)
        pairing.claim(device, "someone-new")
        db.session.commit()

    with app.app_context():
        setup = db.session.get_one(TouchscreenSetup, device_id)
        assert (setup.spotify_signed_in, setup.soloist_signed_in, setup.phone_paired) == (False, False, False)
        assert (setup.location_done_at, setup.finished_at, setup.spotify_answered_at) == (None, None, None)
        assert (setup.location_wanted, setup.spotify_email_confirmed) == (False, False)
        # Its challenge is its own, so its new owner's phone still goes straight to Spotify.
        assert setup.spotify_code_challenge == START["spotify"]["code_challenge"]
    assert _status(client).step == "spotify"


def test_a_touchscreen_that_takes_no_part_changes_hands_as_before(app, client):
    device_id = _registered(app, client)
    _pair(app, client, device_id)

    with app.app_context():
        pairing.claim(db.session.get_one(Device, device_id), "someone-new")
        db.session.commit()
        assert db.session.get(TouchscreenSetup, device_id) is None


def test_forgetting_a_touchscreen_takes_its_setup_with_it(app, client):
    device_id = _following(app, client)

    with app.app_context():
        db.session.delete(db.session.get_one(Device, device_id))
        db.session.commit()
        assert db.session.get(TouchscreenSetup, device_id) is None


# --- the Soloist key, from the phone's wizard -----------------------------------------------------


def test_a_key_from_the_wizard_is_saved_over_any_the_touchscreen_had(app, client, anonymous_client):
    device_id = _following(app, client)
    _spotify_done(client, anonymous_client, device_id)

    # The contract's example of what the wizard sends: the key as pasted.
    body = WIZARD["soloist_key"]
    SetupSoloistKeyRequest.model_validate(body)
    # An overlong key is asked for again, as an empty one and none at all are.
    for wrong in ({"api_key": "k" * 513}, {"api_key": "  "}, {}):
        assert _refused(_api(client, device_id, "soloist-key", wrong), "invalid")
    # What isn't text is no key to check: a malformed body.
    assert _api(client, device_id, "soloist-key", {"api_key": 5}).status_code == 400
    assert _status(client).step == "soloist_key"
    saved = _api(client, device_id, "soloist-key", body)
    assert (saved.status_code, saved.get_data()) == (204, b"")
    assert _status(client).step == "soloist_sign_in"
    # A second key replaces the first, at any step.
    assert _api(client, device_id, "soloist-key", {"api_key": "a-newer-key"}).status_code == 204
    assert client.get(KEY_URL, headers=_auth()).get_json() == {"api_key": "a-newer-key"}


@pytest.mark.parametrize(
    "pasted",
    [f"{KEY}\u200b", f"\ufeff{KEY}", f"{KEY[:4]}\u200d{KEY[4:]}", f" \u200e{KEY}\u00a0\n"],
    ids=["zero-width-space", "byte-order-mark", "inside", "among-spaces"],
)
def test_characters_nobody_sees_in_a_pasted_key_are_left_out(app, client, anonymous_client, pasted):
    device_id = _following(app, client)
    _spotify_done(client, anonymous_client, device_id)

    assert _api(client, device_id, "soloist-key", {"api_key": pasted}).status_code == 204

    assert client.get(KEY_URL, headers=_auth()).get_json() == {"api_key": KEY}


@pytest.mark.parametrize("pasted", ["two words", "line\nbreak", "n\u00f8kkel", "key\u2026", "\u200b"])
def test_what_the_touchscreen_could_not_start_soloist_with_is_asked_for_again(app, client, anonymous_client, pasted):
    device_id = _following(app, client)
    _spotify_done(client, anonymous_client, device_id)

    assert _refused(_api(client, device_id, "soloist-key", {"api_key": pasted}), "invalid")

    assert _status(client).step == "soloist_key"


def test_a_key_from_the_wizard_after_the_setup_gives_the_touchscreen_a_new_one(app, client):
    device_id = _following(app, client)
    _report(client, TOUCHSCREEN["setup_finish"])

    assert _api(client, device_id, "soloist-key", {"api_key": KEY}).status_code == 204

    assert client.get(KEY_URL, headers=_auth()).get_json() == {"api_key": KEY}
    assert _status(client).step == "done"


def test_an_e_paper_screen_has_no_key_to_save(app, client, register_device):
    device_id, _ = register_device()
    with app.app_context():
        device = db.session.get_one(Device, device_id)
        device.owner = USER
        device.paired_at = datetime.now(UTC)
        db.session.commit()

    assert _api(client, device_id, "soloist-key", {"api_key": KEY}).status_code == 404


def test_the_wizards_posts_are_json_from_the_sites_own_pages(app, client):
    device_id = _following(app, client)
    url = f"/device/{device_id}/setup/api/location/skip"

    # A form, a text/plain body that reads as JSON, and JSON another site's script sent: none acts.
    assert client.post(url, data={}).status_code == 400
    assert client.post(url, data="{}", content_type="text/plain").status_code == 400
    assert client.post(url, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    with app.app_context():
        assert db.session.get_one(TouchscreenSetup, device_id).location_done_at is None
    # A browser too old to say where a request came from still sends JSON only from this site (the preflight).
    assert client.post(url, json={}).status_code == 204


def test_only_its_owner_calls_a_screens_wizard_api(app, client, anonymous_client):
    device_id = _following(app, client)
    someone = app.test_client()
    someone.environ_base["HTTP_REMOTE_SUB"] = f"not-{USER}"

    for path in ("spotify", "soloist-key", "location/near", "location/postcode", "location/save", "location/skip"):
        assert _api(someone, device_id, path).status_code == 404
        assert _api(anonymous_client, device_id, path).status_code == 401
    assert someone.get(f"/device/{device_id}/setup/api/location").status_code == 404
    assert _status(client) == SetupStatus(step="spotify")
