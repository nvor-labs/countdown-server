from unittest.mock import patch

import fakeredis
from redis import RedisError
from sqlalchemy import func, select

from broker.db import db
from broker.models import Device, DeviceConfig, GitHubToken, GlowmarktCredentials, ParcelKey, SpotifyToken
from broker.services import pairing, renderer_config
from tests.conftest import account_of


def _headers(secret):
    return {"Authorization": f"Bearer {secret}"}


def _shown(app, device_id):
    """Return what the render pool draws the screen from: its config, with its live pairing code if it has one."""
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        return renderer_config.build(config, pairing_code=pairing.live_code(device_id)).model_dump(mode="json")


def _issue(app, device_id):
    with app.app_context():
        return pairing.issue_code(device_id)


def _paired_device(app, client, register_device):
    device_id, secret = register_device()
    client.post("/pair/add", data={"code": _issue(app, device_id)})
    return device_id, secret


def test_list_shows_each_device_and_whether_it_is_paired(app, client, register_device, cli):
    paired_id, _ = _paired_device(app, client, register_device)
    unpaired_id, _secret = register_device("another-very-long-device-secret")
    code = _issue(app, unpaired_id)

    result = cli("list")

    assert result.exit_code == 0
    out = result.output
    assert f"{paired_id}" in out
    assert "NOT paired" in out
    assert f"{unpaired_id}" in out
    assert code in out


def test_list_with_no_devices(cli):
    result = cli("list")
    assert result.exit_code == 0
    assert "No devices." in result.output


def test_list_shows_device_name_when_set_and_unnamed_otherwise(app, client, register_device, cli):
    named_id, _secret = register_device()
    with app.app_context():
        db.session.get_one(Device, named_id).device_name = "camilla"
        db.session.commit()
    screen = {"secret": "a-screen-with-no-name-yet-at-all", "width": 800, "height": 480, "format": "mono-1bpp-packed"}
    unnamed_id = client.post("/api/devices/register", json=screen).get_json()["device_id"]

    result = cli("list")

    assert result.exit_code == 0
    out = result.output
    assert f"camilla ({named_id})" in out
    assert f"unnamed ({unnamed_id})" in out


def test_unpair_brings_the_device_back_to_showing_a_code_but_keeps_its_settings(app, client, register_device, cli):
    device_id, _secret = _paired_device(app, client, register_device)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        config.weather_location = "London"
        config.clock_format = "12h"
        db.session.commit()
    assert _shown(app, device_id)["pairing_code"] is None

    result = cli("unpair", device_id)

    assert result.exit_code == 0
    config = _shown(app, device_id)
    assert len(config["pairing_code"]) == 6
    assert config["pairing_code"] in result.output
    assert config["weather"]["location"] == "London"
    assert config["clock_format"] == "12h"


def test_unpair_with_config_resets_settings_but_leaves_the_owners_logins(app, client, register_device, cli):
    device_id, _secret = _paired_device(app, client, register_device)
    with app.app_context():
        config = db.session.get_one(DeviceConfig, device_id)
        config.weather_location, config.tfl_stop_ids = "London", ["940GZZLUKNG"]
        config.clock_format = "12h"
        db.session.add(SpotifyToken(user_id=account_of(device_id), refresh_token="r"))
        db.session.add(GlowmarktCredentials(user_id=account_of(device_id), username="me"))
        db.session.add(GitHubToken(user_id=account_of(device_id), token_encrypted="x"))
        db.session.add(ParcelKey(user_id=account_of(device_id), key_encrypted="x"))
        db.session.commit()

    assert cli("unpair", device_id, "--config").exit_code == 0

    config = _shown(app, device_id)
    assert config["pairing_code"] is not None
    assert (config["weather"]["location"], config["arrivals"]["stops"]) == ("", [])
    assert config["clock_format"] == "24h"
    assert config["glowmarkt"] == {"enabled": False}
    assert config["notice_board"] == {"postcode": None, "country": None, "address": None}
    # The logins are the last owner's account's, not the screen's: they stay for their other screens.
    with app.app_context():
        for model in (SpotifyToken, GlowmarktCredentials, GitHubToken, ParcelKey):
            assert db.session.scalar(select(func.count()).select_from(model)) == 1


def test_forget_deletes_the_device_so_it_must_register_again(app, client, register_device, cli):
    device_id, secret = _paired_device(app, client, register_device)

    assert cli("forget", device_id).exit_code == 0

    assert client.post("/api/frame", headers=_headers(secret)).status_code == 401
    with app.app_context():
        # Its name (the assignment) goes too.
        for table in db.metadata.sorted_tables:
            assert db.session.scalar(select(func.count()).select_from(table)) == 0, table.name


def test_forget_leaves_other_devices_alone(app, client, register_device, cli):
    gone, _ = _paired_device(app, client, register_device)
    kept, kept_secret = register_device("another-very-long-device-secret")

    cli("forget", gone)

    assert client.post("/api/frame", headers=_headers(kept_secret)).status_code == 404  # known, with no frame yet
    with app.app_context():
        assert db.session.get_one(Device, kept).assignment is not None


def test_code_hands_an_already_paired_device_to_another_user(app, client, register_device, cli):
    device_id, _secret = _paired_device(app, client, register_device)
    with app.app_context():
        db.session.get_one(DeviceConfig, device_id).clock_format = "12h"
        db.session.commit()

    result = cli("code", device_id)

    assert result.exit_code == 0
    code = result.output.split(":")[0]
    assert _shown(app, device_id)["pairing_code"] == code  # the device shows it too
    new_owner = app.test_client()
    new_owner.environ_base["HTTP_REMOTE_SUB"] = "someone-else"
    new_owner.post("/pair/add", data={"code": code})
    assert new_owner.get("/device").status_code == 200
    assert client.get("/device").status_code == 302  # one owner at a time
    assert _shown(app, device_id)["clock_format"] == "12h"
    assert b'name="clock_format" value="12h" checked' in new_owner.get("/device").data


def test_owner_pairs_a_device_with_a_user(app, client, register_device, cli):
    device_id, _ = register_device()

    result = cli("owner", device_id, "user-1")

    assert result.exit_code == 0
    assert client.get("/device").status_code == 200
    assert "owner=user-1" in cli("list").output


def test_unpair_removes_the_owner(app, client, register_device, cli):
    device_id, _ = _paired_device(app, client, register_device)

    cli("unpair", device_id)

    assert client.get("/device").status_code == 302


def test_unknown_device_is_an_error(cli):
    for command in ("code", "unpair", "forget"):
        result = cli(command, "nope")
        assert result.exit_code == 1
        assert "No device nope." in result.stderr


# --- flask redis ----------------------------------------------------------------------------------------------------


def _redis(app):
    store = fakeredis.FakeRedis(decode_responses=True)
    app.extensions["redis"] = store
    return store


def _run(app, *args):
    return app.test_cli_runner().invoke(args=["redis", *args])


def test_redis_subs_counts_each_source(app):
    store = _redis(app)
    store.sadd("v1:sub:tfl", "940GZZLUEUS", "490000077E")
    store.sadd("v1:sub:glow", "a1b2c3d4e5f6")

    result = _run(app, "subs")

    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "tfl: 2",
        "entur: 0",
        "weather: 0",
        "glow: 1",
        "spotify: 0",
        "developer: 0",
        "parcel: 0",
        "postcode: 0",
        "background: 0",
        "address: 0",
        "nrk: 0",
        "mta: 0",
        "lametro: 0",
        "bikes: 0",
    ]


def test_redis_subs_with_a_source_lists_its_ids(app):
    _redis(app).sadd("v1:sub:tfl", "940GZZLUEUS", "490000077E")

    result = _run(app, "subs", "tfl")

    assert result.output.splitlines() == ["tfl: 2", "  490000077E", "  940GZZLUEUS"]


def test_redis_subs_never_shows_the_postcodes(app):
    _redis(app).sadd("v1:sub:postcode", "SW1A 1AA")

    result = _run(app, "subs", "postcode")

    assert result.output.strip() == "postcode: 1 (not shown)"


def test_redis_subs_never_shows_the_bike_share_positions(app):
    _redis(app).sadd("v1:sub:bikes", "40.7580,-73.9855")

    result = _run(app, "subs", "bikes")

    assert result.output.strip() == "bikes: 1 (not shown)"


def test_redis_subs_rejects_an_unknown_source(app):
    _redis(app)

    assert _run(app, "subs", "nope").exit_code == 2


def test_redis_keys_lists_name_type_and_ttl_but_no_values(app):
    store = _redis(app)
    store.sadd("v1:sub:tfl", "940GZZLUEUS")
    store.set("v1:pairing:a1b2c3d4e5f6", "SECRET-CODE", ex=600)
    store.set("other", "x")

    result = _run(app, "keys")

    lines = result.output.splitlines()
    assert lines[0].startswith("v1:pairing:a1b2c3d4e5f6  string  ")
    assert lines[0].endswith("s")
    assert lines[1] == "v1:sub:tfl  set  no TTL"
    assert lines[2] == "2 keys"
    assert "SECRET-CODE" not in result.output
    assert "other" not in result.output


def test_redis_keys_takes_a_pattern_and_a_limit(app):
    store = _redis(app)
    for source in ("tfl", "entur", "glow"):
        store.sadd(f"v1:sub:{source}", "x")
    store.set("v1:weather:london", "{}")

    only_subs = _run(app, "keys", "v1:sub:*")
    limited = _run(app, "keys", "v1:sub:*", "--limit", "2")

    assert only_subs.output.splitlines()[-1] == "3 keys"
    assert limited.output.splitlines()[-1] == "2 keys (stopped at --limit 2)"


def test_redis_down_is_an_error_by_type_only(app):
    store = _redis(app)
    with patch.object(store, "scard", side_effect=RedisError("v1:sub:postcode SW1A 1AA")):
        result = _run(app, "subs")

    assert result.exit_code == 1
    assert "Couldn't ask Redis (RedisError)." in result.stderr
    assert "SW1A" not in result.output + result.stderr


def test_seed_touchscreen_adds_a_paired_touchscreen_its_secret_reads_the_config_of(app, client, cli):
    app.config["ENVIRONMENT_LABEL"] = "DEV"

    result = cli("seed-touchscreen", "user-1", "--width", "1024", "--height", "600")

    assert result.exit_code == 0, result.output
    device_id = result.output.split(":")[0]
    secret = result.output.rsplit(" ", 1)[1].strip()
    with app.app_context():
        device = db.session.get_one(Device, device_id)
        assert (device.type, device.owner, device.device_name) == ("touchscreen", "user-1", "Test touchscreen")
        assert device.paired_at is not None
    body = client.get("/api/devices/config", headers=_headers(secret)).get_json()
    assert (body["type"], body["width"], body["height"]) == ("touchscreen", 1024, 600)
    # Its owner's, in their sidebar, with a touchscreen's page.
    assert b"Test touchscreen" in client.get(f"/device/{device_id}").data


def test_seed_touchscreen_is_refused_in_prod(app, cli):
    app.config["ENVIRONMENT_LABEL"] = ""

    result = cli("seed-touchscreen", "user-1")

    assert result.exit_code != 0
    assert "only for dev" in result.output
    with app.app_context():
        assert db.session.scalar(select(func.count()).select_from(Device)) == 0


def test_redis_subs_never_shows_the_addresses(app):
    _redis(app).sadd("v1:sub:address", "Thorvald Meyers gate|10|0555|Oslo")

    result = _run(app, "subs", "address")

    assert result.output.strip() == "address: 1 (not shown)"
    assert "Thorvald" not in result.output


# --- flask backgrounds ----------------------------------------------------------------------------------------------


def _refresh(app, *args):
    return app.test_cli_runner().invoke(args=["backgrounds", "refresh", *args])


def _background_places(app, *weather_keys):
    store = _redis(app)
    for weather_key in weather_keys:
        store.sadd("v1:sub:background", weather_key)
        store.set(f"v1:background:{weather_key}", "{}")
    store.set("v1:background-image:abc", "bytes")
    changed = store.pubsub()
    changed.subscribe("v1:sub:changed")
    changed.get_message()
    return store, changed


def test_backgrounds_refresh_clears_one_place_and_wakes_the_provider(app):
    store, changed = _background_places(app, "oslo", "london")

    result = _refresh(app, "oslo")

    assert result.exit_code == 0, result.output
    assert "oslo" in result.output
    assert not store.exists("v1:background:oslo")
    assert store.exists("v1:background:london")
    assert store.exists("v1:background-image:abc")
    assert changed.get_message()["data"] == ""


def test_backgrounds_refresh_without_a_place_clears_every_subscribed_one(app):
    store, changed = _background_places(app, "oslo", "london")

    result = _refresh(app)

    assert result.exit_code == 0, result.output
    assert "oslo" in result.output
    assert "london" in result.output
    assert not store.exists("v1:background:oslo", "v1:background:london")
    assert changed.get_message()["data"] == ""


def test_backgrounds_refresh_rejects_a_place_not_subscribed(app):
    store, changed = _background_places(app, "oslo")

    result = _refresh(app, "paris")

    assert result.exit_code != 0
    assert "redis subs background" in result.stderr
    assert store.exists("v1:background:oslo")
    assert changed.get_message() is None


def test_backgrounds_refresh_with_no_places_says_so(app):
    _redis(app)

    result = _refresh(app)

    assert result.exit_code == 0
    assert "No subscribed background places." in result.output


def test_backgrounds_refresh_with_redis_down_is_an_error_by_type_only(app):
    store = _redis(app)
    with patch.object(store, "smembers", side_effect=RedisError("v1:sub:background")):
        result = _refresh(app)

    assert result.exit_code == 1
    assert "Couldn't ask Redis (RedisError)." in result.stderr
