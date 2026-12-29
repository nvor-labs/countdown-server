"""The broker's settings, read from the environment into the app's config."""

import os
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask import Flask


def load(app: Flask) -> None:
    """Read the broker's settings from the environment. A missing required one fails startup."""
    app.secret_key = os.environ["FLASK_SECRET_KEY"]
    app.permanent_session_lifetime = timedelta(days=30)
    # Unset (the default) keeps the session cookie host-only. Set it to a parent domain, e.g.
    # ".countdown.run", to share the cookie (it carries only the Spotify OAuth state) with sibling subdomains.
    app.config["SESSION_COOKIE_DOMAIN"] = os.environ.get("SESSION_COOKIE_DOMAIN") or None
    # Flask reads neither from the environment by itself. The cluster's manifests set Secure (every environment is
    # served over https); unset, as in local development over plain http, the cookie is sent without it. SameSite is Lax
    # unless set: Spotify's callback is a top-level GET, which Lax still sends the cookie on.
    app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "").lower() == "true"
    app.config["SESSION_COOKIE_SAMESITE"] = os.environ.get("SESSION_COOKIE_SAMESITE") or "Lax"
    # The most any request may send: a 413 past it. A clip (routes/clips.py) sets a bigger limit of its own.
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

    # The request header the login proxy (Caddy forward auth to Tinyauth) puts the signed-in user's id in: Tinyauth's
    # Remote-Sub, the OIDC `sub` of Pocket ID, which is the user's Pocket ID id. Caddy overwrites it on every
    # browser-facing request, so only the proxy can set it.
    app.config["USER_HEADER"] = os.environ.get("AUTH_USER_HEADER", "Remote-Sub")
    # The header with the signed-in user's name, which is only shown.
    app.config["USERNAME_HEADER"] = os.environ.get("AUTH_USERNAME_HEADER", "Remote-Name")
    # The header with the signed-in user's Pocket ID groups (their names, comma-separated), from the same proxy.
    app.config["GROUPS_HEADER"] = os.environ.get("AUTH_GROUPS_HEADER", "Remote-Groups")

    # Pocket ID, the passkey login, whose admin API says which groups a device's owner is in (clients/pocket_id.py).
    # Unset (the default), they're in none; the key is a server secret, never sent to a device or logged.
    app.config["POCKET_ID_URL"] = os.environ.get("POCKET_ID_URL", "").rstrip("/")
    app.config["POCKET_ID_API_KEY"] = os.environ.get("POCKET_ID_API_KEY", "")
    # The name (not the id) of the Pocket ID group whose members may use Podcasts (NRK): the rest see no Podcasts tab,
    # NRK link or podcast routes. Unset, everyone may.
    app.config["PODCASTS_GROUP"] = os.environ.get("PODCASTS_GROUP", "").strip()
    # The name (not the id) of the Pocket ID group whose members are the server's admins: they see every touchscreen
    # and set its update channel (routes/admin.py). Unset (the default), no one is.
    app.config["ADMIN_GROUP"] = os.environ.get("ADMIN_GROUP", "").strip()
    # The settings site's own address, for Spotify's way back to it. Unset, the address the request came by.
    app.config["SITE_URL"] = os.environ.get("SITE_URL", "").rstrip("/")
    # Where /register may send a touchscreen back to once it's registered: the tablet app's origins (scheme://host[:port],
    # space-separated; a custom scheme like maxmix://callback works the same). Unset (the default), no return URL is
    # taken, and the page says it's done instead.
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset(
        origin.rstrip("/").lower() for origin in os.environ.get("TOUCHSCREEN_RETURN_ORIGINS", "").split()
    )

    app.config["SPOTIFY_CLIENT_ID"] = os.environ["SPOTIFY_CLIENT_ID"]
    app.config["SPOTIFY_CLIENT_SECRET"] = os.environ["SPOTIFY_CLIENT_SECRET"]
    app.config["SPOTIFY_REDIRECT_URI"] = os.environ["SPOTIFY_REDIRECT_URI"]
    app.config["TFL_APP_KEY"] = os.environ.get("TFL_APP_KEY", "")
    # Binable's key (clients/binable.py), which a household address outside Norway is checked with as it's saved: the
    # one countdown's bins provider has. Unset (the default), Binable is asked without one, at its anonymous limit of a
    # handful of requests.
    app.config["BINABLE_API_KEY"] = os.environ.get("BINABLE_API_KEY", "").strip()
    # The IP location data for suggesting a weather location (services/geoip.py); the image has it in /app/geodata.
    app.config["GEODATA_DIR"] = os.environ.get("GEODATA_DIR", str(Path(__file__).resolve().parent.parent / "geodata"))
    # Where the phone wizards' bundles are unpacked, a folder per release (services/wizard_bundles.py): the volume
    # Caddy serves /wizard/ from (nvor-labs/cluster, countdown/wizard.yaml), which the broker writes and Caddy only
    # reads.
    app.config["WIZARD_ROOT"] = os.environ.get("WIZARD_ROOT", "/srv/wizard")
    # Where the Bikes tab's maps are kept, a file per bike-share position (services/bikes_map.py): the volume the bikes
    # map provider cuts them into, which the broker only reads (getBikesMap).
    app.config["BIKES_MAP_ROOT"] = os.environ.get("BIKES_MAP_ROOT", "/srv/bikes-map")
    app.config["CREDENTIAL_ENCRYPTION_KEY"] = os.environ["CREDENTIAL_ENCRYPTION_KEY"]
    # Unset (the default) turns GET /api/status/devices off.
    app.config["STATUS_TOKEN"] = os.environ.get("STATUS_TOKEN", "")
    # The token Devi, the admin's phone app, moves a touchscreen between stable and beta with
    # (auth.require_admin_or_devi). Unset (the default), only an admin's login does.
    app.config["DEVI_TOKEN"] = os.environ.get("DEVI_TOKEN", "")
    # The token the providers (the bikes map provider here, and countdown's) call its internal API with
    # (/internal/providers/*, internal_auth.py), shared with them in internal.env. Unset (the default), that API
    # answers 503 to everyone.
    app.config["INTERNAL_API_TOKEN"] = os.environ.get("INTERNAL_API_TOKEN", "")

    # Tailscale (clients/tailscale.py): a paired touchscreen is handed an auth key to join the admin's tailnet with, so
    # the admin can reach it wherever it lives. The keys are made with an OAuth client of that tailnet, which also
    # removes the node of one that is set up again, with the scopes `auth_keys` and `devices:core` and the tag below (a
    # server secret, never sent to a device or logged). Unset (the default), no keys are made and the route answers 503.
    app.config["TAILSCALE_OAUTH_CLIENT_ID"] = os.environ.get("TAILSCALE_OAUTH_CLIENT_ID", "")
    app.config["TAILSCALE_OAUTH_CLIENT_SECRET"] = os.environ.get("TAILSCALE_OAUTH_CLIENT_SECRET", "")
    # The tag a touchscreen joins with, which the OAuth client owns and the tailnet's access rules name.
    app.config["TAILSCALE_KIOSK_TAG"] = os.environ.get("TAILSCALE_KIOSK_TAG", "tag:kiosk").strip()
    # Whether a key approves its touchscreen beforehand. Unset (the default) it doesn't: with device approval on in
    # the tailnet, the touchscreen waits there until the admin approves it.
    app.config["TAILSCALE_PREAUTHORIZED"] = os.environ.get("TAILSCALE_PREAUTHORIZED", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    # Telegram (clients/telegram.py): a bot that tells the admin when a touchscreen is handed a Tailscale auth key, so
    # they know to approve it in the tailnet, which sends no notice of its own. The bot's token is a server secret,
    # never sent to a device or logged; the chat is the admin's with the bot. Unset (the default), no one is told.
    app.config["TELEGRAM_BOT_TOKEN"] = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    app.config["TELEGRAM_ADMIN_CHAT_ID"] = os.environ.get("TELEGRAM_ADMIN_CHAT_ID", "").strip()

    # Tablet clips (services/clips.py): countdown-server is a Matrix application service on this homeserver, acting
    # as each touchscreen's own Matrix user (@kiosk-<device id>). MATRIX_URL is the client API as the broker reaches
    # it, MATRIX_SERVER_NAME the users' domain. MATRIX_AS_TOKEN is the appservice's token (a server secret, never sent
    # to a device or logged); unset (the default), clips are off and their routes answer 503. MATRIX_HS_TOKEN is only
    # in the registration: the homeserver has no URL to push to.
    app.config["MATRIX_URL"] = os.environ.get("MATRIX_URL", "http://continuwuity:8008").rstrip("/")
    app.config["MATRIX_SERVER_NAME"] = os.environ.get("MATRIX_SERVER_NAME", "vorkinn.org")
    app.config["MATRIX_AS_TOKEN"] = os.environ.get("MATRIX_AS_TOKEN", "")
    app.config["MATRIX_HS_TOKEN"] = os.environ.get("MATRIX_HS_TOKEN", "")

    # Which deployment this is (config/<environment>.env sets it). Anything but prod is named in a banner on every page
    # and before each page's title, so the dev site can't be mistaken for the real one.
    environment = os.environ.get("ENVIRONMENT", "prod").strip().lower()
    app.config["ENVIRONMENT_LABEL"] = "" if environment in ("", "prod") else environment.upper()

    # Where the broker keeps a copy of its database for the dev db-viewer (services/db_viewer.py): the viewer can't read
    # the database itself, which is in WAL mode. Only where DB_VIEWER turns the viewer on; empty
    # elsewhere, as in production, where no copy is made. The cluster mounts the copy's volume at /app/db-viewer.
    db_viewer = os.environ.get("DB_VIEWER") == "true"
    app.config["DB_VIEWER_SNAPSHOT"] = (
        os.environ.get("DB_VIEWER_SNAPSHOT", "/app/db-viewer/broker.db") if db_viewer else ""
    )

    # Mosquitto, where the tablets' latest states are published for Devi (services/device_status.py). Only where MQTT
    # turns it on, as the cluster then runs one; empty elsewhere, and nothing is published. The password is that of its
    # user countdown-server, a server secret.
    app.config["MQTT_HOST"] = os.environ.get("MQTT_HOST", "127.0.0.1") if os.environ.get("MQTT") == "true" else ""
    app.config["MQTT_PORT"] = int(os.environ.get("MQTT_PORT", "1883"))
    app.config["MQTT_PASSWORD"] = os.environ.get("MQTT_PASSWORD", "")

    # For debugging sign-in redirects only (request_log.py).
    app.config["LOG_REQUEST_HEADERS"] = os.environ.get("LOG_REQUEST_HEADERS", "").lower() in ("1", "true")
