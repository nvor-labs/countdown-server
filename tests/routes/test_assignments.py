"""Test naming a screen: its stable name at pairing (services/assignments.py), and the friendly name its owner sets.

Which named screens the pool draws is tests/services/test_render_screens.py's.
"""

import pytest

from broker.auth import hash_secret
from broker.db import db
from broker.models import Device, RendererAssignment
from broker.services import assignments, pairing
from tests.conftest import USERNAME

DISPLAY = "display-secret-0123456789"


def _bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


def _register(client, secret=DISPLAY):
    return client.post(
        "/api/devices/register", json={"secret": secret, "width": 480, "height": 800, "format": "mono-1bpp-packed"}
    ).get_json()["device_id"]


@pytest.fixture
def paired(app, client):
    """Register a screen and pair the signed-in user with it by its token: return its device_id."""
    device_id = _register(client)
    assert client.post("/pair/token", json={"token": pairing.token_for(hash_secret(DISPLAY))}).status_code == 200
    return device_id


def _assignment(app, device_id):
    with app.app_context():
        return db.session.get_one(Device, device_id).assignment


# --- its stable name, at pairing --------------------------------------------------------------------------------------


def test_pairing_names_the_screen_by_its_own_id_and_opens_its_settings(app, client, paired):
    # The stable name the pool lists it under and its metrics are labelled with: never shown.
    assert _assignment(app, paired).slug == paired
    assert client.get("/device").status_code == 200
    # /device/name redirects to the settings page, where the name is set; a post sets only screen_name, never a slug.
    assert client.get("/device/name").headers["Location"] == f"/device/{paired}"
    assert client.post(f"/device/{paired}/name", data={"slug": "lisa"}).status_code == 400
    assert _assignment(app, paired).slug == paired


def test_pairing_by_code_and_the_owner_command_name_the_screen_too(app, client, cli):
    by_code = _register(client, "a-screen-paired-by-a-code-0123")
    with app.app_context():
        code = pairing.issue_code(by_code)
    client.post("/pair/add", data={"code": code})
    by_command = _register(client, "a-screen-given-an-owner-0123")
    cli("owner", by_command, "user-2")

    assert _assignment(app, by_code).slug == by_code
    assert _assignment(app, by_command).slug == by_command


def test_a_screen_paired_before_automatic_names_gets_one_on_its_settings_page(app, client, paired):
    with app.app_context():
        db.session.delete(db.session.get_one(Device, paired).assignment)
        db.session.commit()

    assert client.get("/device").status_code == 200

    assert _assignment(app, paired).slug == paired


def test_naming_again_changes_nothing(app, paired):
    with app.app_context():
        assert assignments.auto_name(db.session.get_one(Device, paired)) is None
    assert _assignment(app, paired).slug == paired


def test_forgetting_a_device_frees_its_slug(app, client, paired, cli):
    assignment_id = _assignment(app, paired).id

    assert cli("forget", paired).exit_code == 0

    with app.app_context():
        assert db.session.get(RendererAssignment, assignment_id) is None


# --- its friendly name ------------------------------------------------------------------------------------------------


def test_a_new_screen_is_called_screen_and_its_id_until_its_owner_names_it(client, paired):
    assert f">Screen {paired[:6]}</a>" in client.get("/device").data.decode()


def test_a_name_post_without_a_name_or_with_too_long_a_name_is_a_400(client, paired):
    assert client.post(f"/device/{paired}/name").get_json() == {"error": "Send the screen's name as screen_name."}
    response = client.post(f"/device/{paired}/name", data={"screen_name": "x" * 500})
    assert response.status_code == 400
    assert "at most" in response.get_json()["error"]


def test_the_name_routes_answers_are_in_the_route_docs(client):
    operation = client.get("/apidoc/openapi.json").get_json()["paths"]["/device/{device_id}/name"]["post"]

    assert set(operation["responses"]) >= {"200", "400"}


def test_the_owner_names_and_renames_the_screen_from_its_pages_title(app, client, paired):
    response = client.post(f"/device/{paired}/name", data={"screen_name": "  Kitchen   wall "})
    assert response.get_json() == {"name": "Kitchen wall", "label": "Kitchen wall"}
    page = client.get("/device").data.decode()
    assert '<span id="screenLabel">Kitchen wall</span>' in page
    assert ">Kitchen wall</a>" in page
    assert 'name="screen_name" value="Kitchen wall"' in page

    client.post(f"/device/{paired}/name", data={"screen_name": "Hall"})

    with app.app_context():
        device = db.session.get_one(Device, paired)
        assert device.device_name == "Hall"
        assert device.assignment is not None
        assert device.assignment.slug == paired  # the stable name never moves


def test_a_blank_name_clears_it_and_a_settings_save_keeps_it(app, client, paired):
    client.post(f"/device/{paired}/name", data={"screen_name": "Hall"})
    client.post("/device", data={"style": "card", "screen_name": "Ignored"})  # the settings never carry the name
    with app.app_context():
        assert db.session.get_one(Device, paired).device_name == "Hall"

    response = client.post(f"/device/{paired}/name", data={"screen_name": "   "})

    assert response.get_json() == {"name": "", "label": f"Screen {paired[:6]}"}
    with app.app_context():
        assert db.session.get_one(Device, paired).device_name is None


def test_the_name_is_edited_in_the_title_not_in_a_section(client, paired):
    page = client.get("/device").data.decode()
    assert page.count('name="screen_name"') == 1
    assert f'id="renameForm" method="POST" action="/device/{paired}/name"' in page
    assert "static/screen_name.js" in page


def test_a_screen_named_by_a_slug_before_keeps_it_as_its_name(app, client, paired):
    with app.app_context():
        assignment = db.session.get_one(Device, paired).assignment
        assert assignment is not None
        assignment.slug = f"{USERNAME}-lisa"
        db.session.commit()

    assert f">{USERNAME}-lisa</a>" in client.get("/device").data.decode()


def test_the_screens_name_is_never_logged(client, paired, caplog):
    client.post(f"/device/{paired}/name", data={"screen_name": "Mum's flat in Kennington"})

    with caplog.at_level("INFO"):
        client.post("/api/frame", headers=_bearer(DISPLAY))

    assert f"POST /api/frame device={paired} ({paired}) auth=legacy-secret" in caplog.messages
    assert not any("Kennington" in message for message in caplog.messages)


# --- the username on the page ---------------------------------------------------------------------------


def test_the_username_is_shown_at_the_top_of_the_pages(client, paired):
    for path in ["/device", "/pair/add"]:
        assert f'<div class="whoami" title="Signed in as {USERNAME}">{USERNAME}</div>' in client.get(path).data.decode()


def test_the_username_is_escaped(client, paired):
    client.environ_base["HTTP_REMOTE_NAME"] = "<script>alert(1)</script>"

    page = client.get("/pair/add").data.decode()

    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


def test_no_username_shows_nothing(client):
    del client.environ_base["HTTP_REMOTE_NAME"]
    assert 'class="whoami"' not in client.get("/pair/add").data.decode()
