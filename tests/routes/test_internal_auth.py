"""The internal API's guard (broker/internal_auth.py) and its blueprints (broker/routes/internal).

First with INTERNAL_API_TOKEN alone, the one bearer there was; then with the providers' own tokens from Pocket ID
(tests/test_oauth.py's stand-in signs them), on the routes the contract lists (countdown-api's `internal`), each called
as the contract's example calls it.
"""

import logging
import re
import time

import pytest
from countdown_api import fixtures
from countdown_api import internal as contract
from flask import Blueprint, jsonify

from broker import oauth
from broker.internal_auth import require_internal_auth
from tests import test_oauth
from tests.test_oauth import AUDIENCE as DEVICE_API
from tests.test_oauth import PERSON, _private_key

# test_oauth's fixtures, which pytest finds by these names. Not imported by them: an import that only a test's
# argument uses looks unused, and shadowed by every such test.
pocket_id = test_oauth.pocket_id
clock = test_oauth.clock

TOKEN = "internal-token"
INTERNAL_API = "https://internal.countdown.example"
# Each provider's Pocket ID client, as OAUTH_PROVIDER_CLIENTS names them.
CLIENTS = {
    provider: f"countdown-provider-{provider}"
    for provider in ("bikes-map", "developer", "glow", "music", "nrk", "parcel")
}
# The contract's example of each route (how it is called) and of what the routes refuse a request with.
EXAMPLES = fixtures.load("internal_providers.json")
OPERATIONS = {operation.operation_id: operation for operation in contract.OPERATIONS}
every_route = pytest.mark.parametrize("operation", contract.OPERATIONS, ids=list(OPERATIONS))
GLOW = contract.LIST_GLOW_TARGETS

# A route of the tests' own under /internal/providers, so the guard is checked apart from what any real route does.
bp = Blueprint("internal_test", __name__, url_prefix="/internal/providers/test")


@bp.get("/ping")
@require_internal_auth("test")
def ping():
    return jsonify(pong=True)


@pytest.fixture
def internal(app):
    app.config["INTERNAL_API_TOKEN"] = TOKEN
    app.register_blueprint(bp)
    return app.test_client()


def test_the_right_token_is_let_in(internal):
    response = internal.get("/internal/providers/test/ping", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert response.get_json() == {"pong": True}


@pytest.mark.parametrize(
    "authorization",
    [None, "", "Bearer ", "Bearer wrong", TOKEN, f"Basic {TOKEN}", f"bearer {TOKEN}", f"Bearer {TOKEN}x", "Bearer é"],
)
def test_a_missing_or_wrong_token_is_401(internal, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    response = internal.get("/internal/providers/test/ping", headers=headers)
    assert response.status_code == 401
    assert response.get_json() == {"error": "unauthorized"}


def test_the_login_proxys_headers_are_not_a_way_in(internal, app):
    """Nothing on the cluster's network goes through the login, so its headers prove nothing here."""
    headers = {
        app.config["USER_HEADER"]: "user-1",
        app.config["GROUPS_HEADER"]: "admins,countdown",
        "Remote-User": "user-1",
        "X-Authentik-Uid": "user-1",
        "X-Authentik-Username": "user-1",
    }
    assert internal.get("/internal/providers/test/ping", headers=headers).status_code == 401


@pytest.mark.parametrize("token", ["", None])
def test_with_no_token_set_the_internal_api_is_off(internal, app, token):
    """Fail closed: an empty setting must not make an empty Bearer the key."""
    app.config["INTERNAL_API_TOKEN"] = token
    for authorization in ("Bearer ", f"Bearer {TOKEN}", None):
        headers = {} if authorization is None else {"Authorization": authorization}
        assert internal.get("/internal/providers/test/ping", headers=headers).status_code == 503


@pytest.mark.parametrize(
    ("path", "authorization"),
    [
        ("/internal/providers/test/ping", f"Bearer {TOKEN}"),
        ("/internal/providers/test/ping", "Bearer wrong"),
        ("/internal/providers/nothing-here", f"Bearer {TOKEN}"),
        ("/internal/providers", None),
    ],
)
def test_no_internal_answer_is_cached(internal, path, authorization):
    """Whether it worked, was refused or matched no route at all."""
    headers = {} if authorization is None else {"Authorization": authorization}
    assert internal.get(path, headers=headers).headers["Cache-Control"] == "no-store"


def test_other_answers_keep_their_own_caching(client):
    assert client.get("/about").headers.get("Cache-Control") != "no-store"


def test_the_internal_api_sends_no_cors_headers(internal, app):
    """No browser is meant to call it, a touchscreen's app included."""
    origin = next(iter(app.config["TOUCHSCREEN_RETURN_ORIGINS"]), None) or "https://the-max-mix.example"
    app.config["TOUCHSCREEN_RETURN_ORIGINS"] = frozenset({origin})
    for method in ("GET", "OPTIONS"):
        response = internal.open(
            "/internal/providers/test/ping",
            method=method,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Authorization": f"Bearer {TOKEN}",
            },
        )
        assert not [name for name, _ in response.headers if name.lower().startswith("access-control-")]


def test_the_token_comes_from_the_environment(app, monkeypatch):
    from broker import create_app  # noqa: PLC0415 -- beside its one use

    monkeypatch.setenv("INTERNAL_API_TOKEN", "from-the-environment")
    assert create_app().config["INTERNAL_API_TOKEN"] == "from-the-environment"
    monkeypatch.delenv("INTERNAL_API_TOKEN")
    assert create_app().config["INTERNAL_API_TOKEN"] == ""


def test_each_provider_has_a_blueprint_of_its_own_under_internal_providers(app):
    """So each provider's routes go in its own module, and the PRs adding them never touch the same file."""
    from broker.routes import internal  # noqa: PLC0415 -- beside its one use

    children = {child.name: child.url_prefix for child, _ in internal.bp._blueprints}
    assert internal.bp.url_prefix == "/internal/providers"
    assert children == {
        "bikes_map": "/bikes-map",
        "developer": "/developer",
        "glow": "/glow",
        "music": "/music",
        "nrk": "/nrk",
        "parcel": "/parcel",
    }
    assert "internal" in app.blueprints


def test_every_internal_route_needs_the_internal_token(app):
    """A route under /internal without require_internal_auth would be open to anything on the cluster's network."""
    unguarded = [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/internal") and not getattr(app.view_functions[rule.endpoint], "internal_auth", False)
    ]
    assert unguarded == []


def test_the_internal_api_is_outside_the_api_and_its_cors(app):
    from broker import cors  # noqa: PLC0415 -- beside its one use

    assert not [
        rule.rule
        for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("internal.") and rule.rule.startswith("/api")
    ]
    assert not any("/internal".startswith(prefix) or prefix.startswith("/internal") for prefix in cors.PATH_PREFIXES)
    assert not [path for path in cors.PATHS if path.startswith("/internal")]


# --- the providers' own tokens ------------------------------------------------------------------------------------


@pytest.fixture
def token_of(app, pocket_id):
    """Have the broker take the providers' tokens, and INTERNAL_API_TOKEN; return what signs one for a provider.

    `claims` replace the token's own, as PocketId.token takes them.
    """
    app.config.update(
        INTERNAL_API_TOKEN=TOKEN,
        OAUTH_INTERNAL_AUDIENCE=INTERNAL_API,
        OAUTH_DEVICE_AUDIENCE=DEVICE_API,
        OAUTH_PROVIDER_CLIENTS=dict(CLIENTS),
    )

    def _token_of(provider: str, **claims) -> str:
        return pocket_id.token(**{"aud": INTERNAL_API, "sub": f"client-{CLIENTS[provider]}"} | claims)

    return _token_of


def _call(app, operation: contract.Operation, bearer: str | None = None, **headers):
    """Call a route as the contract's example does, with the bearer if there is one."""
    example = EXAMPLES["operations"][operation.operation_id]
    if bearer is not None:
        headers["Authorization"] = f"Bearer {bearer}"
    return app.test_client().open(
        example["path"], method=operation.method, json=example.get("request"), headers=headers
    )


def _let_in(response) -> bool:
    """Return whether the guard let the request through to its route: nothing is in the database for it to find."""
    if response.status_code == 404:
        return response.get_json() == {"error": "not_linked"}
    return response.status_code == 200


def _refused_with(response, status: int, error: str) -> bool:
    return (
        response.status_code == status
        and response.get_json() == {"error": error}
        and response.headers["Cache-Control"] == "no-store"
    )


def _unauthorized(response) -> bool:
    return _refused_with(response, 401, "unauthorized")


def _forbidden(response) -> bool:
    return _refused_with(response, 403, "forbidden")


def _off(response) -> bool:
    return _refused_with(response, 503, "the internal API is off")


def _template(rule: str) -> str:
    """Return a Flask rule as the contract writes a path: `<owner_id>` as `{owner_id}`."""
    return re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule)


def test_every_internal_route_is_its_providers_as_the_contract_has_it(app):
    """The provider a route names decides whose token opens it, so it must be the contract's `x-provider`."""
    served = {
        (method, _template(rule.rule)): getattr(app.view_functions[rule.endpoint], "internal_provider", None)
        for rule in app.url_map.iter_rules()
        if rule.rule.startswith("/internal")
        for method in (rule.methods or set()) - {"HEAD", "OPTIONS"}
    }

    assert served == {
        (operation.method, operation.path_template): operation.provider for operation in OPERATIONS.values()
    }
    assert set(served.values()) == set(CLIENTS)


def test_the_guard_has_to_be_told_whose_route_it_is():
    """Put on a view with no provider named, it would otherwise take the view for one."""
    with pytest.raises(TypeError, match="takes the provider"):
        require_internal_auth(ping)  # ty: ignore[invalid-argument-type] -- the mistake it is there to catch


@every_route
def test_a_providers_own_token_opens_its_route(app, token_of, operation):
    assert _let_in(_call(app, operation, token_of(operation.provider)))


@every_route
def test_no_other_providers_token_opens_a_route(app, token_of, operation):
    """So a provider that is broken into reads nothing the broker keeps for another: music's on glow's, say."""
    others = sorted(set(CLIENTS) - {operation.provider})

    assert len(others) == 5
    assert [provider for provider in others if not _forbidden(_call(app, operation, token_of(provider)))] == []


def test_a_token_opens_nothing_of_a_provider_with_no_client_set(app, token_of):
    token = token_of("glow")
    app.config["OAUTH_PROVIDER_CLIENTS"] = {name: client for name, client in CLIENTS.items() if name != "glow"}

    assert _forbidden(_call(app, GLOW, token))
    assert _let_in(_call(app, contract.LIST_MUSIC_TARGETS, token_of("music")))

    app.config["OAUTH_PROVIDER_CLIENTS"] = {}

    assert _forbidden(_call(app, GLOW, token))
    assert _forbidden(_call(app, contract.LIST_MUSIC_TARGETS, token_of("music")))


def test_a_client_no_provider_has_opens_nothing(app, token_of):
    assert _forbidden(_call(app, GLOW, token_of("glow", sub="client-countdown-provider-weather")))


@every_route
def test_a_devices_token_is_a_401(app, token_of, pocket_id, operation):
    """It is made out to the devices' API, so it doesn't check out for this one: not a 403, as the contract says."""
    assert _unauthorized(_call(app, operation, pocket_id.token()))
    # Whichever client it says it is: the API a token is for is settled before whose it is.
    assert _unauthorized(_call(app, operation, token_of(operation.provider, aud=DEVICE_API)))


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": -3600},
        {"nbf": 3600},
        {"iss": "https://id.elsewhere.example"},
        {"aud": "https://internal.elsewhere.example"},
        {"sub": PERSON},
        {"sub": CLIENTS["glow"]},
        {"client_id": CLIENTS["music"]},
    ],
    ids=[
        "expired",
        "not yet in date",
        "another issuer's",
        "for another API",
        "a person's",
        "no client's",
        "two clients'",
    ],
)
def test_a_token_that_doesnt_check_out_is_a_401(app, token_of, claims):
    now = int(time.time())
    dated = {name: now + value if name in {"exp", "nbf"} else value for name, value in claims.items()}

    assert _unauthorized(_call(app, GLOW, token_of("glow", **dated)))


def test_a_token_someone_else_signed_is_a_401(app, token_of):
    forged = token_of("glow", private_key=_private_key("RSA", "someone else's"))

    assert _unauthorized(_call(app, GLOW, forged))
    assert _unauthorized(_call(app, GLOW, "not.a.token"))


def test_the_logins_headers_dont_make_up_for_a_token(app, token_of):
    signed_in = {app.config["USER_HEADER"]: "user-1", app.config["GROUPS_HEADER"]: "admins,countdown"}

    assert _forbidden(_call(app, GLOW, token_of("music"), **signed_in))
    assert _unauthorized(_call(app, GLOW, **signed_in))


@pytest.mark.parametrize(
    "refusal", [r for r in EXAMPLES["refusals"] if r["status"] in {401, 403, 503}], ids=lambda r: str(r["status"])
)
def test_the_three_refusals_are_the_contracts(app, token_of, refusal):
    operation = OPERATIONS[refusal["operation"]]
    bearer = None
    if refusal["status"] == 403:
        bearer = token_of(next(provider for provider in CLIENTS if provider != operation.provider))
    if refusal["status"] == 503:
        app.config.update(INTERNAL_API_TOKEN="", OAUTH_ISSUER="")

    response = _call(app, operation, bearer)

    assert response.status_code == refusal["status"]
    assert response.get_json() == refusal["answer"]
    assert response.headers["Cache-Control"] == contract.CACHE_CONTROL
    model = operation.responses[refusal["status"]]
    assert model is not None
    model.model_validate(response.get_json())


# --- which of the two bearers the broker takes ------------------------------------------------------------------------

# What each bearer is answered, by what the broker has set: whether INTERNAL_API_TOKEN still opens it
# (ALLOW_LEGACY_AUTH), whether there is one, and whether Pocket ID is set up for the internal API. In order: no bearer,
# INTERNAL_API_TOKEN, a provider's own token, and a bearer that is neither.
ANSWERS = [
    (True, True, True, (401, 200, 200, 401)),
    # The provider has its OAuth settings before the broker has: a 401 has it send INTERNAL_API_TOKEN instead.
    (True, True, False, (401, 200, 401, 401)),
    (True, False, True, (401, 401, 200, 401)),
    (True, False, False, (503, 503, 503, 503)),
    (False, True, True, (401, 401, 200, 401)),
    (False, True, False, (503, 503, 503, 503)),
    (False, False, True, (401, 401, 200, 401)),
    (False, False, False, (503, 503, 503, 503)),
]


@pytest.mark.parametrize("missing", ["OAUTH_ISSUER", "OAUTH_INTERNAL_AUDIENCE"])
@pytest.mark.parametrize(("legacy", "shared_token", "pocket_id_set_up", "statuses"), ANSWERS)
def test_what_each_bearer_is_answered(app, token_of, legacy, shared_token, pocket_id_set_up, statuses, missing):
    token = token_of("glow")
    app.config.update(ALLOW_LEGACY_AUTH=legacy, INTERNAL_API_TOKEN=TOKEN if shared_token else "")
    if not pocket_id_set_up:
        app.config[missing] = ""

    responses = [_call(app, GLOW, bearer) for bearer in (None, TOKEN, token, "neither")]

    assert tuple(response.status_code for response in responses) == statuses
    errors = {401: "unauthorized", 503: "the internal API is off"}
    assert [
        r for r in responses if r.status_code != 200 and not _refused_with(r, r.status_code, errors[r.status_code])
    ] == []


def test_with_the_shared_token_turned_off_only_a_providers_own_token_opens_its_routes(app, token_of):
    app.config["ALLOW_LEGACY_AUTH"] = False

    assert _unauthorized(_call(app, GLOW, TOKEN))
    assert _forbidden(_call(app, GLOW, token_of("music")))
    assert _let_in(_call(app, GLOW, token_of("glow")))


def test_an_empty_bearer_is_never_the_key(app, token_of):
    """Not with INTERNAL_API_TOKEN unset, and not with it turned off."""
    for settings in ({"INTERNAL_API_TOKEN": ""}, {"ALLOW_LEGACY_AUTH": False}, {"INTERNAL_API_TOKEN": None}):
        app.config.update(INTERNAL_API_TOKEN=TOKEN, ALLOW_LEGACY_AUTH=True)
        app.config.update(settings)

        assert _unauthorized(_call(app, GLOW, ""))
        assert _unauthorized(_call(app, GLOW, "None"))


# --- a token that can't be checked ------------------------------------------------------------------------------------


def test_while_the_keys_cant_be_fetched_a_token_is_a_401_so_its_provider_falls_back(app, token_of, pocket_id, clock):
    """The providers send INTERNAL_API_TOKEN after a 401 and after nothing else."""
    token = token_of("glow")
    pocket_id.answer = lambda _path: (503, {}, b"")

    assert _unauthorized(_call(app, GLOW, token))
    assert _let_in(_call(app, GLOW, TOKEN))

    pocket_id.answer = None
    clock[0] += oauth.JWKS_RETRY_S

    assert _let_in(_call(app, GLOW, token))


@pytest.mark.parametrize("settings", [{"ALLOW_LEGACY_AUTH": False}, {"INTERNAL_API_TOKEN": ""}])
def test_while_the_keys_cant_be_fetched_a_token_is_a_503_once_nothing_else_opens_the_api(
    app, token_of, pocket_id, clock, settings
):
    """The token may be good, and there is nothing to fall back to: the provider tries again."""
    app.config.update(settings)
    token = token_of("glow")
    pocket_id.answer = lambda _path: (503, {}, b"")

    assert _off(_call(app, GLOW, token))
    # A bearer that needs no keys is answered as ever.
    assert _unauthorized(_call(app, GLOW))
    assert _unauthorized(_call(app, GLOW, TOKEN))

    pocket_id.answer = None
    clock[0] += oauth.JWKS_RETRY_S

    assert _let_in(_call(app, GLOW, token))


@pytest.mark.parametrize(("legacy", "refused"), [(True, _unauthorized), (False, _off)])
def test_keys_at_an_address_that_cant_be_fetched_from_are_the_same(app, token_of, legacy, refused):
    app.config.update(ALLOW_LEGACY_AUTH=legacy, OAUTH_JWKS_URL="file:///etc/keys.json")

    assert refused(_call(app, GLOW, token_of("glow")))


# --- the log --------------------------------------------------------------------------------------------------


def _logged(caplog) -> list[tuple[str, str]]:
    return [(record.levelname, record.getMessage()) for record in caplog.records if record.name == "broker"]


def test_the_log_says_which_bearer_let_a_request_in(app, token_of, caplog):
    """The rollout goes by it: who is on a token, and who still sends the shared one."""
    token = token_of("glow")

    with caplog.at_level(logging.INFO, logger="broker"):
        assert _let_in(_call(app, GLOW, token))
        assert _let_in(_call(app, GLOW, TOKEN))

    assert _logged(caplog) == [
        ("INFO", "Internal API: let in to glow's routes by the token of the client countdown-provider-glow"),
        ("INFO", "Internal API: let in to glow's routes by INTERNAL_API_TOKEN"),
    ]
    assert not [secret for secret in (token, *token.split("."), TOKEN) if secret in caplog.text]


def test_the_log_says_why_a_token_was_refused_and_never_has_it(app, token_of, pocket_id, clock, caplog):
    tokens = [token_of("music"), token_of("glow", aud=DEVICE_API), token_of("glow")]
    refused, unchecked = "Internal API: the token of the client", "Internal API: a token for glow's routes"

    with caplog.at_level(logging.INFO, logger="broker"):
        assert _forbidden(_call(app, GLOW, tokens[0]))
        assert _unauthorized(_call(app, GLOW, tokens[1]))
        pocket_id.answer = lambda _path: (503, {}, b"")
        clock[0] += oauth.JWKS_LIFESPAN_S + 1
        assert _unauthorized(_call(app, GLOW, tokens[2]))
        assert _unauthorized(_call(app, GLOW, "wrong"))
        assert _unauthorized(_call(app, GLOW))

    assert _logged(caplog) == [
        (
            "WARNING",
            f"{refused} countdown-provider-music doesn't open glow's routes, as OAUTH_PROVIDER_CLIENTS has them",
        ),
        ("INFO", f"{unchecked} was refused: OAuth token refused: InvalidAudienceError"),
        ("INFO", f"{unchecked} couldn't be checked: OAuth keys: couldn't be fetched (PyJWKClientConnectionError)"),
    ]
    assert not [part for token in tokens for part in (token, *token.split(".")) if part in caplog.text]
