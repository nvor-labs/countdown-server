"""The broker's app: create_app() builds it with its config, database, throttles, blueprints and CLI.

Every route it serves is listed at /apidoc, with the schemas its JSON routes declare (api_docs.py).
"""

import os
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import redis
from flask import Flask, Response, current_app, jsonify, request
from werkzeug.middleware.proxy_fix import ProxyFix

from . import api_docs, cli, config, cors, internal_auth, log_format, request_log
from . import db as db_module
from .auth import current_user, current_username
from .clients import mqtt
from .clients.tailscale import KEY_TTL_SECONDS
from .routes import (
    account,
    admin,
    backgrounds,
    clips,
    devices,
    frames,
    internal,
    kiosk_health,
    location,
    pages,
    place_search,
    podcast_search,
    register,
    setup_api,
    spotify_oauth,
    spotify_sign_in_page,
    status,
    stop_search,
)
from .services.claude_allowance import ClaudeAllowance
from .services.pair_throttle import (
    MAX_REGISTRATION_LOCKOUT_SECONDS,
    REGISTRATIONS_PER_MINUTE,
    PairThrottle,
)
from .services.tailscale_keys import LiveKeys

if TYPE_CHECKING:
    from flask.typing import ResponseReturnValue

CHANGES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# Every answer's, unless the route set its own. The referrer is kept within the site, not no-referrer: under that a
# browser sends a form's POST to its own site with `Origin: null`, which the same-origin check refuses where the
# browser doesn't send Sec-Fetch-Site.
RESPONSE_HEADERS = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "X-Frame-Options": "DENY"}


def create_app() -> Flask:
    """Build the app: logging, config, database, throttles, blueprints and the CLI."""
    # Before app.logger is first used, as Flask gives it a plain-text handler of its own if nothing else would write
    # its records.
    log_format.configure_logging()
    # The package's name, as when this was broker/__init__.py: app.logger is `broker`, and the templates and static
    # files are found beside it.
    app = Flask("broker")

    # Caddy is the only thing that calls the app's routes (gunicorn's main port is not published, and only trusted
    # services share its networks), so trust the one X-Forwarded-For hop it adds: request.remote_addr is then the
    # visitor's IP rather than Caddy's, which the /pair and /register throttles depend on. On the internal port
    # a caller can set the header as it likes, but nothing there reads remote_addr: that port answers /internal/* and
    # nothing else, which the wrapper outside this one enforces.
    app.wsgi_app = internal_auth.OnlyInternalOnItsPort(ProxyFix(app.wsgi_app, x_for=1))

    config.load(app)
    db_module.init_app(app)

    request_log.init_app(app)
    app.before_request(_same_origin_changes_only)
    app.after_request(_add_response_headers)
    cors.init_app(app)
    app.context_processor(
        lambda: {"username": current_username(), "environment_label": app.config["ENVIRONMENT_LABEL"]}
    )

    app.extensions["pair_throttle"] = PairThrottle()
    app.extensions["register_throttle"] = PairThrottle(
        max_events=REGISTRATIONS_PER_MINUTE, max_lockout=MAX_REGISTRATION_LOCKOUT_SECONDS
    )
    # The Tailscale auth key each touchscreen was last handed, which its next one takes the place of.
    app.extensions["tailscale_keys"] = LiveKeys(ttl=KEY_TTL_SECONDS)
    # How often each touchscreen has asked Claude in the last day.
    app.extensions["claude_allowance"] = ClaudeAllowance()

    app.extensions["redis"] = redis.Redis.from_url(
        os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
        password=os.environ.get("REDIS_PASSWORD"),
        decode_responses=True,
        socket_timeout=1,  # a dead Redis can't hang a config save
        socket_connect_timeout=1,
    )
    # The same Redis for the screens' frames, which are bytes (services/frame_record.py): redis-py decodes per client,
    # not per call.
    app.extensions["redis_bytes"] = redis.Redis.from_url(
        os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
        password=os.environ.get("REDIS_PASSWORD"),
        socket_timeout=1,  # a dead Redis can't hang a screen's poll for long: it's told to ask again
        socket_connect_timeout=1,
    )

    # The tablets' latest states, to Mosquitto for Devi (services/device_status.py): None where MQTT is off. It connects
    # with the first message. And what each tablet said was wrong in its last report.
    app.extensions["mqtt"] = (
        mqtt.Publisher(
            app.config["MQTT_HOST"],
            app.config["MQTT_PORT"],
            username="countdown-server",
            password=app.config["MQTT_PASSWORD"],
        )
        if app.config["MQTT_HOST"]
        else None
    )
    app.extensions["kiosk_problems"] = {}

    app.register_blueprint(devices.bp)
    app.register_blueprint(clips.bp)
    app.register_blueprint(backgrounds.bp)
    app.register_blueprint(spotify_oauth.bp)
    app.register_blueprint(pages.bp)
    app.register_blueprint(account.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(register.bp)
    app.register_blueprint(spotify_sign_in_page.bp)
    app.register_blueprint(stop_search.bp)
    app.register_blueprint(place_search.bp)
    app.register_blueprint(podcast_search.bp)
    app.register_blueprint(location.bp)
    app.register_blueprint(setup_api.bp)
    app.register_blueprint(frames.bp)
    app.register_blueprint(kiosk_health.bp)
    app.register_blueprint(status.bp)
    # The providers' own API, outside /api: routes/internal.
    app.register_blueprint(internal.bp)

    api_docs.init_app(app)

    app.cli.add_command(cli.devices)
    app.cli.add_command(cli.config)
    app.cli.add_command(cli.store)
    app.cli.add_command(cli.backgrounds)

    return app


def _same_origin_changes_only() -> ResponseReturnValue | None:
    """Refuse a change whose login is the browser's cookie unless it came from this site's own pages.

    A browser sends the cookie (and so the login proxy names the user) with another site's form too. A device's or a
    provider's login is its Authorization header, which another site can't send, and the touchscreen app's calls carry
    no cookie, so neither is checked. Sec-Fetch-Site says where the request came from; a browser too old to send it
    sends Origin.
    """
    if request.method not in CHANGES or "Authorization" in request.headers:
        return None
    if current_user() is None and current_app.config["SESSION_COOKIE_NAME"] not in request.cookies:
        return None
    site = request.headers.get("Sec-Fetch-Site")
    if site is not None:
        allowed = site == "same-origin"
    else:
        origin = request.headers.get("Origin", "")
        allowed = bool(origin) and urlsplit(origin).netloc == request.host
    return None if allowed else (jsonify(error="only this site's own pages may"), 403)


def _add_response_headers(response: Response) -> Response:
    for name, value in RESPONSE_HEADERS.items():
        response.headers.setdefault(name, value)
    return response
