"""The broker's settings, read from the environment into the app's config."""

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from .oauth import DEFAULT_SA_TOKEN_PATH

if TYPE_CHECKING:
    from flask import Flask

# What a setting that is on or off may say, in any case.
_ON = frozenset({"1", "true", "yes"})
_OFF = frozenset({"0", "false", "no"})


def _switch(name: str, *, default: bool) -> bool:
    """Read a setting that is on or off. Unset or empty it is `default`; anything but a yes or a no fails startup.

    For a switch that mustn't be guessed at: a misspelt `false` would otherwise leave it on, or off, unnoticed.
    """
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    if value not in _ON | _OFF:
        msg = f"{name} must be true or false"
        raise ValueError(msg)
    return value in _ON


def _provider_clients() -> dict[str, str]:
    """Read OAUTH_PROVIDER_CLIENTS: each provider's Pocket ID client. Anything but a JSON object of them fails startup.

    A provider left out by a mistake in the JSON would be refused (403) until someone read the logs, so the mistake
    stops the broker instead. The value isn't quoted: the message says what was wrong with it.
    """
    raw = os.environ.get("OAUTH_PROVIDER_CLIENTS", "").strip()
    if not raw:
        return {}
    wanted = 'a JSON object of each provider\'s name to its client ID, like {"glow": "countdown-provider-glow"}'
    try:
        clients = json.loads(raw)
    except ValueError:
        msg = f"OAUTH_PROVIDER_CLIENTS isn't JSON: it must be {wanted}"
        raise ValueError(msg) from None
    if not isinstance(clients, dict):
        msg = f"OAUTH_PROVIDER_CLIENTS isn't a JSON object: it must be {wanted}"
        raise ValueError(msg)  # noqa: TRY004 -- a setting's value is wrong, not an argument's type
    for provider, client_id in clients.items():
        if not provider or not isinstance(client_id, str) or not client_id:
            msg = f"OAUTH_PROVIDER_CLIENTS has a name or a client ID that is empty or not a string: it must be {wanted}"
            raise ValueError(msg)
    return clients


def _load_oauth(app: Flask) -> None:
    """Read the settings of Pocket ID's OAuth tokens for machines (oauth.py), once POCKET_ID_URL has been read.

    A pod or a screen gets a short-lived access token from Pocket ID, for a client of its own, and sends that as its
    bearer in place of a shared secret.
    """
    # The Pocket ID whose tokens the broker takes, by its address as the tokens' `iss` has it, which is without a slash
    # at the end. Unset (the default), it takes none: every caller goes on with its secret, and no screen is made a
    # client.
    app.config["OAUTH_ISSUER"] = os.environ.get("OAUTH_ISSUER", "").strip().rstrip("/")
    # Where that Pocket ID publishes the keys its tokens are signed with. Unset (the default), the issuer's own
    # /.well-known/jwks.json (oauth.verify_token).
    app.config["OAUTH_JWKS_URL"] = os.environ.get("OAUTH_JWKS_URL", "").strip()
    # What a token must be made out to (its `aud`) to open the device API: that API as Pocket ID knows it, which a
    # screen's client, and Devi's, asks for as its `resource`. Unset (the default), no token opens it.
    app.config["OAUTH_DEVICE_AUDIENCE"] = os.environ.get("OAUTH_DEVICE_AUDIENCE", "").strip()
    # The same for the internal API (/internal/providers/*, internal_auth.py), which a provider's client asks for.
    app.config["OAUTH_INTERNAL_AUDIENCE"] = os.environ.get("OAUTH_INTERNAL_AUDIENCE", "").strip()
    # Which Pocket ID client is each provider's: a JSON object of the provider's name in the contract (its x-provider)
    # to its client ID, like {"glow": "countdown-provider-glow"}. A provider's routes take a token of its own client
    # only, so one that isn't named here is refused. Unset (the default), none is named; anything but such an object
    # stops the broker starting.
    app.config["OAUTH_PROVIDER_CLIENTS"] = _provider_clients()
    # Devi's Pocket ID client, whose token moves a touchscreen between stable and beta as DEVI_TOKEN does
    # (auth.require_admin_or_devi). Unset (the default), no token does.
    app.config["OAUTH_DEVI_CLIENT_ID"] = os.environ.get("OAUTH_DEVI_CLIENT_ID", "").strip()
    # Whether what opened the broker before the tokens still does: a paired screen's secret on its routes,
    # INTERNAL_API_TOKEN and DEVI_TOKEN. On unless set to false, which is for once every caller has a token. Anything
    # but a true or a false stops the broker starting.
    app.config["ALLOW_LEGACY_AUTH"] = _switch("ALLOW_LEGACY_AUTH", default=True)

    # The tokens this image asks Pocket ID for itself (oauth.OAuthTokenFetcher), with its pod's ServiceAccount token
    # and no secret: the broker's, for Pocket ID's admin API (clients/pocket_id.py), and the bikes map provider's, for
    # the internal API (providers/internal_client.py). That provider runs without the app and reads the same names from
    # its own environment. OAUTH_TOKEN_URL is Pocket ID's token endpoint and OAUTH_CLIENT_ID the pod's client there.
    # With either unset (the default) no token is asked for, and the calls go on with POCKET_ID_API_KEY and
    # INTERNAL_API_TOKEN.
    app.config["OAUTH_TOKEN_URL"] = os.environ.get("OAUTH_TOKEN_URL", "").strip()
    app.config["OAUTH_CLIENT_ID"] = os.environ.get("OAUTH_CLIENT_ID", "").strip()
    # The file the cluster keeps the pod's ServiceAccount token for Pocket ID in (a projected volume).
    app.config["OAUTH_SA_TOKEN_PATH"] = os.environ.get("OAUTH_SA_TOKEN_PATH", "").strip() or DEFAULT_SA_TOKEN_PATH
    # What the bikes map provider's token is asked to be for (the request's `resource`): the internal API, as
    # OAUTH_INTERNAL_AUDIENCE names it here. Unset (the default), Pocket ID makes the token out to the client itself.
    app.config["OAUTH_AUDIENCE"] = os.environ.get("OAUTH_AUDIENCE", "").strip()
    # The same for the broker's own token: Pocket ID's admin API, which Pocket ID names by its address and /api.
    # Unset (the default), that of POCKET_ID_URL.
    pocket_id_api = f"{app.config['POCKET_ID_URL']}/api" if app.config["POCKET_ID_URL"] else ""
    app.config["OAUTH_POCKET_ID_AUDIENCE"] = os.environ.get("OAUTH_POCKET_ID_AUDIENCE", "").strip() or pocket_id_api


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
    # The header with the signed-in user's email, which the phone wizard offers as their Spotify account's.
    app.config["EMAIL_HEADER"] = os.environ.get("AUTH_EMAIL_HEADER", "Remote-Email")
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
    # The token Devi, the admin's phone app, moves a touchscreen between stable and beta with
    # (auth.require_admin_or_devi). Unset (the default), only an admin's login does.
    app.config["DEVI_TOKEN"] = os.environ.get("DEVI_TOKEN", "")
    # The token the providers (the bikes map provider here, and countdown's) call its internal API with
    # (/internal/providers/*, internal_auth.py), shared with them through OpenBao. Unset (the default), that API
    # answers 503 to everyone.
    app.config["INTERNAL_API_TOKEN"] = os.environ.get("INTERNAL_API_TOKEN", "")

    # Pocket ID's OAuth tokens for machines, which in time replace DEVI_TOKEN, INTERNAL_API_TOKEN and POCKET_ID_API_KEY.
    _load_oauth(app)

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
    # Claude (clients/claude.py), which guides a touchscreen's first setup: the touchscreens ask it through the broker.
    # The API key is a server secret, never sent to a device or logged. Unset (the default), the route answers 503.
    app.config["ANTHROPIC_API_KEY"] = os.environ.get("ANTHROPIC_API_KEY", "").strip()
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
