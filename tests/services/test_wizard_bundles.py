"""Test making a phone wizard's bundle ready: the download, the attestation before anything is unpacked, the unpacking.

GitHub is mocked (responses), and the attestation's and the signature's checks are replaced: their own tests are
tests/clients/test_attestations.py.
"""

import hashlib
import io
import tarfile

import pytest
import requests
import responses
from redis import RedisError

from broker.clients import attestations
from broker.services import wizard_bundles

TAG = "v2.54.0-beta"
ARCHIVE_URL = f"https://github.com/nvor-labs/the-max-mix/releases/download/{TAG}/wizard-{TAG}.tar.gz"
SIGNATURE_URL = f"{ARCHIVE_URL}.sigstore.json"
INDEX = b"<!doctype html><script src='assets/index-abc123.js'></script>"
SCRIPT = b"console.log('wizard')"


def _archive(*members):
    """Return a .tar.gz of (name, bytes or None for a folder, or a ready TarInfo) members."""
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for member in members:
            if isinstance(member, tarfile.TarInfo):
                tar.addfile(member)
                continue
            name, data = member
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return packed.getvalue()


GOOD = _archive(("./", None), ("./index.html", INDEX), ("./assets", None), ("./assets/index-abc123.js", SCRIPT))


@pytest.fixture
def verified(monkeypatch):
    """Have every archive's attestation hold up; return the digests asked about."""
    asked = []
    monkeypatch.setattr(attestations, "verify", asked.append)
    return asked


@pytest.fixture
def root(app):
    with app.app_context():
        yield wizard_bundles._root()


def _link(name, target, kind):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = target
    return info


# --- a fetch --------------------------------------------------------------------------------------


@responses.activate
def test_a_fetch_downloads_verifies_and_unpacks_the_release_asset(root, verified):
    responses.get(ARCHIVE_URL, body=GOOD)

    wizard_bundles.fetch(TAG)

    assert verified == [hashlib.sha256(GOOD).hexdigest()]
    assert (root / TAG / "index.html").read_bytes() == INDEX
    assert (root / TAG / "assets" / "index-abc123.js").read_bytes() == SCRIPT
    assert wizard_bundles.is_ready(TAG)
    # Nothing else is left beside it: the folder it was unpacked in became the bundle's.
    assert [path.name for path in root.iterdir()] == [TAG]


@pytest.mark.parametrize("error", [attestations.AttestationError, attestations.AttestationsUnavailableError])
@responses.activate
def test_an_archive_whose_attestation_doesnt_hold_up_is_never_unpacked(root, monkeypatch, error):
    responses.get(ARCHIVE_URL, body=GOOD)
    # The release has no signature to go by instead.
    responses.get(SIGNATURE_URL, status=404)

    def refuse(_digest):
        msg = "no"
        raise error(msg)

    monkeypatch.setattr(attestations, "verify", refuse)
    opened = []
    monkeypatch.setattr(wizard_bundles.tarfile, "open", lambda *a, **_: opened.append(a))

    with pytest.raises(error):
        wizard_bundles.fetch(TAG)

    assert opened == []
    assert not root.exists()


@pytest.fixture
def unattested(monkeypatch):
    """Have GitHub hold no attestation of any archive, and note what is checked as signed; return those checks."""

    def refuse(_digest):
        msg = "GitHub has no attestation of the file"
        raise attestations.AttestationError(msg)

    signed = []
    monkeypatch.setattr(attestations, "verify", refuse)
    monkeypatch.setattr(attestations, "verify_signed", lambda file, signature: signed.append((file, signature)))
    return signed


@responses.activate
def test_an_archive_github_didnt_attest_is_taken_on_the_signature_beside_it(root, unattested):
    responses.get(ARCHIVE_URL, body=GOOD)
    responses.get(SIGNATURE_URL, body=b"the signature")

    wizard_bundles.fetch(TAG)

    assert unattested == [(GOOD, b"the signature")]
    assert (root / TAG / "index.html").read_bytes() == INDEX


@responses.activate
def test_an_attested_archive_needs_no_signature(root, verified):
    responses.get(ARCHIVE_URL, body=GOOD)

    wizard_bundles.fetch(TAG)

    assert [call.request.url for call in responses.calls] == [ARCHIVE_URL]


@responses.activate
def test_when_github_couldnt_be_asked_the_signature_isnt_turned_to(root, monkeypatch):
    responses.get(ARCHIVE_URL, body=GOOD)

    def unavailable(_digest):
        msg = "GitHub answered 429"
        raise attestations.AttestationsUnavailableError(msg)

    monkeypatch.setattr(attestations, "verify", unavailable)

    with pytest.raises(attestations.AttestationsUnavailableError):
        wizard_bundles.fetch(TAG)

    assert [call.request.url for call in responses.calls] == [ARCHIVE_URL]


@responses.activate
def test_a_release_with_no_signature_fails_as_unattested(root, unattested):
    responses.get(ARCHIVE_URL, body=GOOD)
    responses.get(SIGNATURE_URL, status=404)

    with pytest.raises(attestations.AttestationError, match="no attestation"):
        wizard_bundles.fetch(TAG)

    assert unattested == []
    assert not root.exists()


@pytest.mark.parametrize("error", [attestations.AttestationError, attestations.AttestationsUnavailableError])
@responses.activate
def test_an_archive_whose_signature_doesnt_hold_up_is_never_unpacked(root, unattested, monkeypatch, error):
    responses.get(ARCHIVE_URL, body=GOOD)
    responses.get(SIGNATURE_URL, body=b"someone's signature")

    def refuse(_file, _signature):
        msg = "the file's signature doesn't hold up"
        raise error(msg)

    monkeypatch.setattr(attestations, "verify_signed", refuse)

    with pytest.raises(error, match="signature"):
        wizard_bundles.fetch(TAG)

    assert not root.exists()


@responses.activate
def test_a_signature_too_large_or_not_to_be_had_is_no_signature_to_go_by(root, unattested, monkeypatch):
    responses.get(ARCHIVE_URL, body=GOOD)
    monkeypatch.setattr(wizard_bundles, "MAX_SIGNATURE", 16)
    responses.get(SIGNATURE_URL, body=b"x" * 17)
    with pytest.raises(wizard_bundles.BundleError, match="larger"):
        wizard_bundles.fetch(TAG)

    responses.replace(responses.GET, SIGNATURE_URL, status=503)
    with pytest.raises(wizard_bundles.BundleError, match="503 for the signature"):
        wizard_bundles.fetch(TAG)

    responses.replace(responses.GET, SIGNATURE_URL, body=requests.ConnectionError("reset"))
    with pytest.raises(wizard_bundles.BundleError, match="ConnectionError"):
        wizard_bundles.fetch(TAG)

    assert unattested == []
    assert not root.exists()


@responses.activate
def test_a_release_without_the_asset_fails_before_anything_is_verified(root, verified):
    responses.get(ARCHIVE_URL, status=404)

    with pytest.raises(wizard_bundles.BundleError, match="404"):
        wizard_bundles.fetch(TAG)

    assert verified == []


@responses.activate
def test_an_archive_too_large_is_refused_while_it_downloads(root, verified, monkeypatch):
    monkeypatch.setattr(wizard_bundles, "MAX_ARCHIVE", 100)
    responses.get(ARCHIVE_URL, body=b"x" * 101)

    with pytest.raises(wizard_bundles.BundleError, match="larger"):
        wizard_bundles.fetch(TAG)

    assert verified == []


@pytest.mark.parametrize(
    "members",
    [
        [("index.html", INDEX), _link("assets", "/etc", tarfile.SYMTYPE)],
        [("index.html", INDEX), _link("copy.html", "index.html", tarfile.LNKTYPE)],
        [("index.html", INDEX), ("../outside.html", b"x")],
        [("index.html", INDEX), ("assets/../../outside.html", b"x")],
        [("index.html", INDEX), ("/etc/outside.html", b"x")],
        [("index.html", INDEX), _link("pipe", "", tarfile.FIFOTYPE)],
        # A wrapping folder: the site isn't at the archive's top.
        [("dist/index.html", INDEX)],
        # The same file twice.
        [("index.html", INDEX), ("index.html", b"another")],
    ],
)
@responses.activate
def test_an_archive_with_anything_but_the_sites_own_files_leaves_nothing_behind(root, verified, members, tmp_path):
    responses.get(ARCHIVE_URL, body=_archive(*members))

    with pytest.raises(wizard_bundles.BundleError):
        wizard_bundles.fetch(TAG)

    assert not wizard_bundles.is_ready(TAG)
    assert list(root.iterdir()) == []
    assert not (tmp_path / "outside.html").exists()


@responses.activate
def test_an_archive_with_too_many_files_or_too_much_in_them_is_refused(root, verified, monkeypatch):
    responses.get(ARCHIVE_URL, body=GOOD)

    monkeypatch.setattr(wizard_bundles, "MAX_FILES", 3)
    with pytest.raises(wizard_bundles.BundleError, match="more than"):
        wizard_bundles.fetch(TAG)
    monkeypatch.setattr(wizard_bundles, "MAX_FILES", 2000)
    monkeypatch.setattr(wizard_bundles, "MAX_UNPACKED", len(INDEX))
    with pytest.raises(wizard_bundles.BundleError, match="more than"):
        wizard_bundles.fetch(TAG)

    assert list(root.iterdir()) == []


@responses.activate
def test_what_isnt_an_archive_is_refused(root, verified):
    responses.get(ARCHIVE_URL, body=b"<html>Not Found</html>")

    with pytest.raises(wizard_bundles.BundleError, match="unpacked"):
        wizard_bundles.fetch(TAG)


@responses.activate
def test_a_bundle_another_fetch_put_in_place_meanwhile_is_kept(root, verified):
    responses.get(ARCHIVE_URL, body=GOOD)
    (root / TAG).mkdir(parents=True)
    (root / TAG / "index.html").write_bytes(b"the first one's")

    wizard_bundles.fetch(TAG)

    assert (root / TAG / "index.html").read_bytes() == b"the first one's"
    assert [path.name for path in root.iterdir()] == [TAG]


@pytest.mark.parametrize("tag", ["", "main", "../v2.54.0", "v2.54.0/..", "v2.54.0-rc1", ".", "v1.2.3\n"])
def test_only_a_releases_tag_ever_nears_a_path_or_an_address(app, tag):
    with app.app_context():
        for use in (wizard_bundles.is_ready, wizard_bundles.fetch, wizard_bundles.ensure):
            with pytest.raises(ValueError, match="not a release tag"):
                use(tag)
        with pytest.raises(ValueError, match="not a release tag"):
            wizard_bundles.url_of(tag, "abc")


# --- one fetch a tag, and how it stands -----------------------------------------------------------


def test_asking_starts_one_fetch_and_then_only_says_how_it_stands(app, root, monkeypatch):
    started = []
    monkeypatch.setattr(wizard_bundles, "_start", lambda _app, tag: started.append(tag))

    assert wizard_bundles.state(TAG) is None
    assert [wizard_bundles.ensure(TAG) for _ in range(3)] == ["fetching"] * 3
    assert wizard_bundles.ensure("v2.53.0") == "fetching"

    # Each tag once, whoever asked: the claim is in Redis, where every worker sees it.
    assert started == [TAG, "v2.53.0"]
    assert app.extensions["redis"].get(f"broker:wizard:{TAG}") == "fetching"


@responses.activate
def test_a_fetch_that_works_leaves_the_bundle_ready_and_nothing_in_redis(app, root, verified, monkeypatch):
    responses.get(ARCHIVE_URL, body=GOOD)
    monkeypatch.setattr(wizard_bundles, "_start", wizard_bundles._run)

    assert wizard_bundles.ensure(TAG) == "ready"

    assert app.extensions["redis"].get(f"broker:wizard:{TAG}") is None
    assert wizard_bundles.ensure(TAG) == "ready"
    assert len(responses.calls) == 1


@responses.activate
def test_a_fetch_that_fails_is_remembered_until_it_is_tried_again(app, root, verified, monkeypatch, caplog):
    responses.get(ARCHIVE_URL, status=503)
    responses.get(ARCHIVE_URL, status=503)
    responses.get(ARCHIVE_URL, body=GOOD)
    monkeypatch.setattr(wizard_bundles, "_start", wizard_bundles._run)

    assert wizard_bundles.ensure(TAG) == "failed"
    assert "GitHub answered 503" in caplog.text
    # Asking again doesn't download again.
    assert wizard_bundles.ensure(TAG) == "failed"
    assert len(responses.calls) == 1

    assert wizard_bundles.retry(TAG) == "failed"
    assert len(responses.calls) == 2
    # Not again within RETRY_AFTER_S, however many phones ask.
    assert wizard_bundles.retry(TAG) == "failed"
    assert len(responses.calls) == 2

    del app.extensions["redis"].strings[f"broker:wizard-retried:{TAG}"]  # it lapses
    assert wizard_bundles.retry(TAG) == "ready"
    assert len(responses.calls) == 3


def test_trying_again_doesnt_start_a_second_fetch_beside_one_under_way(app, root, monkeypatch):
    started = []
    monkeypatch.setattr(wizard_bundles, "_start", lambda _app, tag: started.append(tag))
    wizard_bundles.ensure(TAG)

    assert wizard_bundles.retry(TAG) == "fetching"

    assert started == [TAG]


def test_the_fetch_runs_on_a_thread_of_its_own(app, root, monkeypatch):
    ran = []
    done = wizard_bundles.threading.Event()

    def fetch(tag):
        ran.append((tag, wizard_bundles.threading.current_thread()))
        done.set()

    monkeypatch.setattr(wizard_bundles, "fetch", fetch)

    wizard_bundles._start(app, TAG)

    assert done.wait(timeout=10)
    [(tag, thread)] = ran
    assert tag == TAG
    assert thread is not wizard_bundles.threading.current_thread()


def test_no_more_than_most_fetches_run_at_once(app, root, monkeypatch):
    go_on = wizard_bundles.threading.Event()
    monkeypatch.setattr(wizard_bundles, "fetch", lambda _tag: go_on.wait(timeout=10))
    tags = [f"v2.{minor}.0" for minor in range(wizard_bundles.MOST_FETCHES + 1)]

    states = [wizard_bundles.ensure(tag) for tag in tags]

    assert states == ["fetching"] * wizard_bundles.MOST_FETCHES + ["failed"]
    # Turned away without a claim, so it is fetched once there's room.
    assert app.extensions["redis"].get(f"broker:wizard:{tags[-1]}") is None
    go_on.set()
    _wait_for(lambda: app.extensions["redis"].get(f"broker:wizard:{tags[0]}") is None)
    _wait_for(lambda: app.extensions["redis"].get(f"broker:wizard:{tags[1]}") is None)
    _wait_for(lambda: wizard_bundles.ensure(tags[-1]) == "fetching")


def _wait_for(condition):
    for _ in range(100):
        if condition():
            return
        wizard_bundles.threading.Event().wait(0.05)
    raise AssertionError


def test_with_redis_down_it_has_failed_and_nothing_is_fetched(app, root, monkeypatch):
    started = []
    monkeypatch.setattr(wizard_bundles, "_start", lambda _app, tag: started.append(tag))

    def down(*_args, **_kwargs):
        raise RedisError

    monkeypatch.setattr(app.extensions["redis"], "get", down)

    assert wizard_bundles.ensure(TAG) == "failed"
    assert wizard_bundles.retry(TAG) == "failed"
    assert started == []
    # A bundle already in place needs no Redis.
    (root / TAG).mkdir(parents=True)
    (root / TAG / "index.html").write_bytes(INDEX)
    assert wizard_bundles.ensure(TAG) == "ready"
