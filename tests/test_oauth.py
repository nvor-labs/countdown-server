"""Pocket ID's OAuth tokens (broker/oauth.py): checking one, getting the broker's own, and their settings.

verify_token is checked against PocketId below, a stand-in that serves real keys over HTTP and signs tokens with them:
PyJWT fetches the keys with urllib, which `responses` doesn't stand in for. The token endpoint is mocked (responses).
"""

import base64
import functools
import hashlib
import hmac
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl

import jwt
import pytest
import requests
import responses
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from flask import Flask
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from broker import config, create_app, oauth
from broker.oauth import (
    OAuthError,
    OAuthNotConfiguredError,
    OAuthPrincipal,
    OAuthTokenFetcher,
    OAuthUnavailableError,
    looks_like_jwt,
    verify_token,
)

AUDIENCE = "https://api.countdown.example"
CLIENT_ID = "screen-0a1b2c3d4e5f"
KEY_ID = "key-1"
# A person's `sub`: their Pocket ID user id.
PERSON = "8c0b1f4e-6d1a-4a8e-9b3f-2f1c2d3e4f5a"
# The kind of key each algorithm signs with.
KEY_KINDS = {"RS256": "RSA", "PS256": "RSA", "ES256": "P-256", "ES384": "P-384"}


@functools.cache
def _private_key(kind: str, which: str = "first"):
    """Return a private key of a kind, the same one each time, as an RSA key takes a while to make.

    `which` tells two of a kind apart.
    """
    del which
    if kind == "P-256":
        return ec.generate_private_key(ec.SECP256R1())
    if kind == "P-384":
        return ec.generate_private_key(ec.SECP384R1())
    return rsa.generate_private_key(public_exponent=65537, key_size=1024 if kind == "weak RSA" else 2048)


def _jwk(key_id: str, private_key, algorithm: str | None) -> dict:
    """Return the public key as Pocket ID publishes it, naming `algorithm` as the key's own if there is one."""
    if isinstance(private_key, rsa.RSAPrivateKey):
        jwk = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    else:
        jwk = ECAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    return jwk | {"kid": key_id, "use": "sig"} | ({"alg": algorithm} if algorithm else {})


def _part(value: dict) -> str:
    """Return a JWT's header or payload: its JSON as base64url, unpadded."""
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()


class PocketId:
    """A stand-in for Pocket ID: it serves its public keys as a JWKS, at any path, and signs tokens with them.

    `asked` is the path of each request for the keys, oldest first. `answer`, when set, is given each path and says
    what is answered in place of the keys (a status, headers and a body), or None for the keys after all. `delay_s` is
    how long each answer takes.
    """

    def __init__(self):
        # Each key by its ID: the private key, the algorithm it signs with, and whether its JWK names that algorithm.
        self.keys = {}
        self.asked = []
        self.answer = None
        self.delay_s = 0.0
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                stand_in.asked.append(self.path)
                time.sleep(stand_in.delay_s)
                keys = (200, {"Content-Type": "application/json"}, json.dumps(stand_in.jwks()).encode())
                status, headers, body = (stand_in.answer and stand_in.answer(self.path)) or keys
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.url = f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        return False

    def add_key(self, key_id: str, algorithm: str, *, private_key=None, named: bool = True) -> None:
        """Publish a key that signs with `algorithm`: `private_key`'s, or the session's own of that kind."""
        self.keys[key_id] = (private_key or _private_key(KEY_KINDS[algorithm]), algorithm, named)

    def jwks(self) -> dict:
        return {
            "keys": [
                _jwk(key_id, private_key, algorithm if named else None)
                for key_id, (private_key, algorithm, named) in self.keys.items()
            ]
        }

    def claims(self, **claims) -> dict:
        """Return the claims of a client's own token, in date. `claims` replace them; one that is None is left out."""
        now = int(time.time())
        own = {"iss": self.url, "aud": AUDIENCE, "sub": f"client-{CLIENT_ID}", "iat": now, "exp": now + 3600}
        return {name: value for name, value in (own | claims).items() if value is not None}

    def token(self, key_id: str = KEY_ID, *, algorithm: str | None = None, private_key=None, **claims) -> str:
        """Sign a token as the key `key_id`, with its own algorithm and private key unless others are given."""
        own_key, own_algorithm, _named = self.keys[key_id]
        return jwt.encode(
            self.claims(**claims), private_key or own_key, algorithm=algorithm or own_algorithm, headers={"kid": key_id}
        )


@pytest.fixture
def pocket_id(app, monkeypatch):
    """Return a stand-in Pocket ID with one RSA key, which the app takes tokens from; in an app context."""
    # urllib would send the request for the keys through a proxy the environment names.
    monkeypatch.setenv("no_proxy", "*")
    with PocketId() as stand_in:
        stand_in.add_key(KEY_ID, "RS256")
        app.config.update(OAUTH_ISSUER=stand_in.url, OAUTH_JWKS_URL="")
        with app.app_context():
            yield stand_in


@pytest.fixture
def clock(monkeypatch):
    """Return the monotonic clock the keys and the fetcher go by, which a test moves on."""
    now = [1000.0]
    monkeypatch.setattr(oauth.time, "monotonic", lambda: now[0])
    return now


def _stands_alone(error: OAuthError) -> bool:
    """Return whether a traceback of the error would show no other: what it stands for was dropped (`from None`)."""
    return error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


def _refused(token: str, audience: str = AUDIENCE) -> OAuthError:
    """Check the token is refused as a bad one, in words that say nothing of it, and return the refusal."""
    with pytest.raises(OAuthError) as refusal:
        verify_token(token, audience)
    error = refusal.value
    assert type(error) is OAuthError
    assert not token or token not in str(error)
    assert _stands_alone(error)
    return error


# --- looks_like_jwt ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["a.b.c", "A-_9.b-_0.c_-Z", "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln"])
def test_three_parts_of_base64url_look_like_a_jwt(token):
    assert looks_like_jwt(token)


def test_a_token_pocket_id_signed_looks_like_a_jwt(pocket_id):
    assert looks_like_jwt(pocket_id.token())


@pytest.mark.parametrize(
    "token",
    [
        "",
        ".",
        "..",
        "abc",
        "a.b",
        "a.b.c.d",
        ".b.c",
        "a..c",
        "a.b.",
        "a.b.c=",
        "a+.b.c",
        "a/.b.c",
        "a.b.c\n",
        " a.b.c",
        "a.b c.d",
        "a.b.\u00e7",
        "a.b.\u0663",
        # What a bearer is otherwise: a screen's secret, in the shapes they come in.
        "a-very-long-device-secret-value",
        "3f9c2b7e1d4a6f8091a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f708",
        "8c0b1f4e-6d1a-4a8e-9b3f-2f1c2d3e4f5a",
        "nIx3_Vq0tP-8sKf2LwYdZ7uRb1Ec6aGh",
    ],
)
def test_anything_else_doesnt_look_like_a_jwt(token):
    assert not looks_like_jwt(token)


# --- verify_token: a good token ---------------------------------------------------------------------------------------


def test_only_the_four_algorithms_are_taken():
    assert oauth.ALGORITHMS == ("RS256", "PS256", "ES256", "ES384")


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("algorithm", oauth.ALGORITHMS)
def test_a_clients_token_signed_with_any_of_the_algorithms_gives_its_client(pocket_id, algorithm, named):
    """Whether or not the published key names its algorithm: without one, PyJWT takes an RSA key for RS256's."""
    pocket_id.add_key("key-2", algorithm, named=named)

    assert verify_token(pocket_id.token("key-2"), AUDIENCE) == OAuthPrincipal(CLIENT_ID)


def test_an_rsa_key_checks_a_ps256_token_though_it_names_rs256(pocket_id):
    assert verify_token(pocket_id.token(algorithm="PS256"), AUDIENCE) == OAuthPrincipal(CLIENT_ID)


def test_the_client_is_the_subject_without_its_prefix(pocket_id):
    assert verify_token(pocket_id.token(sub="client-client-provider"), AUDIENCE) == OAuthPrincipal("client-provider")


def test_a_client_id_that_agrees_with_the_subject_is_fine(pocket_id):
    assert verify_token(pocket_id.token(client_id=CLIENT_ID), AUDIENCE) == OAuthPrincipal(CLIENT_ID)


def test_a_token_for_several_apis_is_good_for_each(pocket_id):
    token = pocket_id.token(aud=["https://internal.countdown.example", AUDIENCE])

    assert verify_token(token, AUDIENCE) == OAuthPrincipal(CLIENT_ID)


def test_the_clocks_may_differ_by_half_a_minute(pocket_id):
    now = int(time.time())
    just_expired = pocket_id.token(exp=now - oauth.LEEWAY_S + 10)
    not_quite_yet = pocket_id.token(nbf=now + oauth.LEEWAY_S - 10, iat=now + oauth.LEEWAY_S - 10)

    assert verify_token(just_expired, AUDIENCE) == OAuthPrincipal(CLIENT_ID)
    assert verify_token(not_quite_yet, AUDIENCE) == OAuthPrincipal(CLIENT_ID)


# --- verify_token: claims that are refused ----------------------------------------------------------------------------


def test_an_expired_token_is_refused(pocket_id):
    error = _refused(pocket_id.token(exp=int(time.time()) - oauth.LEEWAY_S - 10))

    assert str(error) == "OAuth token refused: ExpiredSignatureError"


@pytest.mark.parametrize("claim", ["nbf", "iat"])
def test_a_token_from_the_future_is_refused(pocket_id, claim):
    _refused(pocket_id.token(**{claim: int(time.time()) + oauth.LEEWAY_S + 10}))


@pytest.mark.parametrize("exp", [None, "tomorrow", float("inf")])
def test_a_token_that_doesnt_say_when_it_expires_is_refused(pocket_id, exp):
    _refused(pocket_id.token(exp=exp))


def test_another_issuers_token_is_refused(pocket_id):
    error = _refused(pocket_id.token(iss="https://id.elsewhere.example"))

    assert str(error) == "OAuth token refused: InvalidIssuerError"


@pytest.mark.parametrize("change", ["{}/", "{}/api", ""])
def test_the_issuer_must_be_the_one_set_to_the_letter(pocket_id, change):
    _refused(pocket_id.token(iss=change.format(pocket_id.url) or None))


@pytest.mark.parametrize(
    "aud",
    [
        "https://internal.countdown.example",
        ["https://internal.countdown.example", "https://elsewhere.example"],
        f"{AUDIENCE}/",
        # With no `resource` asked for, Pocket ID makes the token out to the client itself.
        CLIENT_ID,
        [],
        None,
    ],
)
def test_a_token_for_another_api_is_refused(pocket_id, aud):
    _refused(pocket_id.token(aud=aud))


def test_a_token_is_only_good_for_the_api_it_is_checked_for(pocket_id):
    token = pocket_id.token()

    assert verify_token(token, AUDIENCE) == OAuthPrincipal(CLIENT_ID)
    _refused(token, audience="https://internal.countdown.example")


@pytest.mark.parametrize("sub", [PERSON, f"user-{PERSON}", "client-", "Client-screen-1", " client-screen-1", None])
def test_a_token_that_isnt_a_clients_own_is_refused(pocket_id, sub):
    """A person's `sub` is their user id; only a client's own token has `client-` and the client's ID."""
    _refused(pocket_id.token(sub=sub))


@pytest.mark.parametrize("client_id", ["screen-ffffffffffff", f"client-{CLIENT_ID}", "", 7, [CLIENT_ID]])
def test_a_client_id_that_disagrees_with_the_subject_is_refused(pocket_id, client_id):
    error = _refused(pocket_id.token(client_id=client_id))

    assert str(error) == "OAuth token refused: its client_id isn't its subject's"


# --- verify_token: signatures that are refused ------------------------------------------------------------------------


def test_a_token_with_no_signature_is_refused_and_no_keys_are_fetched_for_it(pocket_id):
    unsigned = jwt.encode(pocket_id.claims(), "", algorithm="none", headers={"kid": KEY_ID})
    assert unsigned.endswith(".")

    for token in (unsigned, f"{unsigned}c2lnbmF0dXJl"):
        assert str(_refused(token)) == "OAuth token refused: its algorithm isn't one the broker takes"
    assert pocket_id.asked == []


def test_a_token_signed_with_the_public_key_as_a_secret_is_refused(pocket_id):
    """The HS256 trick: anyone has the public key, so it mustn't pass for the secret of a symmetric signature."""
    public_key = pocket_id.keys[KEY_ID][0].public_key()
    secrets = [
        public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo),
        public_key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.PKCS1),
        json.dumps(pocket_id.jwks()["keys"][0]).encode(),
    ]
    signed = f"{_part({'alg': 'HS256', 'typ': 'JWT', 'kid': KEY_ID})}.{_part(pocket_id.claims())}"

    for secret in secrets:
        signature = base64.urlsafe_b64encode(hmac.new(secret, signed.encode(), hashlib.sha256).digest()).rstrip(b"=")
        error = _refused(f"{signed}.{signature.decode()}")
        assert str(error) == "OAuth token refused: its algorithm isn't one the broker takes"
    assert pocket_id.asked == []


@pytest.mark.parametrize("algorithm", ["RS384", "RS512", "PS384", "PS512"])
def test_a_token_pocket_id_signed_with_another_algorithm_is_refused(pocket_id, algorithm):
    error = _refused(pocket_id.token(algorithm=algorithm))

    assert str(error) == "OAuth token refused: its algorithm isn't one the broker takes"


@pytest.mark.parametrize("alg", [None, 7, ["RS256"], "rs256", ""])
def test_a_header_whose_algorithm_isnt_one_of_them_is_refused(pocket_id, alg):
    header = {"typ": "JWT", "kid": KEY_ID} | ({} if alg is None else {"alg": alg})
    _, payload, signature = pocket_id.token().split(".")

    _refused(f"{_part(header)}.{payload}.{signature}")
    assert pocket_id.asked == []


def test_a_token_signed_with_someone_elses_key_is_refused(pocket_id):
    error = _refused(pocket_id.token(private_key=_private_key("RSA", "someone else's")))

    assert str(error) == "OAuth token refused: InvalidSignatureError"


def test_a_token_whose_claims_were_changed_is_refused(pocket_id):
    header, _, signature = pocket_id.token().split(".")

    _refused(f"{header}.{_part(pocket_id.claims(sub='client-screen-ffffffffffff'))}.{signature}")


def test_a_token_whose_algorithm_isnt_its_keys_is_refused(pocket_id):
    """An EC signature that names the RSA key, and an RSA one that names the EC key."""
    pocket_id.add_key("key-2", "ES256")

    for key_id, signed_as in ((KEY_ID, "key-2"), ("key-2", KEY_ID)):
        private_key, algorithm, _named = pocket_id.keys[signed_as]
        error = _refused(pocket_id.token(key_id, algorithm=algorithm, private_key=private_key))
        assert str(error) == "OAuth token refused: its algorithm isn't its key's"


def test_an_ec_key_checks_only_its_own_curves_algorithm(pocket_id):
    pocket_id.add_key("key-2", "ES256")
    pocket_id.add_key("key-3", "ES384")

    _refused(pocket_id.token("key-2", algorithm="ES384", private_key=pocket_id.keys["key-3"][0]))
    _refused(pocket_id.token("key-3", algorithm="ES256", private_key=pocket_id.keys["key-2"][0]))


def test_a_token_signed_with_a_key_too_short_to_trust_is_refused(pocket_id):
    pocket_id.add_key("key-2", "RS256", private_key=_private_key("weak RSA"))

    with pytest.warns(jwt.InsecureKeyLengthWarning):  # PyJWT's, as the stand-in signs
        token = pocket_id.token("key-2")
    error = _refused(token)

    assert str(error) == "OAuth token refused: InvalidKeyError"


@pytest.mark.parametrize("kid", [None, "", 7])
def test_a_token_that_names_no_key_is_refused_and_no_keys_are_fetched_for_it(pocket_id, kid):
    header = {"alg": "RS256", "typ": "JWT"} | ({} if kid is None else {"kid": kid})
    _, payload, signature = pocket_id.token().split(".")

    _refused(f"{_part(header)}.{payload}.{signature}")
    assert pocket_id.asked == []


@pytest.mark.parametrize(
    "token", ["", "not-a-token", "a.b.c", "a.b", "e30.e30.e30", "W10.e30.c2ln", "\u00e7.\u00e7.\u00e7"]
)
def test_a_bearer_that_isnt_a_jwt_is_refused_and_no_keys_are_fetched_for_it(pocket_id, token):
    _refused(token)
    assert pocket_id.asked == []


def test_a_refusal_says_nothing_of_the_token(pocket_id):
    key_id = "a-key-nobody-has"
    pocket_id.add_key(key_id, "RS256")
    token = pocket_id.token(key_id)
    del pocket_id.keys[key_id]

    error = _refused(token)

    assert str(error) == "OAuth token refused: the issuer has no such key"
    assert not any(part in str(error) for part in (*token.split("."), key_id))


# --- verify_token: the keys -------------------------------------------------------------------------------------------


def test_the_keys_are_fetched_from_the_issuers_own_address_unless_another_is_set(app, pocket_id):
    verify_token(pocket_id.token(), AUDIENCE)
    assert pocket_id.asked == ["/.well-known/jwks.json"]

    app.config["OAUTH_JWKS_URL"] = f"{pocket_id.url}/somewhere/else.json"
    verify_token(pocket_id.token(), AUDIENCE)
    assert pocket_id.asked == ["/.well-known/jwks.json", "/somewhere/else.json"]


def test_the_keys_are_kept_for_an_hour(pocket_id, clock):
    for _ in range(3):
        verify_token(pocket_id.token(), AUDIENCE)
    clock[0] += oauth.JWKS_LIFESPAN_S
    verify_token(pocket_id.token(), AUDIENCE)
    assert len(pocket_id.asked) == 1

    clock[0] += 1
    verify_token(pocket_id.token(), AUDIENCE)
    assert len(pocket_id.asked) == 2


def test_a_token_signed_with_a_new_key_has_the_keys_fetched_again(pocket_id, clock):
    verify_token(pocket_id.token(), AUDIENCE)
    pocket_id.add_key("key-2", "ES256")
    clock[0] += oauth.JWKS_REFETCH_S

    assert verify_token(pocket_id.token("key-2"), AUDIENCE) == OAuthPrincipal(CLIENT_ID)
    assert len(pocket_id.asked) == 2
    # And the key from before is still good, without another fetch.
    assert verify_token(pocket_id.token(), AUDIENCE) == OAuthPrincipal(CLIENT_ID)
    assert len(pocket_id.asked) == 2


def test_the_keys_arent_fetched_again_for_every_token_that_names_one_pocket_id_lacks(pocket_id, clock):
    """Or anyone could have the broker ask Pocket ID once a request, by sending tokens nobody signed."""
    verify_token(pocket_id.token(), AUDIENCE)
    pocket_id.add_key("key-2", "ES256")
    stranger = pocket_id.token("key-2")
    del pocket_id.keys["key-2"]

    clock[0] += oauth.JWKS_REFETCH_S - 1
    assert str(_refused(stranger)) == "OAuth token refused: the issuer has no such key"
    assert len(pocket_id.asked) == 1

    clock[0] += 1
    for _ in range(3):
        _refused(stranger)
    assert len(pocket_id.asked) == 2


def test_a_key_pocket_id_has_dropped_checks_nothing_once_the_keys_are_fetched_again(pocket_id, clock):
    pocket_id.add_key("key-2", "ES256")
    token = pocket_id.token("key-2")
    assert verify_token(token, AUDIENCE) == OAuthPrincipal(CLIENT_ID)

    del pocket_id.keys["key-2"]
    clock[0] += oauth.JWKS_LIFESPAN_S + 1

    _refused(token)


def test_the_threads_share_the_keys_and_fetch_them_once(app, pocket_id):
    threads = 32
    token = pocket_id.token()
    pocket_id.delay_s = 0.05
    together = threading.Barrier(threads)

    def check(_):
        with app.app_context():
            together.wait()
            return verify_token(token, AUDIENCE)

    with ThreadPoolExecutor(threads) as pool:
        principals = list(pool.map(check, range(threads)))

    assert principals == [OAuthPrincipal(CLIENT_ID)] * threads
    assert len(pocket_id.asked) == 1


def test_an_app_has_one_set_of_keys_for_each_address(app, pocket_id):
    first = oauth._keys(f"{pocket_id.url}/one.json")

    assert oauth._keys(f"{pocket_id.url}/one.json") is first
    assert oauth._keys(f"{pocket_id.url}/two.json") is not first
    with Flask("another").app_context():
        assert oauth._keys(f"{pocket_id.url}/one.json") is not first


# --- verify_token: when the keys can't be fetched ---------------------------------------------------------------------


def _unavailable(token: str) -> OAuthUnavailableError:
    with pytest.raises(OAuthUnavailableError) as failure:
        verify_token(token, AUDIENCE)
    assert token not in str(failure.value)
    assert _stands_alone(failure.value)
    return failure.value


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        ((500, {}, b"down"), "PyJWKClientConnectionError"),
        ((404, {}, b""), "PyJWKClientConnectionError"),
        ((200, {"Content-Type": "text/html"}, b"<html>Sign in</html>"), "JSONDecodeError"),
        ((200, {"Content-Type": "application/json"}, b"[]"), "PyJWKClientError"),
        ((200, {"Content-Type": "application/json"}, b'{"keys": []}'), "PyJWKSetError"),
        ((200, {"Content-Type": "application/json"}, b'{"keys": [{"kty": "nonsense"}]}'), "PyJWKSetError"),
    ],
)
def test_a_good_token_is_neither_taken_nor_refused_while_the_keys_cant_be_fetched(pocket_id, caplog, answer, error):
    pocket_id.answer = lambda _path: answer
    token = pocket_id.token()

    with caplog.at_level(logging.WARNING, logger="broker.oauth"):
        failure = _unavailable(token)

    assert str(failure) == f"OAuth keys: couldn't be fetched ({error})"
    assert [record.getMessage() for record in caplog.records] == [f"Couldn't fetch the OAuth issuer's keys: {error}"]


def test_nothing_listening_at_the_keys_address_is_the_same(app, pocket_id):
    app.config["OAUTH_JWKS_URL"] = "http://127.0.0.1:1/jwks.json"

    assert str(_unavailable(pocket_id.token())) == "OAuth keys: couldn't be fetched (PyJWKClientConnectionError)"


def test_a_redirect_from_the_keys_address_isnt_followed(pocket_id):
    pocket_id.answer = lambda path: None if path == "/moved" else (302, {"Location": f"{pocket_id.url}/moved"}, b"")

    _unavailable(pocket_id.token())

    assert pocket_id.asked == ["/.well-known/jwks.json"]


def test_a_failed_fetch_isnt_tried_again_for_a_while_and_no_token_waits_on_it(pocket_id, clock):
    pocket_id.answer = lambda _path: (503, {}, b"")
    token = pocket_id.token()

    _unavailable(token)
    clock[0] += oauth.JWKS_RETRY_S - 1
    assert str(_unavailable(token)) == "OAuth keys: not fetched again so soon after failing"
    assert len(pocket_id.asked) == 1

    clock[0] += 1
    _unavailable(token)
    assert len(pocket_id.asked) == 2

    pocket_id.answer = None
    clock[0] += oauth.JWKS_RETRY_S
    assert verify_token(token, AUDIENCE) == OAuthPrincipal(CLIENT_ID)
    assert len(pocket_id.asked) == 3


def test_keys_still_in_date_go_on_being_used_while_pocket_id_is_down(pocket_id, clock):
    token = pocket_id.token()
    verify_token(token, AUDIENCE)
    pocket_id.add_key("key-2", "ES256")
    pocket_id.answer = lambda _path: (503, {}, b"")
    clock[0] += oauth.JWKS_REFETCH_S

    # A token signed with a key that isn't among them may be good: nothing is known of it.
    _unavailable(pocket_id.token("key-2"))
    assert verify_token(token, AUDIENCE) == OAuthPrincipal(CLIENT_ID)

    clock[0] += oauth.JWKS_LIFESPAN_S
    _unavailable(token)


# --- verify_token: without its settings -------------------------------------------------------------------------------


def test_without_an_issuer_no_token_is_taken_and_nothing_is_fetched(app, pocket_id):
    token = pocket_id.token()
    app.config["OAUTH_ISSUER"] = ""

    for bearer in (token, "not-a-token"):
        with pytest.raises(OAuthNotConfiguredError, match="OAUTH_ISSUER isn't set"):
            verify_token(bearer, AUDIENCE)
    assert pocket_id.asked == []


def test_without_an_audience_no_token_is_taken_for_that_api(pocket_id):
    with pytest.raises(OAuthNotConfiguredError, match="no audience"):
        verify_token(pocket_id.token(aud=""), "")
    assert pocket_id.asked == []


@pytest.mark.parametrize("url", ["file:///etc/hostname", "ftp://id.example.com/jwks.json", "id.example.com/jwks.json"])
def test_keys_are_fetched_over_http_only(app, pocket_id, url):
    app.config["OAUTH_JWKS_URL"] = url

    with pytest.raises(OAuthNotConfiguredError, match="OAUTH_JWKS_URL isn't an http"):
        verify_token(pocket_id.token(), AUDIENCE)


def test_the_three_kinds_of_failure_are_all_oauth_errors():
    assert issubclass(OAuthNotConfiguredError, OAuthError)
    assert issubclass(OAuthUnavailableError, OAuthError)
    assert not issubclass(OAuthNotConfiguredError, OAuthUnavailableError)
    assert not issubclass(OAuthUnavailableError, OAuthNotConfiguredError)


# --- OAuthTokenFetcher ------------------------------------------------------------------------------------------------

TOKEN_URL = "https://id.example.com/api/oidc/token"
INTERNAL_API = "https://internal.countdown.example"
SA_TOKEN = "not-a-real-serviceaccount-token"
ACCESS_TOKEN = "not-a-real-access-token"


@pytest.fixture
def sa_token_file(tmp_path):
    """Return the file the cluster keeps the pod's ServiceAccount token in, with one in it."""
    path = tmp_path / "pocket-id"
    path.write_text(f"{SA_TOKEN}\n")
    return path


def _fetcher(sa_token_file: Path, audience: str = INTERNAL_API) -> OAuthTokenFetcher:
    return OAuthTokenFetcher(TOKEN_URL, "countdown-server", audience, str(sa_token_file))


def _pocket_id_answers(access_token: str = ACCESS_TOKEN, **answer) -> None:
    body = {"access_token": access_token, "token_type": "Bearer", "expires_in": 3600} | answer
    responses.post(TOKEN_URL, json={name: value for name, value in body.items() if value is not None})


def _form(index: int = -1) -> dict[str, str]:
    """Return the form of the request made at `index`."""
    body = responses.calls[index].request.body
    assert isinstance(body, str)
    return dict(parse_qsl(body))


def _no_token(fetcher: OAuthTokenFetcher) -> OAuthError:
    """Check the fetcher gives no token, in words with no token or address in them, and return the failure."""
    with pytest.raises(OAuthError) as failure:
        fetcher.get_token()
    assert not any(secret in str(failure.value) for secret in (SA_TOKEN, ACCESS_TOKEN, "id.example.com"))
    assert _stands_alone(failure.value)
    return failure.value


@responses.activate
def test_the_token_is_asked_for_with_the_pods_serviceaccount_token(sa_token_file):
    _pocket_id_answers()

    assert _fetcher(sa_token_file).get_token() == ACCESS_TOKEN

    asked = responses.calls[0].request
    assert asked.url == TOKEN_URL
    assert asked.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert "Authorization" not in asked.headers
    assert _form() == {
        "grant_type": "client_credentials",
        "client_id": "countdown-server",
        "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
        "client_assertion": SA_TOKEN,
        "resource": INTERNAL_API,
    }
    assert asked.req_kwargs["timeout"] == oauth.TOKEN_TIMEOUT_S  # ty: ignore[missing-attribute] -- responses adds it


@responses.activate
def test_without_an_audience_no_resource_is_asked_for(sa_token_file):
    _pocket_id_answers()

    _fetcher(sa_token_file, audience="").get_token()

    assert "resource" not in _form()


def test_the_serviceaccount_token_is_where_the_cluster_mounts_it_unless_told_otherwise():
    assert OAuthTokenFetcher(TOKEN_URL, "countdown-server")._sa_token_path == Path("/var/run/secrets/tokens/pocket-id")


@responses.activate
def test_the_token_is_kept_until_a_minute_before_it_expires(sa_token_file, clock):
    _pocket_id_answers()
    _pocket_id_answers("the-next-token")
    fetcher = _fetcher(sa_token_file)

    assert fetcher.get_token() == ACCESS_TOKEN
    clock[0] += 3600 - oauth.RENEW_EARLY_S - 1
    assert fetcher.get_token() == ACCESS_TOKEN
    assert len(responses.calls) == 1

    clock[0] += 1
    assert fetcher.get_token() == "the-next-token"
    assert fetcher.get_token() == "the-next-token"
    assert len(responses.calls) == 2


@responses.activate
def test_the_serviceaccount_token_is_read_again_for_each_exchange(sa_token_file, clock):
    """The kubelet replaces the file before the token in it expires."""
    _pocket_id_answers()
    fetcher = _fetcher(sa_token_file)

    fetcher.get_token()
    sa_token_file.write_text("the-kubelets-next-token\n")
    clock[0] += 3600
    fetcher.get_token()

    assert [_form(0)["client_assertion"], _form(1)["client_assertion"]] == [SA_TOKEN, "the-kubelets-next-token"]


@responses.activate
def test_invalidate_forgets_the_kept_token(sa_token_file):
    _pocket_id_answers()
    _pocket_id_answers("the-next-token")
    fetcher = _fetcher(sa_token_file)

    assert fetcher.get_token() == ACCESS_TOKEN
    fetcher.invalidate()

    assert fetcher.get_token() == "the-next-token"
    assert len(responses.calls) == 2


@responses.activate
@pytest.mark.parametrize("expires_in", [None, "3600", True, 0, -5, 59])
def test_a_token_that_doesnt_outlast_the_minute_isnt_kept(sa_token_file, expires_in):
    _pocket_id_answers(expires_in=expires_in)
    fetcher = _fetcher(sa_token_file)

    assert fetcher.get_token() == ACCESS_TOKEN
    assert fetcher.get_token() == ACCESS_TOKEN
    assert len(responses.calls) == 2


@responses.activate
def test_threads_that_share_a_fetcher_make_one_request_between_them(sa_token_file):
    threads = 16
    _pocket_id_answers()
    fetcher = _fetcher(sa_token_file)
    together = threading.Barrier(threads)

    def get(_):
        together.wait()
        return fetcher.get_token()

    with ThreadPoolExecutor(threads) as pool:
        tokens = list(pool.map(get, range(threads)))

    assert tokens == [ACCESS_TOKEN] * threads
    assert len(responses.calls) == 1


@responses.activate
@pytest.mark.parametrize(
    ("contents", "failure"),
    [
        (None, "OAuth token: couldn't read the ServiceAccount token (FileNotFoundError)"),
        (b"", "OAuth token: the ServiceAccount token is empty"),
        (b" \n", "OAuth token: the ServiceAccount token is empty"),
        (b"\xff\xfe\x00", "OAuth token: couldn't read the ServiceAccount token (UnicodeDecodeError)"),
    ],
)
def test_without_a_serviceaccount_token_nothing_is_sent(sa_token_file, contents, failure):
    _pocket_id_answers()
    if contents is None:
        sa_token_file.unlink()
    else:
        sa_token_file.write_bytes(contents)

    assert str(_no_token(_fetcher(sa_token_file))) == failure
    assert len(responses.calls) == 0


@responses.activate
@pytest.mark.parametrize("status", [400, 401, 403, 404, 500, 503])
def test_an_answer_other_than_200_is_no_token_and_what_it_said_goes_nowhere(sa_token_file, status):
    said = {"error": "invalid_client", "error_description": f"{SA_TOKEN} isn't this client's", "access_token": "no"}
    responses.post(TOKEN_URL, json=said, status=status)

    failure = _no_token(_fetcher(sa_token_file))

    assert str(failure) == f"OAuth token: Pocket ID answered {status}"
    assert type(failure) is OAuthError


@responses.activate
def test_a_redirect_isnt_followed(sa_token_file):
    """The ServiceAccount token would go wherever it led."""
    responses.post(TOKEN_URL, status=307, headers={"Location": "https://elsewhere.example/token"})
    responses.post("https://elsewhere.example/token", json={"access_token": ACCESS_TOKEN, "expires_in": 3600})

    assert str(_no_token(_fetcher(sa_token_file))) == "OAuth token: Pocket ID answered 307"
    assert [call.request.url for call in responses.calls] == [TOKEN_URL]


@responses.activate
@pytest.mark.parametrize(
    "error", [requests.ConnectionError(f"{TOKEN_URL} refused"), requests.Timeout(f"{TOKEN_URL} timed out")]
)
def test_a_request_that_fails_is_no_token(sa_token_file, error):
    responses.post(TOKEN_URL, body=error)

    assert str(_no_token(_fetcher(sa_token_file))) == f"OAuth token: the request failed ({type(error).__name__})"


@responses.activate
@pytest.mark.parametrize(
    "body",
    ["<html>Sign in</html>", "[]", "{}", '{"access_token": ""}', '{"access_token": 7}', '{"access_token": null}'],
)
def test_a_200_without_an_access_token_is_no_token(sa_token_file, body):
    responses.post(TOKEN_URL, body=body)

    assert str(_no_token(_fetcher(sa_token_file))) == "OAuth token: Pocket ID answered 200 without an access token"


@responses.activate
def test_a_failure_isnt_remembered(sa_token_file):
    responses.post(TOKEN_URL, status=503)
    _pocket_id_answers()
    fetcher = _fetcher(sa_token_file)

    _no_token(fetcher)

    assert fetcher.get_token() == ACCESS_TOKEN


@responses.activate
@pytest.mark.parametrize(("token_url", "client_id"), [("", "countdown-server"), (TOKEN_URL, ""), ("", "")])
def test_a_fetcher_with_nothing_to_ask_with_reads_and_sends_nothing(tmp_path, token_url, client_id):
    fetcher = OAuthTokenFetcher(token_url, client_id, INTERNAL_API, str(tmp_path / "no-such-file"))

    with pytest.raises(OAuthNotConfiguredError, match="no token endpoint or no client"):
        fetcher.get_token()
    assert len(responses.calls) == 0


# --- The settings (broker/config.py) ----------------------------------------------------------------------------------

SETTINGS = (
    "OAUTH_ISSUER",
    "OAUTH_JWKS_URL",
    "OAUTH_DEVICE_AUDIENCE",
    "OAUTH_INTERNAL_AUDIENCE",
    "OAUTH_PROVIDER_CLIENTS",
    "OAUTH_DEVI_CLIENT_ID",
    "ALLOW_LEGACY_AUTH",
    "OAUTH_TOKEN_URL",
    "OAUTH_CLIENT_ID",
    "OAUTH_SA_TOKEN_PATH",
    "OAUTH_AUDIENCE",
    "OAUTH_POCKET_ID_AUDIENCE",
)


@pytest.fixture
def settings(app, monkeypatch):
    """Return a function that loads the broker's settings from an environment with only the OAuth ones given.

    The app fixture has set what the broker can't start without.
    """
    for name in (*SETTINGS, "POCKET_ID_URL"):
        monkeypatch.delenv(name, raising=False)

    def _settings(**environment: str):
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        loaded = Flask(__name__)
        config.load(loaded)
        return loaded.config

    return _settings


def test_with_nothing_set_the_broker_takes_no_tokens_and_asks_for_none(settings):
    loaded = settings()

    assert {name: loaded[name] for name in SETTINGS} == {
        "OAUTH_ISSUER": "",
        "OAUTH_JWKS_URL": "",
        "OAUTH_DEVICE_AUDIENCE": "",
        "OAUTH_INTERNAL_AUDIENCE": "",
        "OAUTH_PROVIDER_CLIENTS": {},
        "OAUTH_DEVI_CLIENT_ID": "",
        "ALLOW_LEGACY_AUTH": True,
        "OAUTH_TOKEN_URL": "",
        "OAUTH_CLIENT_ID": "",
        "OAUTH_SA_TOKEN_PATH": "/var/run/secrets/tokens/pocket-id",
        "OAUTH_AUDIENCE": "",
        "OAUTH_POCKET_ID_AUDIENCE": "",
    }


def test_an_app_takes_no_tokens_until_an_issuer_is_set(app):
    with app.app_context(), pytest.raises(OAuthNotConfiguredError):
        verify_token("a.b.c", AUDIENCE)


def test_each_setting_is_read_as_it_is_set(settings):
    loaded = settings(
        OAUTH_ISSUER=" https://id.countdown.example/ ",
        OAUTH_JWKS_URL=" http://pocket-id:1411/.well-known/jwks.json ",
        OAUTH_DEVICE_AUDIENCE=" https://api.countdown.example ",
        OAUTH_INTERNAL_AUDIENCE=" https://internal.countdown.example ",
        OAUTH_PROVIDER_CLIENTS=' {"glow": "countdown-provider-glow", "bikes-map": "countdown-provider-bikes-map"} ',
        OAUTH_DEVI_CLIENT_ID=" devi ",
        ALLOW_LEGACY_AUTH=" false ",
        OAUTH_TOKEN_URL=" https://id.countdown.example/api/oidc/token ",
        OAUTH_CLIENT_ID=" countdown-server ",
        OAUTH_SA_TOKEN_PATH=" /var/run/secrets/tokens/another ",
        OAUTH_AUDIENCE=" https://internal.countdown.example ",
        OAUTH_POCKET_ID_AUDIENCE=" https://id.countdown.example/api ",
    )

    assert {name: loaded[name] for name in SETTINGS} == {
        "OAUTH_ISSUER": "https://id.countdown.example",
        "OAUTH_JWKS_URL": "http://pocket-id:1411/.well-known/jwks.json",
        "OAUTH_DEVICE_AUDIENCE": "https://api.countdown.example",
        "OAUTH_INTERNAL_AUDIENCE": "https://internal.countdown.example",
        "OAUTH_PROVIDER_CLIENTS": {"glow": "countdown-provider-glow", "bikes-map": "countdown-provider-bikes-map"},
        "OAUTH_DEVI_CLIENT_ID": "devi",
        "ALLOW_LEGACY_AUTH": False,
        "OAUTH_TOKEN_URL": "https://id.countdown.example/api/oidc/token",
        "OAUTH_CLIENT_ID": "countdown-server",
        "OAUTH_SA_TOKEN_PATH": "/var/run/secrets/tokens/another",
        "OAUTH_AUDIENCE": "https://internal.countdown.example",
        "OAUTH_POCKET_ID_AUDIENCE": "https://id.countdown.example/api",
    }


def test_the_brokers_own_token_is_for_the_api_of_the_pocket_id_it_calls_unless_another_is_set(settings):
    assert settings(POCKET_ID_URL="https://id.countdown.example/")["OAUTH_POCKET_ID_AUDIENCE"] == (
        "https://id.countdown.example/api"
    )
    assert settings(OAUTH_POCKET_ID_AUDIENCE="https://another.example/api")["OAUTH_POCKET_ID_AUDIENCE"] == (
        "https://another.example/api"
    )


@pytest.mark.parametrize(
    ("value", "allowed"),
    [
        ("", True),
        ("true", True),
        ("True", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("FALSE", False),
        ("0", False),
        ("no", False),
    ],
)
def test_the_secrets_from_before_work_unless_they_are_turned_off(settings, value, allowed):
    assert settings(ALLOW_LEGACY_AUTH=value)["ALLOW_LEGACY_AUTH"] is allowed


@pytest.mark.parametrize("value", ["flase", "off", "2", "true false"])
def test_a_switch_that_says_neither_stops_the_broker_starting(settings, value):
    """A misspelt false would otherwise leave the old secrets working, unnoticed."""
    with pytest.raises(ValueError, match="ALLOW_LEGACY_AUTH must be true or false"):
        settings(ALLOW_LEGACY_AUTH=value)


@pytest.mark.parametrize(
    ("value", "wrong"),
    [
        ('{"glow": "countdown-provider-glow"', "isn't JSON"),
        ("glow=countdown-provider-glow", "isn't JSON"),
        ('["countdown-provider-glow"]', "isn't a JSON object"),
        ('"countdown-provider-glow"', "isn't a JSON object"),
        ("null", "isn't a JSON object"),
        ('{"glow": null}', "empty or not a string"),
        ('{"glow": 7}', "empty or not a string"),
        ('{"glow": ["countdown-provider-glow"]}', "empty or not a string"),
        ('{"glow": {"client": "countdown-provider-glow"}}', "empty or not a string"),
        ('{"glow": ""}', "empty or not a string"),
        ('{"": "countdown-provider-glow"}', "empty or not a string"),
    ],
)
def test_provider_clients_that_arent_a_json_object_of_strings_stop_the_broker_starting(settings, value, wrong):
    with pytest.raises(ValueError, match="OAUTH_PROVIDER_CLIENTS") as failure:
        settings(OAUTH_PROVIDER_CLIENTS=value)

    assert wrong in str(failure.value)
    assert 'like {"glow": "countdown-provider-glow"}' in str(failure.value)
    assert failure.value.__cause__ is None


def test_the_broker_itself_doesnt_start_with_provider_clients_it_cant_read(settings, monkeypatch):
    monkeypatch.setenv("OAUTH_PROVIDER_CLIENTS", "glow:countdown-provider-glow")

    with pytest.raises(ValueError, match="OAUTH_PROVIDER_CLIENTS isn't JSON"):
        create_app()
