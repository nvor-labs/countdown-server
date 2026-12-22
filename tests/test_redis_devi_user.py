"""Devi's own user on Redis, by the command docker-compose.yml starts Redis with, on a real redis-server.

The command writes Redis's config on its stdin, so it runs here as it is, on another port: what Devi may do is what this
Redis lets it, not what the ACL rule looks like. Skipped where there's no redis-server (CI has the compose file's own).
"""

import contextlib
import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest
import redis
import yaml
from redis.backoff import NoBackoff
from redis.retry import Retry

from broker.services import device_status

COMPOSE = yaml.safe_load((Path(__file__).parent.parent / "docker-compose.yml").read_text())
PASSWORD = "the-stores-own-password"
# With what would end a value in Redis's config, or be another rule there: it must neither stop Redis nor grant more.
DEVI_PASSWORD = 'devis "password" >x +@all ~* \'and # more'
TABLET = "a1b2c3d4e5f6"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _client(port: int, password: str, username: str | None = None) -> redis.Redis:
    # Without redis-py's retries, which wait out a password that is refused.
    retry = Retry(NoBackoff(), 0)
    return redis.Redis(port=port, username=username, password=password, decode_responses=True, retry=retry)


@contextlib.contextmanager
def _redis_as_compose_runs_it(**env: str):
    """Start Redis with the compose file's command and `env`; yield its port."""
    if shutil.which("redis-server") is None:
        pytest.skip("no redis-server installed")
    port = _free_port()
    shell, flag, script = COMPOSE["services"]["redis"]["command"]
    assert script.count("port 6379\n") == 1
    # Compose's $$ is a $.
    script = script.replace("$$", "$").replace("port 6379\n", f"port {port}\n")
    process = subprocess.Popen(  # noqa: S603 -- the compose file's own command
        [shell, flag, script], stdout=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], **env}
    )
    try:
        client = _client(port, PASSWORD)
        for _ in range(200):
            assert process.poll() is None, "Redis didn't start"
            try:
                client.ping()
                break
            except redis.ConnectionError:
                time.sleep(0.05)
        yield port
    finally:
        process.terminate()
        process.wait(15)


@pytest.fixture(scope="module")
def port():
    with _redis_as_compose_runs_it(REDIS_PASSWORD=PASSWORD, REDIS_DEVI_PASSWORD=DEVI_PASSWORD) as port:
        yield port


@pytest.fixture
def store(port):
    """Return the broker's client, on a Redis with a tablet's state and a key that isn't Devi's to see."""
    client = _client(port, PASSWORD)
    client.flushall()
    client.hset(device_status.KEY, TABLET, "{}")
    client.hset("v1:render:screens", TABLET, "kitchen")
    client.set(f"v1:config:{TABLET}", "{}")
    return client


@pytest.fixture
def devi(port, store):
    return _client(port, DEVI_PASSWORD, "devi")


def test_devi_reads_the_states_and_hears_each_change(store, devi):
    assert devi.ping()
    assert devi.hgetall(device_status.KEY) == {TABLET: "{}"}
    assert devi.hget(device_status.KEY, TABLET) == "{}"
    listener = devi.pubsub(ignore_subscribe_messages=True)
    listener.subscribe(device_status.CHANGED)
    listener.get_message(timeout=5)

    store.publish(device_status.CHANGED, TABLET)

    assert listener.get_message(timeout=5)["data"] == TABLET
    listener.unsubscribe(device_status.CHANGED)
    listener.get_message(timeout=5)


@pytest.mark.parametrize(
    "command",
    [
        ("HGETALL", "v1:render:screens"),
        ("HGET", "v1:render:screens", TABLET),
        ("GET", f"v1:config:{TABLET}"),
        ("HSET", device_status.KEY, TABLET, "{}"),
        ("HDEL", device_status.KEY, TABLET),
        ("DEL", device_status.KEY),
        ("PUBLISH", device_status.CHANGED, TABLET),
        ("SUBSCRIBE", "v1:sub:changed"),
        ("PSUBSCRIBE", "*"),
        ("KEYS", "*"),
        ("SCAN", "0"),
        ("EVAL", "return 1", "0"),
        ("CONFIG", "GET", "requirepass"),
        ("ACL", "LIST"),
        ("FLUSHALL",),
        ("SHUTDOWN", "NOSAVE"),
    ],
    ids=" ".join,
)
def test_devi_may_do_nothing_else(devi, command):
    with pytest.raises(redis.exceptions.NoPermissionError):
        devi.execute_command(*command)


def test_devi_needs_its_password(port):
    for password in ("wrong", PASSWORD):
        with pytest.raises(redis.AuthenticationError):
            _client(port, password, "devi").ping()


def test_the_passwords_are_in_no_process_list(port):
    listed = b""
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            listed += cmdline.read_bytes()

    assert b"redis-server" in listed
    assert PASSWORD.encode() not in listed
    assert DEVI_PASSWORD.encode() not in listed


@pytest.mark.parametrize("env", [{}, {"REDIS_DEVI_PASSWORD": ""}], ids=["unset", "empty"])
def test_with_no_password_there_is_no_such_user(env):
    with _redis_as_compose_runs_it(REDIS_PASSWORD=PASSWORD, **env) as port:
        assert _client(port, PASSWORD).acl_users() == ["default"]
        with pytest.raises(redis.AuthenticationError):
            _client(port, "", "devi").ping()
