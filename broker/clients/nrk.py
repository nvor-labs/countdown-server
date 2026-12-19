"""NRK (radio.nrk.no): an owner's NRK session, and the psapi calls a touchscreen's Podcasts tab makes with it.

NRK has no sign-in for other apps, and its own (innlogging.nrk.no) asks a Cloudflare Turnstile check that only its own
page can pass, so the server never signs in with an email and password. What it takes is radio.nrk.no's own session:
the cookies a browser signed in to radio.nrk.no sends its token refresh (/_auth/web/session/token/refresh): the
session is `nrk-auth-v2`, which NRK scopes to /_auth/web, so a page's own requests don't carry it. renew() swaps them
for an access token at that refresh, as radio.nrk.no's pages do, and keeps them as NRK last set them (it sets a new
`nrk-auth-v2` each time). What's kept is a Session: the cookies, the token, its expiry and NRK's id for the person
(`sub`).

The psapi (psapi.nrk.no) calls: playback manifests and search need no login; the owner's listening progress
(radio/userdata/<sub>/...) takes the token as a bearer.

Nothing here logs, and no error's message holds the cookie, token or anything NRK said: only which step failed and its
status.
"""

import json
import time
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import requests

LOGIN_BASE = "https://radio.nrk.no"
# Where radio.nrk.no's pages swap the session's cookies for a token. Its CSRF check is only that this header is sent.
REFRESH_PATH = "/_auth/web/session/token/refresh"
REFRESH_HEADERS = {"X-Auth-CSRF": "1"}
PSAPI_BASE = "https://psapi.nrk.no"
# radio.nrk.no's session is a browser's: it's asked as one.
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
# The psapi version radio.nrk.no asks for.
PSAPI_ACCEPT = "application/json;api-version=3.5"
TIMEOUT = 15


class NrkError(Exception):
    """NRK couldn't be asked, or answered something unexpected. The message never holds anything personal."""


class SessionRefusedError(NrkError):
    """NRK refused the session or its token: the person is signed out, and has to sign in again."""


class NotFoundError(NrkError):
    """NRK has no such thing (a 404)."""


@dataclass(frozen=True)
class Session:
    """An NRK session: radio.nrk.no's cookies (a `Cookie` header), an access token, when it expires and the sub."""

    cookie: str
    access_token: str
    expires_at: float
    user_id: str


def _http() -> requests.Session:
    http = requests.Session()
    http.headers["User-Agent"] = USER_AGENT
    return http


def _send(http: requests.Session, method: str, url: str, step: str, **kwargs: Any) -> requests.Response:  # noqa: ANN401 -- requests' own keywords
    try:
        return http.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as error:
        # The error's type only: its text can quote the request.
        msg = f"Couldn't reach NRK for {step} ({type(error).__name__})"
        raise NrkError(msg) from None


def _check(response: requests.Response, step: str) -> requests.Response:
    """Return a 2xx `response`; raise the error its status means otherwise."""
    if response.status_code in {HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN}:
        msg = f"NRK refused {step} ({response.status_code})"
        raise SessionRefusedError(msg)
    if response.status_code == HTTPStatus.NOT_FOUND:
        msg = f"NRK has nothing for {step}"
        raise NotFoundError(msg)
    if not 200 <= response.status_code < 300:  # noqa: PLR2004 -- the 2xx range
        msg = f"NRK answered {step} with {response.status_code}"
        raise NrkError(msg)
    return response


def _json(response: requests.Response, step: str) -> Any:  # noqa: ANN401 -- NRK's JSON
    try:
        return response.json()
    except ValueError:
        msg = f"NRK's answer to {step} wasn't JSON"
        raise NrkError(msg) from None


def parse_cookies(header: str) -> dict[str, str]:
    """Return the cookies in a `Cookie` header (`a=1; b=2`, with or without the `Cookie:` name), by name.

    Of two with one name the first is kept, as a browser lists the one with the longer, more specific path first.
    """
    header = header.strip()
    name, sep, rest = header.partition(":")
    if sep and name.strip().lower() == "cookie":
        header = rest
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        name, sep, value = part.partition("=")
        if sep and name.strip() and value.strip():
            cookies.setdefault(name.strip(), value.strip())
    return cookies


def read_pasted_cookies(text: str) -> dict[str, str]:
    """Return the radio.nrk.no cookies in `text`, by name, whatever shape a browser or an extension gave them in.

    Takes a `Cookie` header, a JSON export (a list of {name, value, domain}, or {"cookies": [...]}, or {name: value}),
    a Netscape cookies.txt, or rows copied from a browser's cookie table (name, value, domain, ...: tab-separated).
    Cookies for another site (innlogging.nrk.no, say) or another path (radio.nrk.no's old /auth) are left out, since
    the token refresh is never sent them, and of two with one name the one with the longer path is kept, as the
    browser would send first.
    """
    text = text.strip()
    if text[:1] in {"[", "{"}:
        try:
            return _json_cookies(json.loads(text))
        except ValueError:
            return {}
    if "\t" in text:
        return _table_cookies(text)
    return parse_cookies(text)


def _for_radio(domain: object) -> bool:
    """Whether a browser sends radio.nrk.no a cookie set for `domain` (no domain: assume so)."""
    if not isinstance(domain, str) or not domain.strip():
        return True
    host = domain.strip().lstrip(".").lower()
    return host in {"radio.nrk.no", "nrk.no"}


def _path_length(path: object) -> int | None:
    """Return how specific a cookie's `path` is if a browser sends it to the token refresh, None if it doesn't.

    No path: assumed sent, as the least specific.
    """
    if not isinstance(path, str) or not path.strip():
        return 0
    path = path.strip()
    sent = path == REFRESH_PATH or REFRESH_PATH.startswith(path if path.endswith("/") else f"{path}/")
    return len(path) if sent else None


class _Jar:
    """Cookies by name, keeping of two with one name the one with the longer path."""

    def __init__(self) -> None:
        self.cookies: dict[str, str] = {}
        self._lengths: dict[str, int] = {}

    def add(self, name: object, value: object, domain: object = "", path: object = "") -> None:
        length = _path_length(path)
        if not (isinstance(name, str) and name and isinstance(value, str) and value and _for_radio(domain)):
            return
        if length is None or length < self._lengths.get(name, -1):
            return
        self.cookies[name] = value
        self._lengths[name] = length


def _json_cookies(data: object) -> dict[str, str]:
    if isinstance(data, dict) and isinstance(data.get("cookies"), list):
        data = data["cookies"]
    if isinstance(data, dict):
        return {k: v for k, v in data.items() if isinstance(k, str) and k and isinstance(v, str) and v}
    jar = _Jar()
    for item in data if isinstance(data, list) else []:
        if isinstance(item, dict):
            jar.add(item.get("name"), item.get("value"), item.get("domain"), item.get("path"))
    return jar.cookies


NETSCAPE_FIELDS = 7


def _table_cookies(text: str) -> dict[str, str]:
    jar = _Jar()
    for line in text.splitlines():
        cells = [cell.strip() for cell in line.split("\t")]
        if not line.strip() or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        if len(cells) == NETSCAPE_FIELDS and cells[1].upper() in {"TRUE", "FALSE"}:
            # Netscape: domain, subdomains, path, secure, expiry, name, value.
            domain, path, name, value = cells[0].removeprefix("#HttpOnly_"), cells[2], cells[5], cells[6]
        elif len(cells) >= 2:  # noqa: PLR2004 -- a name and a value
            # A cookie table's rows: name, value, then the domain and the path if copied.
            name, value, *rest = cells
            domain, path = [*rest, "", ""][:2]
        else:
            continue
        if name.lower() != "name":
            jar.add(name, value, domain, path)
    return jar.cookies


def cookie_header(cookies: dict[str, str]) -> str:
    """Return `cookies` as a `Cookie` header's value."""
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


def renew(cookie: str) -> Session:
    """Swap radio.nrk.no's cookies (a `Cookie` header) for a new access token, as radio.nrk.no does before it expires.

    The Session has the cookies as NRK last set them. Raises SessionRefusedError when NRK refuses the session (signed
    out, or no cookies), and NrkError when it can't be asked or answers something unexpected.
    """
    cookies = parse_cookies(cookie)
    if not cookies:
        msg = "No NRK cookies"
        raise SessionRefusedError(msg)
    step = "the token"
    headers = {"Cookie": cookie_header(cookies), **REFRESH_HEADERS}
    response = _check(_send(_http(), "POST", f"{LOGIN_BASE}{REFRESH_PATH}", step, headers=headers), step)
    # What NRK sets (a new nrk-auth-v2 each time) kept over what was pasted.
    cookies.update({c.name: c.value for c in response.cookies if c.value})
    answer = _json(response, step)
    if not isinstance(answer, dict) or answer.get("authState") != "loggedIn":
        msg = "NRK's session isn't signed in"
        raise SessionRefusedError(msg)
    user = answer.get("userInfo")
    token = answer.get("accessToken")
    user_id = user.get("sub") if isinstance(user, dict) else None
    expires_in = answer.get("expiresIn")
    expiry = None
    if isinstance(expires_in, int | float) and not isinstance(expires_in, bool) and expires_in > 0:
        expiry = time.time() + expires_in
    if not (isinstance(token, str) and token and isinstance(user_id, str) and user_id and expiry):
        msg = "NRK's token answer is missing a part"
        raise NrkError(msg)
    return Session(cookie=cookie_header(cookies), access_token=token, expires_at=float(expiry), user_id=user_id)


# The psapi.


def _psapi(  # noqa: PLR0913 -- the request's parts
    method: str,
    path: str,
    step: str,
    *,
    token: str | None = None,
    params: dict[str, Any] | None = None,
    json: Any = None,  # noqa: ANN401 -- a JSON body
) -> requests.Response:
    headers = {"Accept": PSAPI_ACCEPT, "User-Agent": USER_AGENT}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.request(
            method, f"{PSAPI_BASE}{path}", params=params, json=json, headers=headers, timeout=TIMEOUT
        )
    except requests.RequestException as error:
        msg = f"Couldn't reach NRK for {step} ({type(error).__name__})"
        raise NrkError(msg) from None
    return _check(response, step)


def _segment(value: str) -> str:
    """Return a path segment, escaped: ids come from NRK and the device, and never make a path of their own."""
    return quote(value, safe="")


def _progress_path(user_id: str, podcast_id: str, episode_id: str) -> str:
    # NRK's id for it is "<show>|<episode>", the bar escaped.
    return f"/radio/userdata/{_segment(user_id)}/progress/podcastepisode/{_segment(f'{podcast_id}|{episode_id}')}"


def episode_progress(token: str, user_id: str, podcast_id: str, episode_id: str) -> Any:  # noqa: ANN401 -- NRK's JSON
    """Return the person's progress on one episode as NRK answers it; None when they haven't started it (a 404)."""
    try:
        response = _psapi("GET", _progress_path(user_id, podcast_id, episode_id), "the progress", token=token)
    except NotFoundError:
        return None
    if response.status_code == HTTPStatus.NO_CONTENT or not response.content:
        return None
    return _json(response, "the progress")


def put_progress(token: str, user_id: str, podcast_id: str, episode_id: str, position: str) -> None:
    """Save where the person is in an episode (an ISO 8601 duration, PT57M7S), as radio.nrk.no does while it plays."""
    body = {"position": position, "startPlaybackPosition": position}
    _psapi("PUT", _progress_path(user_id, podcast_id, episode_id), "the progress", token=token, json=body)


def manifest(episode_id: str) -> dict[str, Any]:
    """Return an episode's playback manifest (playback/manifest/podcast/<id>). NotFoundError for none."""
    answer = _json(_psapi("GET", f"/playback/manifest/podcast/{_segment(episode_id)}", "the manifest"), "the manifest")
    return answer if isinstance(answer, dict) else {}


def search(query: str) -> dict[str, Any]:
    """Return NRK's search for `query`, podcasts only, as radio.nrk.no's search answers it."""
    params = {"q": query, "type": "podcast", "take": 20, "skip": 0, "page": 1}
    answer = _json(_psapi("GET", "/radio/search/search", "the search", params=params), "the search")
    return answer if isinstance(answer, dict) else {}
