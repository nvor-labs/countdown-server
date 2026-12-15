"""The routes in docker-compose.yml's labels (caddy-docker-proxy makes Caddyfile of them) and the access rules."""

import re
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

COMPOSE = yaml.safe_load((Path(__file__).parent.parent / "docker-compose.yml").read_text())
SERVICES = COMPOSE["services"]


def _labels(service):
    return SERVICES[service]["labels"]


LOGIN_HEADERS = {"Remote-User", "Remote-Name", "Remote-Email", "Remote-Groups", "Remote-Sub"}


def _screen_api_paths():
    """Return the paths the screens' API (API_HOST, LEGACY_HOST) sends to the broker, with no login."""
    return _labels("countdown-server")["caddy_2.@screen_api.path"].split()


def _covered(route, patterns):
    # Caddy's * matches across slashes, as fnmatch's does; a <converter> stands for one segment.
    return any(fnmatchcase(re.sub(r"<[^>]+>", "x", route), pattern) for pattern in patterns)


def test_the_names_are_the_settings_site_the_screens_api_and_the_old_shared_one():
    labels = _labels("countdown-server")
    assert labels["caddy_0"] == "${APP_HOST:?}"
    assert labels["caddy_2"] == "(countdown_screen_api)"
    assert labels["caddy_3"] == "${API_HOST:?}"
    assert labels["caddy_4"] == "${LEGACY_HOST:?}"


def test_every_device_route_is_on_the_screens_api(app):
    """A device can't sign in: behind forward auth it gets the login page as HTML instead of JSON."""
    device_routes = [
        rule.rule
        for rule in app.url_map.iter_rules()
        if getattr(app.view_functions[rule.endpoint], "device_auth", False)
    ]
    assert device_routes
    assert [route for route in device_routes if not _covered(route, _screen_api_paths())] == []


def test_the_screens_api_serves_nothing_from_the_settings_site(app):
    """Only device routes and the status endpoint (its own token) are on API_HOST: no page, no browser call."""
    pages = [rule.rule for rule in app.url_map.iter_rules() if rule.endpoint.startswith(("pages.", "account."))]
    assert pages
    assert [route for route in pages if _covered(route, _screen_api_paths())] == []
    for site in ("caddy_3", "caddy_4"):
        assert _labels("countdown-server")[f"{site}.import"] == "countdown_screen_api"


def test_the_api_name_answers_404_and_the_old_name_redirects_to_the_settings_site():
    labels = _labels("countdown-server")
    assert labels["caddy_3.handle.respond"] == "404"
    assert labels["caddy_4.handle.redir"] == "https://${APP_HOST}{uri}"


def test_sign_up_is_public_but_adding_a_screen_is_not():
    """/pair is where a visitor registers with Pocket ID; /pair/add and /pair/token need the login."""
    labels = _labels("countdown-server")
    public = labels["caddy_0.@pair.path"].split() + labels["caddy_0.@public.path"].split()
    assert "/pair" in public
    assert not any(fnmatchcase(route, pattern) for route in ("/pair/add", "/pair/token") for pattern in public)


def test_only_sign_up_about_the_touchscreens_people_pages_and_static_files_skip_the_login():
    labels = _labels("countdown-server")
    # /spotify/sign-in is where one of a touchscreen's people's phone signs them in to Spotify: the household has no
    # accounts, and the code in the link is what lets them in (broker/routes/spotify_sign_in_page.py).
    assert labels["caddy_0.@public.path"].split() == [
        "/about",
        "/spotify/sign-in",
        "/spotify/sign-in/callback",
        "/static/*",
    ]
    assert labels["caddy_0.handle_1"] == "@public"
    # The catch-all: everything else on the settings site imports the login. It has no matcher, which is what makes
    # Caddy sort it after every handle that has one, whatever its number.
    assert "caddy_0.handle_4" not in labels
    assert labels["caddy_0.handle_4.import"] == "countdown_auth"
    assert labels["caddy_0.handle_4.reverse_proxy"] == "{{upstreams 5000}}"
    assert not any(key.startswith(f"caddy_0.handle_{n}.import") for key in labels for n in (0, 1, 3))
    assert not any(key.startswith("caddy_0.handle_5") for key in labels)


def test_the_phone_wizards_are_served_by_caddy_from_their_volume_behind_the_login(app):
    """/wizard/<tag>/ is the-max-mix's static site, which the broker unpacks and never serves itself."""
    labels = _labels("countdown-server")
    wizard = {key.removeprefix("caddy_0.handle_2"): value for key, value in labels.items() if "handle_2" in key}
    assert labels["caddy_0.@wizard.path"] == "/wizard/*"
    assert wizard == {
        "": "@wizard",
        ".import": "countdown_auth",
        # /wizard/<tag>/... is /srv/wizard/<tag>/...: the path as it came, so nothing is rewritten before the login.
        ".root": "* /srv",
        ".header_0": '@wizard_assets Cache-Control "max-age=31536000, immutable"',
        ".header_1": "@wizard_pages Cache-Control no-cache",
        # A bundle still being unpacked is in a dot-name, which is never served.
        ".file_server.hide": ".*",
    }
    # One of the two cache rules applies to any file, never both: the hashed files, and everything else.
    assert labels["caddy_0.@wizard_assets.path"] == "/wizard/*/assets/*"
    assert labels["caddy_0.@wizard_pages.path"] == "/wizard/*"
    assert labels["caddy_0.@wizard_pages.not"] == "path /wizard/*/assets/*"
    # Not public, and nothing the broker serves is under it.
    public = labels["caddy_0.@pair.path"].split() + labels["caddy_0.@public.path"].split()
    assert not any(fnmatchcase("/wizard/v1.0.0/index.html", pattern) for pattern in public)
    assert not [rule.rule for rule in app.url_map.iter_rules() if rule.rule.startswith("/wizard")]


def test_the_broker_writes_the_wizards_volume_and_caddy_only_reads_it():
    assert "countdown_wizard:/srv/wizard" in SERVICES["countdown-server"]["volumes"]
    assert "countdown_wizard:/srv/wizard:ro" in SERVICES["caddy"]["volumes"]
    # By a fixed name, which home-stack's Caddy mounts it by in dev.
    assert COMPOSE["volumes"]["countdown_wizard"] == {"name": "countdown_wizard"}
    mounted = [
        name for name, service in SERVICES.items() if any("countdown_wizard" in v for v in service.get("volumes", []))
    ]
    assert mounted == ["countdown-server", "caddy"]


def test_the_wizards_folder_is_where_the_broker_unpacks_by_default(app, monkeypatch):
    from broker import config  # noqa: PLC0415 -- beside its one use

    monkeypatch.delenv("WIZARD_ROOT", raising=False)
    config.load(app)
    assert app.config["WIZARD_ROOT"] == "/srv/wizard"


def test_the_touchscreens_preflights_reach_the_broker(app):
    """A touchscreen's browser asks with OPTIONS first, which the broker answers (broker/cors.py).

    So the screens' API matches its routes by path alone, any method, and nothing on it answers CORS itself.
    """
    labels = _labels("countdown-server")
    snippet = {key: value for key, value in labels.items() if key.startswith("caddy_2.")}
    assert labels["caddy_2.handle"] == "@screen_api"
    assert labels["caddy_2.handle.reverse_proxy"] == "{{upstreams 5000}}"
    assert [
        key for key in snippet if key.startswith("caddy_2.@screen_api.") and key != "caddy_2.@screen_api.path"
    ] == []
    assert not [value for value in snippet.values() if "access-control" in str(value).lower()]
    routes = [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith(("/api/devices/", "/api/stops/", "/api/places/"))
    ]
    assert routes
    assert [route for route in routes if not _covered(route, _screen_api_paths())] == []


def test_frame_answers_close_the_connection():
    """A 304 through Caddy has no Content-Length, and the ESP32 then reads until the connection closes.

    Without `Connection: close` that's Caddy's idle timeout, 5 minutes, after every unchanged frame.
    """
    assert _labels("countdown-server")["caddy_2.header"] == "/api/frame Connection close"


def test_the_login_headers_are_stripped_from_every_request():
    """The broker trusts them as the signed-in user, so only forward auth may set them, on every name."""
    labels = _labels("countdown-server")
    snippet = _labels("countdown-tinyauth")["caddy_0.forward_auth.copy_headers"].split()
    assert set(snippet) == LOGIN_HEADERS
    for site in ("caddy_0", "caddy_2"):
        stripped = {value for key, value in labels.items() if key.startswith(f"{site}.request_header_")}
        assert {f"-{header}" for header in snippet} <= stripped, site


def test_sign_up_asks_the_login_who_is_calling_but_serves_the_page_either_way():
    """/pair is public, yet a signed-in visitor gets the Remote-* headers (so a second screen needs no form)."""
    labels = _labels("countdown-server")
    prefix = "caddy_0.handle_0.forward_auth"
    assert labels["caddy_0.@pair.path"] == "/pair"
    assert labels["caddy_0.handle_0"] == "@pair"
    assert labels[prefix] == "countdown-tinyauth:3000"
    assert labels[f"{prefix}.uri"] == "/api/auth/caddy"
    assert set(labels[f"{prefix}.copy_headers"].split()) == LOGIN_HEADERS
    # Any refusal from the login carries on without headers: the matched response needs a route, or it is sent on.
    assert labels[f"{prefix}.@anonymous.status"] == "3xx 4xx 5xx"
    assert labels[f"{prefix}.handle_response"] == "@anonymous"
    assert f"{prefix}.handle_response.vars" in labels


def test_bare_domain_redirects_to_the_settings_site():
    """The bare domain and www. have nothing of their own; they send visitors on, keeping the path."""
    labels = _labels("countdown-server")
    assert labels["caddy_1"] == "${APEX_HOST:?}, www.${APEX_HOST}"
    assert labels["caddy_1.redir"] == "https://${APP_HOST}{uri}"


def test_the_settings_site_is_for_the_countdown_group():
    labels = _labels("countdown-server")
    assert labels["tinyauth.apps.countdown.oauth.groups"] == "countdown"
    assert labels["tinyauth.apps.countdown.config.domain"] == "${APP_HOST}"


def test_the_victoria_uis_are_for_admins_and_only_ingest_skips_the_login():
    for service, host in (("victoria-logs", "LOGS_HOST"), ("victoria-metrics", "METRICS_HOST")):
        labels = _labels(service)
        app = service.removeprefix("victoria-")
        assert labels[f"tinyauth.apps.{app}.oauth.groups"] == "admins"
        assert labels[f"tinyauth.apps.{app}.config.domain"] == "${" + host + "}"
        # The ingest route has the bearer token and no login; the rest imports the login.
        # The token is Caddy's runtime placeholder, never its value: a value in a label shows in `docker inspect` and in
        # the Caddyfile caddy-docker-proxy logs.
        assert labels["caddy.@ingest.header"] == 'Authorization "Bearer {env.LOGS_INGEST_TOKEN}"'
        assert not any(key.startswith("caddy.handle_0.import") for key in labels)
        assert labels["caddy.handle_1.import"] == "countdown_auth"


def test_every_protected_route_has_a_group_rule():
    """With the OAuth whitelist open, an app with no group rule would let in any Pocket ID user."""
    for service in SERVICES.values():
        labels = service.get("labels", {})
        imports = any(key.endswith(".import") and value == "countdown_auth" for key, value in labels.items())
        apps = {m.group(1) for key in labels if (m := re.match(r"tinyauth\.apps\.([^.]+)\.", key))}
        if imports:
            assert apps
        for app in apps:
            assert f"tinyauth.apps.{app}.oauth.groups" in labels


def test_the_docker_socket_is_only_mounted_in_the_proxy():
    for name, service in SERVICES.items():
        mounted = any("docker.sock" in str(volume) for volume in service.get("volumes", []))
        assert mounted == (name == "socket-proxy")
    assert SERVICES["socket-proxy"]["environment"]["POST"] == "0"


# A route of the broker's internal API, which only the providers call: over the compose network or the loopback port.
INTERNAL_ROUTE = "/internal/providers/developer/targets"


def _internal_routes(app):
    return ["/internal", INTERNAL_ROUTE] + [
        rule.rule for rule in app.url_map.iter_rules() if rule.rule.startswith("/internal")
    ]


def test_the_settings_site_answers_404_for_the_internal_api(app):
    """Before the login, so nobody signed in reaches it either.

    Its own handle, with a matcher: Caddy runs the first handle that matches, and sorts the catch-all (no matcher)
    after it. A handle's suffix must be a number (caddy-docker-proxy reads `handle_internal` as a directive of that
    name, which breaks every site's config).
    """
    labels = _labels("countdown-server")
    handle = {key.removeprefix("caddy_0.handle_3"): value for key, value in labels.items() if "handle_3" in key}
    internal = labels["caddy_0.@internal.path"].split()
    assert internal == ["/internal", "/internal/*"]
    assert handle == {"": "@internal", ".respond": "404"}
    for route in _internal_routes(app):
        assert _covered(route, internal), route
        # And no handle before it sends it anywhere else.
        for matcher in ("@pair", "@public", "@wizard"):
            assert not _covered(route, labels[f"caddy_0.{matcher}.path"].split()), (route, matcher)


def test_the_screens_api_never_sends_the_internal_api_to_the_broker(app):
    """API_HOST answers 404 for what isn't the screens' API; LEGACY_HOST sends it to APP_HOST, which answers 404."""
    labels = _labels("countdown-server")
    assert [route for route in _internal_routes(app) if _covered(route, _screen_api_paths())] == []
    assert labels["caddy_3.handle.respond"] == "404"
    assert labels["caddy_4.handle.redir"] == "https://${APP_HOST}{uri}"
    assert labels["caddy_0.handle_3"] == "@internal"
