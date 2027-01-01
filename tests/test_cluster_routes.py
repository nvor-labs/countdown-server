"""The broker's routes against what serves them: the cluster's Ingresses, middlewares and access rules.

Each test runs on dev's manifests and on production's, as Kustomize builds them (tests/cluster.py), and asks where
Traefik would send a request, as its Ingress provider decides that: each path of an Ingress is a router, with the rule
`Host("<host>") && PathPrefix("<path>")` (`Path` for an Exact one), and of those that match, the one of the highest
priority gets it, which is the length of its rule unless the Ingress says otherwise.
"""

import importlib.resources
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import pytest
import yaml

from broker import config, cors
from broker.internal_auth import INTERNAL_PORT
from scripts.cluster_manifests import find, pod_of, read
from tests import cluster

ROOT = Path(__file__).resolve().parent.parent
# Each environment's folder in the cluster's repository, its Traefik's, and the Application that sets its Traefik up.
FOLDERS = {
    "dev": ("countdown", "traefik", "apps/traefik.yaml"),
    "prod": ("prod/countdown", "prod/traefik", "apps/prod/traefik.yaml"),
}
SERVER = ("countdown-server", 5000)
LOGIN_HEADERS = {"Remote-User", "Remote-Name", "Remote-Email", "Remote-Groups", "Remote-Sub"}
ROUTER = "traefik.ingress.kubernetes.io/router."
# What the screens' API serves beside the device routes: a screen registers before it has a secret, an <img> can't send
# one, and the health check says nothing.
SCREENS_WITHOUT_A_SECRET = {
    "/api/devices/register",
    "/api/backgrounds/<digest>",
    "/api/status/health",
}
# What Devi, the admin's phone app, calls there with a token of its own.
DEVIS = {"/api/admin/devices/<device_id>/update-channel"}
# What it reads of production's logs and metrics, with such a token too.
DEVIS_QUERIES = {"/devi/select/logsql/query", "/devi/api/v1/query", "/devi/api/v1/query_range"}
# The settings site's, without a login. /spotify/sign-in is where one of a touchscreen's people's phone signs them in to
# Spotify: the household has no accounts, and the code in the link is what lets them in.
PUBLIC = {"/about", "/spotify/sign-in", "/spotify/sign-in/callback", "/static/<path:filename>"}
# The routes as countdown-api's contract has them (vendor/countdown-api), which names some before the broker serves
# them: a screen's, each behind its secret, a token from Pocket ID for its own OAuth client, or either; and the
# providers', on the internal API.
CONTRACT = json.loads(importlib.resources.files("countdown_api").joinpath("store.json").read_text())
DEVICE_SCHEMES = {"deviceSecret", "deviceOAuth"}
# Where a screen gets its OAuth client, with its secret: without it no screen has a token to send.
OAUTH_CLIENT = "/api/devices/oauth-client"
# Other ways in than an Ingress, which is all these tests read: Traefik's own routes, and the Gateway API's.
OTHER_ROUTES = {"IngressRoute", "IngressRouteTCP", "IngressRouteUDP", "Gateway", "HTTPRoute", "GRPCRoute", "TCPRoute"}


@dataclass(frozen=True)
class Router:
    """One path of an Ingress, as Traefik has it."""

    host: str
    path: str
    is_exact: bool
    set_priority: int | None
    middlewares: tuple[str, ...]
    backend: tuple[str, int]

    @property
    def priority(self):
        matcher = "Path" if self.is_exact else "PathPrefix"
        return self.set_priority or len(f'Host("{self.host}") && {matcher}("{self.path}")')

    def matches(self, host, path):
        return host == self.host and (path == self.path if self.is_exact else path.startswith(self.path))


class Site:
    """One environment's manifests, and the names its settings give it (config/<environment>.env)."""

    def __init__(self, environment):
        folder, traefik, application = FOLDERS[environment]
        self.objects = cluster.built(folder)
        self.traefik = cluster.built(traefik)
        self.traefik_ports = read(application)[0]["spec"]["source"]["helm"]["valuesObject"]["ports"]
        lines = (ROOT / "config" / f"{environment}.env").read_text().splitlines()
        self.settings = dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))
        self.routers = [router for thing in self.objects if thing["kind"] == "Ingress" for router in _routers(thing)]

    def resolve(self, host, path):
        """Return the router that gets a request, or None where Traefik answers 404."""
        matching = sorted((r for r in self.routers if r.matches(host, path)), key=lambda r: r.priority, reverse=True)
        assert len(matching) < 2 or matching[0].priority > matching[1].priority, f"{host}{path} could go either way"
        return matching[0] if matching else None

    def middleware(self, name):
        return find(self.objects, "Middleware", name)["spec"]

    def redirect(self, host, path):
        """Return where a request is sent on to, or None if it isn't."""
        router = self.resolve(host, path)
        for name in router.middlewares if router else ():
            if rule := self.middleware(name).get("redirectRegex"):
                return re.sub(rule["regex"], rule["replacement"], f"https://{host}{path}")
        return None

    def reaches_the_server(self, host, path):
        router = self.resolve(host, path)
        return router is not None and router.backend[0] == SERVER[0] and self.redirect(host, path) is None

    def apps(self):
        """Return the groups Tinyauth lets in at each address."""
        container = pod_of(find(self.objects, "Deployment", "tinyauth"))["containers"][0]
        values = {variable["name"]: variable["value"] for variable in container["env"]}
        names = [m[1] for name in values if (m := re.fullmatch(r"TINYAUTH_APPS_(\w+)_CONFIG_DOMAIN", name))]
        return {
            values[f"TINYAUTH_APPS_{name}_CONFIG_DOMAIN"]: values.get(f"TINYAUTH_APPS_{name}_OAUTH_GROUPS")
            for name in names
        }

    def caddyfile(self):
        """Return the handles of the web server that serves the phone wizards, by what each matches."""
        volumes = pod_of(find(self.objects, "Deployment", "wizard"))["volumes"]
        [name] = [volume["configMap"]["name"] for volume in volumes if "configMap" in volume]
        text = find(self.objects, "ConfigMap", name)["data"]["Caddyfile"]
        return dict(re.findall(r"^\thandle ?(\S*) \{\n(.*?)^\t\}", text, flags=re.MULTILINE | re.DOTALL))


def _routers(ingress):
    annotations = ingress["metadata"].get("annotations", {})
    unknown = {name for name in annotations if name.startswith(ROUTER)} - {f"{ROUTER}priority", f"{ROUTER}middlewares"}
    assert not unknown, f"{ingress['metadata']['name']} has {unknown}, which these tests don't know"
    # `<namespace>-<name>@kubernetescrd` each, all of them countdown's own so far: another's keeps its full name, which
    # `middleware` then doesn't find.
    names = [name.strip() for name in annotations.get(f"{ROUTER}middlewares", "").split(",") if name.strip()]
    for rule in ingress["spec"]["rules"]:
        for path in rule["http"]["paths"]:
            service = path["backend"]["service"]
            yield Router(
                host=rule["host"],
                path=path["path"],
                is_exact=path["pathType"] == "Exact",
                set_priority=int(annotations.get(f"{ROUTER}priority", 0)) or None,
                middlewares=tuple(name.removeprefix("countdown-").removesuffix("@kubernetescrd") for name in names),
                backend=(service["name"], service["port"]["number"]),
            )


@pytest.fixture(params=FOLDERS)
def site(request):
    return Site(request.param)


@pytest.fixture
def routes(app):
    """Return a path of each of the broker's routes, by its rule."""
    return {rule.rule: re.sub(r"<[^>]+>", "x", rule.rule) for rule in app.url_map.iter_rules()}


def _device_routes(app):
    return {
        rule.rule
        for rule in app.url_map.iter_rules()
        if getattr(app.view_functions[rule.endpoint], "device_auth", False)
    }


def _a_path_of(route):
    """Return a path of one of the contract's routes, whose parameters are in braces."""
    return re.sub(r"\{[^}]+\}", "x", route)


def _the_contracts_device_paths():
    """Return a path of each route the contract puts behind one of a device's schemes, or both."""
    return {
        _a_path_of(route)
        for route, item in CONTRACT["paths"].items()
        for operation in item.values()
        if isinstance(operation, dict)
        and DEVICE_SCHEMES & {name for requirement in operation.get("security", []) for name in requirement}
    }


def test_every_device_route_is_on_the_screens_api_and_nothing_else_is(site, app, routes):
    """A device can't sign in: behind the login it gets a page instead of JSON. And no page belongs on its address."""
    device_routes = _device_routes(app)
    assert device_routes

    for host in (site.settings["API_HOST"], site.settings["LEGACY_HOST"]):
        served = {rule for rule, path in routes.items() if site.reaches_the_server(host, path)}

        assert device_routes - served == set(), "add these to the cluster's countdown/ingress.yaml"
        assert served == device_routes | SCREENS_WITHOUT_A_SECRET | (
            DEVIS if host == site.settings["API_HOST"] else set()
        )
        assert not [rule for rule in served if "login" in site.resolve(host, routes[rule]).middlewares]


def test_every_device_route_of_the_contract_reaches_the_broker_on_the_screens_api_without_the_login(site):
    """Whether the broker serves the route yet or not: the cluster has to route it before a screen can call it.

    A screen has a secret or a token and no login, so behind the login it would get a page to sign in on. The route
    that makes a screen its OAuth client is among them, and the first a screen needs for a token.
    """
    paths = _the_contracts_device_paths()
    assert OAUTH_CLIENT in paths
    assert len(paths) > 1

    for host in (site.settings["API_HOST"], site.settings["LEGACY_HOST"]):
        unreached = sorted(path for path in paths if not site.reaches_the_server(host, path))
        assert unreached == [], f"add these to the cluster's countdown/ingress.yaml, at {host}"
        for path in paths:
            router = site.resolve(host, path)
            assert router.backend == SERVER, path
            assert "login" not in router.middlewares, path


def test_the_api_name_answers_404_and_the_old_name_redirects_to_the_settings_site(site, app, routes):
    app_host, api_host = site.settings["APP_HOST"], site.settings["API_HOST"]
    served = _device_routes(app) | SCREENS_WITHOUT_A_SECRET
    others = [path for rule, path in routes.items() if rule not in served]
    devis = {routes[rule] for rule in DEVIS}

    for path in [*others, "/", "/anything"]:
        assert site.resolve(api_host, path) is None or path in devis, path
        assert site.redirect(site.settings["LEGACY_HOST"], path) == f"https://{app_host}{path}"


def test_only_about_the_touchscreens_people_pages_and_static_files_skip_the_login(site, routes):
    """So everything else needs it, pairing a screen (/pair and what is under it) and a new page among it."""
    host = site.settings["APP_HOST"]
    without_login = {rule for rule, path in routes.items() if "login" not in site.resolve(host, path).middlewares}

    assert {rule for rule in without_login if not rule.startswith("/internal/")} == PUBLIC
    assert all(site.reaches_the_server(host, path) for rule, path in routes.items() if not rule.startswith("/internal"))
    for path in ("/", "/pair", "/pair/add", "/pair/token", "/about/x", "/spotify/sign-in/x", "/a-new-page"):
        assert "login" in site.resolve(host, path).middlewares, path


def test_the_internal_api_is_reached_from_no_public_name(site, routes):
    """The settings site answers 404 before the login, so nobody signed in reaches it either."""
    served = [path for rule, path in routes.items() if rule.startswith("/internal/")]
    # And the contract's, which may name one the broker doesn't serve yet.
    named = [_a_path_of(route) for route in CONTRACT["internal"]["paths"]]
    assert served
    assert named
    internal = ["/internal", "/internal/", *served, *named]

    for host in {router.host for router in site.routers}:
        assert not [path for path in internal if site.reaches_the_server(host, path)], host
    for path in internal:
        assert site.resolve(site.settings["APP_HOST"], path).backend[0] == "wizard"
    # The wizards' web server, which has nothing but them.
    handles = site.caddyfile()
    assert handles.keys() == {"/wizard/*", ""}
    assert handles[""].split() == ["respond", "404"]


def test_no_address_leads_to_the_servers_internal_port(site):
    ports = {router.backend[1] for router in site.routers if router.backend[0] == SERVER[0]}

    assert ports == {SERVER[1]}
    assert int(INTERNAL_PORT) not in ports
    # Nor does any other Service's: every port of every address is one of the routers above.
    assert int(INTERNAL_PORT) not in {router.backend[1] for router in site.routers}


def test_an_ingress_is_the_only_way_in_to_the_server(site):
    """These tests read the Ingresses and nothing else, so no other kind of route may lead anywhere, nor the host."""
    others = {thing["kind"] for thing in site.objects} & OTHER_ROUTES
    assert not others, "these tests follow an Ingress and nothing else: teach them this kind before the cluster has it"

    # The Service is the cluster's own, with no port on the host...
    service = find(site.objects, "Service", SERVER[0])["spec"]
    assert service.get("type", "ClusterIP") == "ClusterIP"
    assert not service.get("externalIPs")
    assert {port["port"] for port in service["ports"]} == {SERVER[1], int(INTERNAL_PORT)}
    assert not [port for port in service["ports"] if "nodePort" in port]
    # ... and neither has the pod.
    pod = _server(site)
    assert not pod.get("hostNetwork")
    assert not [port for container in pod["containers"] for port in container.get("ports", []) if "hostPort" in port]


def test_the_login_sets_the_headers_the_broker_reads(site, app, monkeypatch):
    for name in ("AUTH_USER_HEADER", "AUTH_USERNAME_HEADER", "AUTH_EMAIL_HEADER", "AUTH_GROUPS_HEADER"):
        monkeypatch.delenv(name, raising=False)
    config.load(app)
    forward_auth = site.middleware("login")["forwardAuth"]

    assert set(forward_auth["authResponseHeaders"]) == LOGIN_HEADERS
    headers = {app.config[name] for name in ("USER_HEADER", "USERNAME_HEADER", "EMAIL_HEADER", "GROUPS_HEADER")}
    assert headers <= LOGIN_HEADERS
    server = next(c for c in _server(site)["containers"] if c["name"] == SERVER[0])
    assert not [variable["name"] for variable in server["env"] if variable["name"].startswith("AUTH_")]


def test_the_login_headers_are_stripped_from_every_request(site):
    """The broker takes whoever they name for the person signed in, so only the login may set them, on every address."""
    stripped = find(site.traefik, "Middleware", "no-login-headers")["spec"]["headers"]["customRequestHeaders"]
    assert {name for name, value in stripped.items() if value == ""} >= LOGIN_HEADERS

    # By the port every Ingress is served on, before the Ingress's own middlewares.
    port = site.traefik_ports["websecure"]
    assert port["asDefault"] is True
    assert "traefik-no-login-headers@kubernetescrd" in port["http"]["middlewares"]
    # Remote_User is the same header to WSGI.
    assert port["http"]["aliasHeadersStrategy"] == "delete"
    # The other one, if it's on, only sends people on to that.
    web = site.traefik_ports["web"]
    assert web.get("enabled") is False or web["http"]["redirections"]["entryPoint"]["to"] == "websecure"


def test_the_touchscreens_preflights_reach_the_broker(site, routes):
    """A touchscreen's browser asks with OPTIONS first, which the broker answers (broker/cors.py).

    An Ingress goes by the address alone, whatever the method, so all it takes is that nothing on the way answers CORS.
    """
    called = [path for path in routes.values() if path in cors.PATHS or path.startswith(cors.PATH_PREFIXES)]
    assert called

    for path in called:
        for name in site.resolve(site.settings["API_HOST"], path).middlewares:
            assert not [key for key in site.middleware(name).get("headers", {}) if key.startswith("accessControl")]


def test_frame_answers_close_the_connection(site):
    """Most are 304s without a Content-Length, and the ESP32 then reads until the connection closes."""
    for host in (site.settings["API_HOST"], site.settings["LEGACY_HOST"]):
        middlewares = [site.middleware(name) for name in site.resolve(host, "/api/frame").middlewares]
        assert {"headers": {"customResponseHeaders": {"Connection": "close"}}} in middlewares


def test_the_phone_wizards_are_served_from_their_volume_behind_the_login(site, routes):
    """/wizard/<tag>/ is the-max-mix's static site, which the broker unpacks and never serves itself."""
    page = "/wizard/v1.0.0/index.html"
    router = site.resolve(site.settings["APP_HOST"], page)

    assert router.backend[0] == "wizard"
    assert router.middlewares == ("login",)
    assert not [rule for rule in routes if rule.startswith("/wizard")]
    assert {r.host for r in site.routers if r.backend[0] == "wizard"} == {site.settings["APP_HOST"]}
    handle = [line.strip() for line in site.caddyfile()["/wizard/*"].splitlines()]
    # /wizard/<tag>/... is /srv/wizard/<tag>/... . Only the hashed files are kept for good.
    assert "root * /srv" in handle
    assert "@assets path /wizard/*/assets/*" in handle
    assert handle.index("header Cache-Control no-cache") < handle.index(
        'header @assets Cache-Control "max-age=31536000, immutable"'
    )
    # A bundle still being unpacked is in a dot-name, which is never served.
    assert "hide .*" in handle


def _server(site):
    return pod_of(find(site.objects, "Deployment", SERVER[0]))


def _host_mounts(pod):
    """Return the mounts of the host's folders in a pod's containers, each with the folder it is of."""
    paths = {v["name"]: v["hostPath"]["path"] for v in pod.get("volumes", []) if "hostPath" in v}
    return [
        (str(PurePosixPath(paths[mount["name"]], mount.get("subPath", ""))), mount)
        for container in pod["containers"]
        for mount in container.get("volumeMounts", [])
        if mount["name"] in paths
    ]


def test_the_broker_alone_writes_the_wizards_volume(site, app, monkeypatch):
    monkeypatch.delenv("WIZARD_ROOT", raising=False)
    config.load(app)
    root = app.config["WIZARD_ROOT"]
    [folder] = [path for path, mount in _host_mounts(_server(site)) if mount["mountPath"] == root]

    mounts = {
        thing["metadata"]["name"]: [mount for path, mount in _host_mounts(pod_of(thing)) if path == folder]
        for thing in site.objects
        if "template" in thing.get("spec", {})
    }

    assert [mount["mountPath"] for mount in mounts["wizard"]] == ["/srv/wizard"]
    assert [mount["mountPath"] for mount in mounts[SERVER[0]]] == [root]
    writers = [name for name, found in mounts.items() if any(not mount.get("readOnly") for mount in found)]
    assert writers == [SERVER[0]]


def test_the_bare_domain_redirects_to_the_settings_site(site):
    """It and www. have nothing of their own; they send visitors on, keeping the path."""
    apex, app_host = site.settings["APEX_HOST"], site.settings["APP_HOST"]

    for host in (apex, f"www.{apex}"):
        for path in ("/", "/about", "/pair?code=1"):
            assert site.redirect(host, path) == f"https://{app_host}{path}"


def test_the_settings_site_is_for_the_countdown_group_and_the_viewers_for_admins(site):
    settings = site.settings
    viewers = [settings[f"{name}_HOST"] for name in ("DB_VIEWER", "REDIS_VIEWER") if settings[name] == "true"]

    apps = site.apps()

    assert apps[settings["APP_HOST"]] == "countdown"
    for host in (settings["LOGS_HOST"], settings["METRICS_HOST"], *viewers):
        assert apps[host] == "admins", host
        assert "login" in site.resolve(host, "/").middlewares, host


def test_a_viewer_that_is_off_has_no_address(site):
    for name in ("DB_VIEWER", "REDIS_VIEWER"):
        if site.settings[name] != "true":
            assert site.resolve(site.settings[f"{name}_HOST"], "/") is None


def test_only_ingest_skips_the_login_at_the_logs_and_metrics(site):
    """It takes a token instead (vmauth, by the cluster's config/ingest.yaml).

    The shared one only writes. Devi's own, from production's Pocket ID, only reads, and only production serves that.
    """
    hosts = (site.settings["LOGS_HOST"], site.settings["METRICS_HOST"])
    without_login = [r for r in site.routers if r.host in hosts and "login" not in r.middlewares]
    is_production = site.settings["ID_HOST"] == "id.countdown.run"

    assert {router.backend[0] for router in without_login} == {"ingest"}
    assert {router.path for router in without_login} == {
        "/insert/",
        "/api/v1/write",
        "/api/v1/import",
        "/api/v1/import/",
        "/influx/",
    } | (DEVIS_QUERIES if is_production else set())
    assert all(router.is_exact for router in without_login if router.path in DEVIS_QUERIES)
    volumes = pod_of(find(site.objects, "Deployment", "ingest"))["volumes"]
    [name] = [volume["configMap"]["name"] for volume in volumes if "configMap" in volume]
    vmauth = yaml.safe_load(find(site.objects, "ConfigMap", name)["data"]["ingest.yaml"])
    assert vmauth.keys() == {"users"}
    shared, devi = vmauth["users"]
    assert shared["bearer_token"] == "%{LOGS_INGEST_TOKEN}"
    assert not DEVIS_QUERIES & _paths_of(shared)
    assert "bearer_token" not in devi
    assert devi["jwt"]["oidc"] == {"issuer": "https://id.countdown.run"}
    assert devi["jwt"]["match_claims"] == {"aud": "https://api.countdown.run", "sub": "client-devi"}
    assert _paths_of(devi) == DEVIS_QUERIES


def _paths_of(user):
    """Return the paths vmauth lets one of its users at."""
    return {path for target in user["url_map"] for path in target["src_paths"]}


def test_every_address_behind_the_login_has_a_group_rule(site):
    """With Tinyauth's whitelists open, an app with no group rule would let in any Pocket ID user."""
    behind = {router.host for router in site.routers if "login" in router.middlewares}
    apps = site.apps()

    assert behind
    assert behind <= apps.keys()
    assert all(apps.values())
    # What has no login of its own is served nowhere without this one.
    open_to_all = {router.backend[0] for router in site.routers if "login" not in router.middlewares}
    assert not open_to_all & {"db-viewer", "redis-viewer", "victoria-logs", "victoria-metrics"}


def test_every_middleware_an_address_names_exists(site):
    """Traefik answers 404 for a router whose middleware it can't find."""
    for name in {name for router in site.routers for name in router.middlewares}:
        assert site.middleware(name), name


def test_every_name_in_the_settings_is_served(site):
    """The settings are what the DNS records are made from (infra/cloudflare)."""
    names = ("APP_HOST", "API_HOST", "LEGACY_HOST", "APEX_HOST", "TAUTH_HOST", "ID_HOST", "LOGS_HOST", "METRICS_HOST")

    assert {site.settings[name] for name in names} <= {router.host for router in site.routers}
