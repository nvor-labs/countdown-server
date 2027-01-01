"""The phone wizard's bundles: the static site a touchscreen's owner's phone runs its setup in, one per release.

The wizard is the-max-mix's, not the broker's: each of its releases publishes the built site as `wizard-<tag>.tar.gz`,
and Caddy serves the unpacked ones from WIZARD_ROOT at /wizard/<tag>/ (nvor-labs/cluster, countdown/wizard.yaml), behind
the login. A
touchscreen says which version it runs when it is paired (`tag_of`), and its owner's phone is sent to that version's
wizard, so the two always match.

A tag's bundle is made ready the first time a phone needs it (`ensure`): downloaded from the release on GitHub,
checked to be the-max-mix's own release's build (clients/attestations.py), unpacked into a folder beside the others
and renamed into place, so Caddy never serves half of one. It is the release's build if GitHub has an attestation of
it by the release workflow, or else if the release carries a signature of it (`wizard-<tag>.tar.gz.sigstore.json`) by
the-max-mix's pipeline in GitLab. A bundle that fails any of that is never unpacked, and there is no falling back to
another version's: the phone is told, and can try again.

The fetch runs on a thread of its own, at most MOST_FETCHES at once (more is "failed", for the phone to try again), and
the phone's page asks how it stands (`state`). One fetch a tag at a time, whichever worker or thread asks: the claim is
a key in Redis (FETCHING), which lapses by itself if the fetch dies with its process. A failure is kept there too for a
while (FAILED), until it lapses or the phone asks again (`retry`), which fetches again once a RETRY_AFTER_S at most.
These keys are the broker's own, not the store contract's: countdown never reads them.
"""

import hashlib
import io
import logging
import re
import secrets
import shutil
import tarfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

import requests
from flask import Flask, current_app
from redis import RedisError

from broker.clients import attestations

if TYPE_CHECKING:
    from redis import Redis

logger = logging.getLogger(__name__)

State = Literal["ready", "fetching", "failed"]

# A release's tag: vX.Y.Z, or a beta of it. Anything else has no bundle.
TAG = re.compile(r"^v\d+\.\d+\.\d+(-beta(\.\d+)?)?$")
# The longest version taken from a pairing link: a tag, "+" and a commit, with room to spare.
MAX_VERSION = 128

RELEASES = f"https://github.com/{attestations.REPOSITORY}/releases/download"
# The archive is a few hundred kilobytes; these are what is absurd, not what is expected.
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_UNPACKED = 128 * 1024 * 1024
MAX_FILES = 2000
# A signature is about 8 kB.
MAX_SIGNATURE = attestations.MAX_BUNDLE
# To connect and between bytes, and for the whole download.
TIMEOUT = (5, 15)
DOWNLOAD_S = 60

# How long a fetch may hold its claim: past the download's and the verification's own timeouts, so only a fetch whose
# process died leaves one to lapse.
FETCHING_TTL_S = 180
# How long a failure is remembered, so every poll of a waiting page isn't another download.
FAILED_TTL_S = 600
# How soon after one retry another fetches again, whoever asks.
RETRY_AFTER_S = 60
# How many fetches run at once, whichever tags: each holds an archive in memory.
MOST_FETCHES = 2
FETCHING, FAILED = "fetching", "failed"


_pool = ThreadPoolExecutor(max_workers=MOST_FETCHES, thread_name_prefix="wizard")
_room = threading.BoundedSemaphore(MOST_FETCHES)


class BundleError(Exception):
    """The bundle can't be had or isn't to be trusted; `str()` says why, for the log."""


def tag_of(version: str | None) -> str | None:
    """Return the release tag of a touchscreen's version (`<tag>+<commit>`), or None if it has no wizard bundle.

    Only a tag of the releases' own shape is one: it becomes a folder's name and part of an address, so nothing else
    of what a pairing link carries is ever used as either.
    """
    if not version or len(version) > MAX_VERSION:
        return None
    # A "+" a link didn't encode reaches here as a space.
    tag = re.split(r"[+ ]", version, maxsplit=1)[0]
    return tag if TAG.fullmatch(tag) else None


def url_of(tag: str, device_id: str) -> str:
    """Return the address of a tag's wizard for a touchscreen, as Caddy serves it."""
    return f"/wizard/{_checked(tag)}/?device={device_id}"


def is_ready(tag: str) -> bool:
    """Whether the tag's bundle is unpacked and in place."""
    return (_root() / _checked(tag) / "index.html").is_file()


def state(tag: str) -> State | None:
    """Return how the tag's bundle stands, or None if it isn't there and nothing is fetching it."""
    if is_ready(tag):
        return "ready"
    try:
        kept = _redis().get(_key(tag))
    except RedisError:
        return "failed"
    return kept if kept in (FETCHING, FAILED) else None


def ensure(tag: str) -> State:
    """Start fetching the tag's bundle unless it is ready, being fetched or has just failed; return how it stands."""
    now = state(tag)
    if now is not None:
        return now
    try:
        claimed = _redis().set(_key(tag), FETCHING, nx=True, ex=FETCHING_TTL_S)
    except RedisError:
        return "failed"
    if claimed:
        try:
            # The app itself, not the proxy to it, which is only good on this thread.
            _start(current_app._get_current_object(), tag)  # noqa: SLF001  # ty: ignore[missing-attribute]
        except _BusyError:
            _note(tag, failed=False)
            return "failed"
    return state(tag) or "fetching"


def retry(tag: str) -> State:
    """Forget that the tag's bundle failed, and fetch it again, unless that was done in the last RETRY_AFTER_S."""
    try:
        redis = _redis()
        # Once a RETRY_AFTER_S at most, whoever asks: until then a failure stands.
        if redis.get(_key(tag)) == FAILED and redis.set(_retried_key(tag), "1", nx=True, ex=RETRY_AFTER_S):
            redis.delete(_key(tag))
    except RedisError:
        return "failed"
    return ensure(tag)


class _BusyError(Exception):
    """MOST_FETCHES are running already."""


def _start(app: Flask, tag: str) -> None:
    """Run the fetch on a thread of the pool's (the tests run it in place); _BusyError if there's no room for it."""
    if not _room.acquire(blocking=False):
        raise _BusyError
    try:
        _pool.submit(_run_in_room, app, tag)
    except BaseException:
        _room.release()
        raise


def _run_in_room(app: Flask, tag: str) -> None:
    try:
        _run(app, tag)
    finally:
        _room.release()


def _run(app: Flask, tag: str) -> None:
    """Fetch the tag's bundle and note how it went: nothing kept once it is in place, FAILED otherwise."""
    with app.app_context():
        try:
            fetch(tag)
        except Exception as error:  # noqa: BLE001 -- whatever went wrong, the phone is told it failed
            logger.warning("The phone wizard %s couldn't be made ready: %s: %s", tag, type(error).__name__, error)
            _note(tag, failed=True)
        else:
            logger.info("The phone wizard %s is ready", tag)
            _note(tag, failed=False)


def _note(tag: str, *, failed: bool) -> None:
    try:
        if failed:
            _redis().set(_key(tag), FAILED, ex=FAILED_TTL_S)
        else:
            _redis().delete(_key(tag))
    except RedisError:
        logger.warning("Redis couldn't be told how the phone wizard %s went", tag)


def fetch(tag: str) -> None:
    """Download, verify and unpack the tag's bundle into place. Raises BundleError (or the attestations' errors)."""
    archive = _download(_checked(tag))
    # Before anything reads the archive as an archive: an unverified one is never unpacked.
    _verify(tag, archive)
    root = _root()
    root.mkdir(parents=True, exist_ok=True)
    # Beside its final place, so the rename is within one filesystem; Caddy hides dot-names.
    staging = root / f".{tag}-{secrets.token_hex(8)}"
    try:
        _unpack(archive, staging)
        if not (staging / "index.html").is_file():
            msg = "the archive has no index.html at its top"
            raise BundleError(msg)
        try:
            staging.rename(root / tag)
        except OSError:
            # Another fetch got there first (a claim that lapsed): its bundle is the same bytes, verified the same.
            if not is_ready(tag):
                raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _verify(tag: str, archive: bytes) -> None:
    """Take the archive on GitHub's attestation of it, or failing that on GitLab's signature beside it.

    Raises the attestations' errors: the attestation's own when the release has no signature to go by.
    """
    try:
        attestations.verify(hashlib.sha256(archive).hexdigest())
    except attestations.AttestationError:
        signature = _signature(tag)
        if signature is None:
            raise
        attestations.verify_signed(archive, signature)


def _signature(tag: str) -> bytes | None:
    """Return the Sigstore bundle the release has beside the archive, or None if it has none."""
    url = f"{RELEASES}/{tag}/wizard-{tag}.tar.gz.sigstore.json"
    try:
        with requests.get(url, timeout=TIMEOUT, stream=True) as response:
            if response.status_code == requests.codes.not_found:
                return None
            if response.status_code != requests.codes.ok:
                msg = f"GitHub answered {response.status_code} for the signature"
                raise BundleError(msg)
            signature = response.raw.read(MAX_SIGNATURE + 1, decode_content=True)
    except requests.RequestException as error:
        raise BundleError(type(error).__name__) from error
    if len(signature) > MAX_SIGNATURE:
        msg = "the signature is larger than one could be"
        raise BundleError(msg)
    return signature


def _download(tag: str) -> bytes:
    """Return the release's archive, refusing one past MAX_ARCHIVE or slower than DOWNLOAD_S."""
    url = f"{RELEASES}/{tag}/wizard-{tag}.tar.gz"
    deadline = threading.Event()
    timer = threading.Timer(DOWNLOAD_S, deadline.set)
    timer.daemon = True
    timer.start()
    try:
        with requests.get(url, timeout=TIMEOUT, stream=True) as response:
            if response.status_code != requests.codes.ok:
                msg = f"GitHub answered {response.status_code} for the archive"
                raise BundleError(msg)
            archive = bytearray()
            for chunk in response.iter_content(64 * 1024):
                archive += chunk
                if len(archive) > MAX_ARCHIVE:
                    msg = "the archive is larger than a wizard's could be"
                    raise BundleError(msg)
                if deadline.is_set():
                    msg = "the archive took too long to download"
                    raise BundleError(msg)
            return bytes(archive)
    except requests.RequestException as error:
        raise BundleError(type(error).__name__) from error
    finally:
        timer.cancel()


def _unpack(archive: bytes, into: Path) -> None:
    """Unpack a verified archive's files and folders into a new folder, refusing anything else in it.

    Links, devices, absolute paths, `..` and absurd sizes and counts are refused, whoever signed the archive: each
    file is written here, under its own checked name, with the modes of a served file.
    """
    into.mkdir()
    count = size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for member in tar:
                count += 1
                size += member.size
                if count > MAX_FILES or size > MAX_UNPACKED:
                    msg = "the archive holds more than a wizard's could"
                    raise BundleError(msg)
                target = into / _member_path(member)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                source = tar.extractfile(member)
                if source is None:  # pragma: no cover -- a regular file always has its bytes
                    msg = f"{member.name} can't be read"
                    raise BundleError(msg)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as file:
                    shutil.copyfileobj(source, file)
                target.chmod(0o644)
    except (tarfile.TarError, EOFError, OSError) as error:
        msg_0 = f"the archive can't be unpacked: {type(error).__name__}"
        raise BundleError(msg_0) from error


def _member_path(member: tarfile.TarInfo) -> PurePosixPath:
    """Return where one of the archive's members goes, relative to the bundle's folder; BundleError for a bad one."""
    if not (member.isreg() or member.isdir()):
        msg = f"{member.name} is neither a file nor a folder"
        raise BundleError(msg)
    path = PurePosixPath(member.name)
    parts = [part for part in path.parts if part != "."]
    if path.is_absolute() or ".." in parts or "\\" in member.name or "\x00" in member.name:
        msg = f"{member.name} would land outside the bundle"
        raise BundleError(msg)
    return PurePosixPath(*parts)


def _checked(tag: str) -> str:
    """Return the tag, which every caller got from tag_of; a ValueError for anything else, before it nears a path."""
    if not TAG.fullmatch(tag):
        msg = "not a release tag"
        raise ValueError(msg)
    return tag


def _root() -> Path:
    return Path(current_app.config["WIZARD_ROOT"])


def _redis() -> Redis:
    return current_app.extensions["redis"]


def _key(tag: str) -> str:
    return f"broker:wizard:{tag}"


def _retried_key(tag: str) -> str:
    return f"broker:wizard-retried:{tag}"
