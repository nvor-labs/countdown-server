"""Test taking a file only on the-max-mix's release workflow's attestation of it (broker/clients/attestations.py).

GitHub's API is mocked (responses). The cryptography is Sigstore's, and its verifier is stood in for here: what is
tested is what this client adds to it. The policy it hands the verifier is run against certificates made here, with
the extensions Fulcio gives GitHub's workflows; the statement is checked for the file's digest; and a bundle is found
in the answer or at its address, Snappy-packed.

The same for GitLab's signature of a file: the policy is run against certificates made here with the extensions Fulcio
gives GitLab's pipelines, and against the certificate of a signature the-max-mix's pipeline really made, kept beside
this file.
"""

import base64
import datetime as dt
import json
from pathlib import Path

import pytest
import requests
import responses
from cryptography import x509
from cryptography.hazmat import asn1
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from sigstore.errors import TUFError, VerificationError
from sigstore.models import Bundle

from broker.clients import attestations, snappy

DIGEST = "5e8c0aa1b2c3d4e5f60718293a4b5c6d7e8f90125e8c0aa1b2c3d4e5f6071829"
API_URL = f"https://api.github.com/repos/nvor-labs/the-max-mix/attestations/sha256:{DIGEST}"
REPO = "https://github.com/nvor-labs/the-max-mix"
RELEASE = f"{REPO}/.github/workflows/release.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
BUNDLE = {"mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json", "which": "the release's"}


def _statement(digest=DIGEST, predicate="https://slsa.dev/provenance/v1"):
    return json.dumps(
        {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": "wizard-v2.54.0-beta.tar.gz", "digest": {"sha256": digest}}],
            "predicateType": predicate,
            "predicate": {},
        }
    ).encode()


class FakeVerifier:
    """Stands in for sigstore's Verifier: each bundle verifies to the statement `answers` has for it, or doesn't."""

    def __init__(self, answers):
        self.answers = answers
        self.seen = []

    def verify_dsse(self, bundle, policy):
        self.seen.append((bundle, policy))
        answer = self.answers[bundle["which"]]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def verify_artifact(self, file, bundle, policy):
        self.seen.append((file, bundle, policy))
        answer = self.answers[bundle["which"]]
        if isinstance(answer, Exception):
            raise answer


@pytest.fixture
def sigstore(monkeypatch):
    """Have bundles be plain JSON and the verifier a stand-in a test fills in; return the stand-in."""
    verifier = FakeVerifier({"the release's": ("application/vnd.in-toto+json", _statement())})
    monkeypatch.setattr(attestations.Bundle, "from_json", staticmethod(json.loads))
    monkeypatch.setattr(attestations, "_verifier", lambda: verifier)
    return verifier


def _github_lists(*bundles):
    responses.get(API_URL, json={"attestations": [{"bundle": bundle, "repository_id": 1} for bundle in bundles]})


# --- the file's attestations ----------------------------------------------------------------------


@responses.activate
def test_a_file_the_release_attested_is_taken(sigstore):
    _github_lists(BUNDLE)

    attestations.verify(DIGEST)

    # GitHub was asked for the file's build provenances by its digest, with no token.
    asked = responses.calls[0].request
    assert "predicate_type=https%3A%2F%2Fslsa.dev%2Fprovenance%2Fv1" in str(asked.url)
    assert "Authorization" not in asked.headers
    # And the bundle was verified under the policy that names the repository and its workflows.
    [(bundle, policy)] = sigstore.seen
    assert bundle == BUNDLE
    policy.verify(_certificate())


@responses.activate
def test_a_file_with_no_attestation_is_refused(sigstore):
    responses.get(API_URL, status=404, json={"message": "Not Found"})
    with pytest.raises(attestations.AttestationError, match="no attestation"):
        attestations.verify(DIGEST)

    responses.replace(responses.GET, API_URL, json={"attestations": []})
    with pytest.raises(attestations.AttestationError, match="no attestation"):
        attestations.verify(DIGEST)
    assert sigstore.seen == []


@pytest.mark.parametrize(
    "answer",
    [
        VerificationError("the signature doesn't verify"),
        ValueError("not a bundle"),
        # Signed and verified, but of another file, of something that isn't a build, or not a statement at all.
        ("application/vnd.in-toto+json", _statement(digest="0" * 64)),
        ("application/vnd.in-toto+json", _statement(predicate="https://in-toto.io/attestation/release/v0.1")),
        ("text/plain", _statement()),
        ("application/vnd.in-toto+json", b"not json"),
        ("application/vnd.in-toto+json", b'{"predicateType": "https://slsa.dev/provenance/v1"}'),
    ],
)
@responses.activate
def test_an_attestation_that_doesnt_hold_up_is_refused(sigstore, answer):
    sigstore.answers["the release's"] = answer
    _github_lists(BUNDLE)

    with pytest.raises(attestations.AttestationError, match="none of"):
        attestations.verify(DIGEST)


@responses.activate
def test_one_attestation_that_holds_up_is_enough(sigstore):
    sigstore.answers["someone's"] = VerificationError("no")
    _github_lists({"which": "someone's"}, BUNDLE)

    attestations.verify(DIGEST)

    assert [bundle["which"] for bundle, _ in sigstore.seen] == ["someone's", "the release's"]


@pytest.mark.parametrize("digest", ["", "abc", DIGEST.upper(), f"sha256:{DIGEST}", f"{DIGEST}/../x"])
@responses.activate
def test_what_isnt_a_digest_is_refused_without_asking(sigstore, digest):
    with pytest.raises(attestations.AttestationError, match="not a SHA-256"):
        attestations.verify(digest)
    assert len(responses.calls) == 0


@pytest.mark.parametrize("status", [403, 429, 500, 503])
@responses.activate
def test_a_rate_limit_or_githubs_own_trouble_says_nothing_of_the_file(sigstore, status):
    responses.get(API_URL, status=status, json={"message": "API rate limit exceeded"})

    with pytest.raises(attestations.AttestationsUnavailableError, match=str(status)):
        attestations.verify(DIGEST)


@responses.activate
def test_github_out_of_reach_or_answering_something_else_says_nothing_of_the_file(sigstore):
    responses.get(API_URL, body=requests.ConnectionError("no route"))
    with pytest.raises(attestations.AttestationsUnavailableError):
        attestations.verify(DIGEST)

    responses.replace(responses.GET, API_URL, json={"message": "moved"})
    with pytest.raises(attestations.AttestationsUnavailableError, match="wasn't a list"):
        attestations.verify(DIGEST)


# --- a bundle at its address ----------------------------------------------------------------------


def _packed(data: bytes) -> bytes:
    """Pack bytes as one Snappy literal, as the smallest valid block of them."""
    assert len(data) < 60
    return bytes([len(data), (len(data) - 1) << 2]) + data


@responses.activate
def test_a_bundle_given_only_by_address_is_fetched_and_unpacked(sigstore):
    small = {"which": "the release's"}
    responses.get(API_URL, json={"attestations": [{"bundle": None, "bundle_url": "https://blobs.example/1.json.sn"}]})
    responses.get("https://blobs.example/1.json.sn", body=_packed(json.dumps(small).encode()))

    attestations.verify(DIGEST)

    assert [bundle for bundle, _ in sigstore.seen] == [small]


@responses.activate
def test_a_bundle_too_large_is_let_go_of_unread(sigstore, monkeypatch):
    responses.get(API_URL, json={"attestations": [{"bundle_url": "https://blobs.example/1.json.sn"}]})
    responses.get("https://blobs.example/1.json.sn", body=b"x" * (attestations.MAX_BUNDLE + 2))
    answered = []
    real = attestations.requests.get
    monkeypatch.setattr(attestations.requests, "get", lambda *a, **kw: answered.append(real(*a, **kw)) or answered[-1])

    with pytest.raises(attestations.AttestationError, match="no attestation"):
        attestations.verify(DIGEST)

    assert answered[1].raw.closed


@responses.activate
def test_a_bundle_address_that_redirects_isnt_followed(sigstore):
    responses.get(API_URL, json={"attestations": [{"bundle_url": "https://blobs.example/1.json.sn"}]})
    responses.get("https://blobs.example/1.json.sn", status=302, headers={"Location": "https://elsewhere.example/"})

    with pytest.raises(attestations.AttestationsUnavailableError):
        attestations.verify(DIGEST)
    assert [call.request.url for call in responses.calls][-1] == "https://blobs.example/1.json.sn"


@pytest.mark.parametrize(
    "entry",
    [
        {"bundle": None},
        {"bundle": None, "bundle_url": "http://blobs.example/1.json.sn"},
        {"bundle": None, "bundle_url": "file:///etc/passwd"},
        {"bundle": "not an object"},
    ],
)
@responses.activate
def test_an_entry_with_no_bundle_to_be_had_counts_for_nothing(sigstore, entry):
    responses.get(API_URL, json={"attestations": [entry]})

    with pytest.raises(attestations.AttestationError, match="no attestation"):
        attestations.verify(DIGEST)
    assert len(responses.calls) == 1


@responses.activate
def test_a_bundle_at_its_address_that_isnt_one_counts_for_nothing(sigstore):
    responses.get(API_URL, json={"attestations": [{"bundle_url": "https://blobs.example/1.json.sn"}]})
    responses.get("https://blobs.example/1.json.sn", body=b"\xff\xff\xff\xff\xff\xff")

    with pytest.raises(attestations.AttestationError, match="no attestation"):
        attestations.verify(DIGEST)

    responses.replace(responses.GET, "https://blobs.example/1.json.sn", status=403)
    with pytest.raises(attestations.AttestationsUnavailableError):
        attestations.verify(DIGEST)


def test_snappy_unpacks_literals_and_copies_and_refuses_what_is_malformed():
    # "abcd" as a literal, then a copy of 8 bytes from 4 back (overlapping itself): "abcdabcdabcd".
    block = bytes([12, 3 << 2]) + b"abcd" + bytes([((8 - 4) << 2) | 1, 4])
    assert snappy.decompress(block, 100) == b"abcdabcdabcd"
    # A two-byte offset, and a literal whose length takes a byte of its own.
    long = bytes(range(70))
    assert snappy.decompress(bytes([74, 60 << 2, 69]) + long + bytes([(4 - 1) << 2 | 2, 70, 0]), 100) == long + long[:4]

    for wrong in (
        b"",
        bytes([12, 3 << 2]) + b"abcd",  # shorter than it says
        bytes([4, 3 << 2]) + b"ab",  # ends mid-literal
        bytes([4, 1, 9]),  # a copy from before the start
        bytes([0x80] * 6),  # no end to its length
    ):
        with pytest.raises(ValueError, match="block"):
            snappy.decompress(wrong, 100)
    with pytest.raises(ValueError, match="more than"):
        snappy.decompress(block, 11)


# --- whose certificate ----------------------------------------------------------------------------

_OID = "1.3.6.1.4.1.57264.1."
# Fulcio's extensions that only GitLab's policy reads: the runner's kind, what the run was for, the project's number.
_NUMBERS = {"runner": 11, "ref": 14, "project_id": 15}


def _certificate(signer=RELEASE, run=RELEASE, repository=REPO, issuer=ISSUER, **more):
    """Make a certificate as Fulcio gives a GitHub workflow: its SAN the signer, its extensions the run's claims.

    `more` is further extensions, by their number's name below.
    """
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([]))
        .issuer_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test")]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(minutes=10))
    )
    if signer is not None:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier(signer)]), critical=True
        )
    numbered = [(8, issuer), (12, repository), (18, run)]
    numbered += [(_NUMBERS[name], value) for name, value in more.items()]
    for number, value in numbered:
        if value is not None:
            extension = x509.UnrecognizedExtension(x509.ObjectIdentifier(f"{_OID}{number}"), asn1.encode_der(value))
            builder = builder.add_extension(extension, critical=False)
    return builder.sign(key, hashes.SHA256())


@pytest.mark.parametrize(
    "claims",
    [
        {},
        # A reusable workflow the release calls signs as itself, in a run that is the release's.
        {"signer": f"{REPO}/.github/workflows/bundle.yml@refs/heads/main"},
        {"signer": f"{REPO}/.github/workflows/wizard.yaml@refs/tags/v2.54.0", "run": RELEASE},
        # A release run by a tag's push.
        {"run": f"{REPO}/.github/workflows/release.yml@refs/tags/v2.54.0-beta"},
    ],
)
def test_the_release_workflow_and_what_it_calls_are_the_repositorys_own(claims):
    attestations._policy().verify(_certificate(**claims))


@pytest.mark.parametrize(
    "claims",
    [
        # Another repository's workflow, however it is named, and a fork's.
        {"signer": "https://github.com/someone/the-max-mix/.github/workflows/release.yml@refs/heads/main"},
        {"signer": f"{REPO}-fork/.github/workflows/release.yml@refs/heads/main"},
        {"repository": "https://github.com/someone/the-max-mix"},
        # A reusable workflow from elsewhere, called by the release.
        {"signer": "https://github.com/actions/shared/.github/workflows/attest.yml@refs/heads/main"},
        # One of the repository's workflows, but not in a release's run.
        {"run": f"{REPO}/.github/workflows/e2e.yml@refs/heads/main"},
        {"run": f"{REPO}/.github/workflows/release.yml.evil@refs/heads/main"},
        # The release workflow, but run from a branch other than main, or a pull request.
        {"run": f"{REPO}/.github/workflows/release.yml@refs/heads/feature"},
        {"run": f"{REPO}/.github/workflows/release.yml@refs/heads/main-not"},
        {"run": f"{REPO}/.github/workflows/release.yml@refs/pull/1/merge"},
        {"run": None},
        {"signer": None},
        {"signer": f"{REPO}/scripts/release.yml@refs/heads/main"},
        # Not GitHub Actions' token at all.
        {"issuer": "https://accounts.google.com"},
        {"issuer": None},
    ],
)
def test_any_other_signer_is_refused(claims):
    with pytest.raises(VerificationError):
        attestations._policy().verify(_certificate(**claims))


# --- the trust root -------------------------------------------------------------------------------


def test_the_trust_root_is_refreshed_or_else_the_copy_kept_is_used(monkeypatch):
    asked = []

    def production(*, offline=False):
        asked.append(offline)
        if not offline:
            msg = "the mirror is down"
            raise TUFError(msg)
        return "the copy kept"

    monkeypatch.setattr(attestations.Verifier, "production", staticmethod(production))

    assert attestations._verifier() == "the copy kept"
    assert asked == [False, True]


def test_with_no_trust_root_to_be_had_nothing_is_known_of_the_file(monkeypatch):
    def production(*, offline=False):
        msg = "nothing kept either"
        raise TUFError(msg)

    monkeypatch.setattr(attestations.Verifier, "production", staticmethod(production))

    with pytest.raises(attestations.AttestationsUnavailableError):
        attestations._verifier()


def test_a_real_bundle_is_parsed_by_sigstore_and_one_that_isnt_is_skipped():
    """Without the stand-ins: what GitHub lists that isn't a Sigstore bundle never verifies."""
    not_a_bundle = base64.b64encode(b"{}").decode()

    with responses.RequestsMock() as mocked:
        mocked.get(API_URL, json={"attestations": [{"bundle": {"dsseEnvelope": {"payload": not_a_bundle}}}]})
        verifier = FakeVerifier({})
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(attestations, "_verifier", lambda: verifier)
            with pytest.raises(attestations.AttestationError, match="none of"):
                attestations.verify(DIGEST)
    assert verifier.seen == []


# --- GitLab's signature of a file -----------------------------------------------------------------

FILE = b"the archive's bytes"
SIGNATURE = json.dumps({"which": "the pipeline's"}).encode()
PROJECT = "https://gitlab.com/vorkinn-group/the-max-mix"
PIPELINE = f"{PROJECT}//.gitlab-ci.yml@refs/tags/v3.25.0-beta"
REAL_SIGNATURE = Path(__file__).with_name("wizard-v3.25.0-beta.tar.gz.sigstore.json")


def _gitlab_certificate(**claims):
    """Make a certificate as Fulcio gives the-max-mix's pipeline in GitLab for a release's tag, but for `claims`."""
    own = {
        "signer": PIPELINE,
        "run": PIPELINE,
        "repository": PROJECT,
        "issuer": "https://gitlab.com",
        "runner": "self-hosted",
        "ref": "refs/tags/v3.25.0-beta",
        "project_id": "90978521",
    }
    return _certificate(**(own | claims))


def test_a_file_the_pipeline_signed_is_taken(sigstore):
    sigstore.answers["the pipeline's"] = None

    attestations.verify_signed(FILE, SIGNATURE)

    # The bundle was verified as a signature over the file's bytes, under the policy that names the project.
    [(file, bundle, policy)] = sigstore.seen
    assert (file, bundle) == (FILE, {"which": "the pipeline's"})
    policy.verify(_gitlab_certificate())
    with pytest.raises(VerificationError):
        policy.verify(_certificate())


@pytest.mark.parametrize("answer", [VerificationError("the digest doesn't match"), ValueError("not a signature")])
def test_a_signature_that_doesnt_hold_up_is_refused(sigstore, answer):
    sigstore.answers["the pipeline's"] = answer

    with pytest.raises(attestations.AttestationError, match="doesn't hold up"):
        attestations.verify_signed(FILE, SIGNATURE)


@pytest.mark.parametrize("signature", [b"", b"not json", b"{}", b'{"mediaType": "text/plain"}'])
def test_what_isnt_a_sigstore_bundle_is_refused_without_a_verifier(monkeypatch, signature):
    monkeypatch.setattr(attestations, "_verifier", lambda: pytest.fail("nothing to verify"))

    with pytest.raises(attestations.AttestationError, match="isn't a Sigstore bundle"):
        attestations.verify_signed(FILE, signature)


def test_with_no_trust_root_nothing_is_known_of_a_signed_file_either(monkeypatch):
    def unavailable():
        msg = "no trust root"
        raise attestations.AttestationsUnavailableError(msg)

    monkeypatch.setattr(attestations.Bundle, "from_json", staticmethod(json.loads))
    monkeypatch.setattr(attestations, "_verifier", unavailable)

    with pytest.raises(attestations.AttestationsUnavailableError):
        attestations.verify_signed(FILE, SIGNATURE)


@pytest.mark.parametrize(
    "claims",
    [
        {},
        # A stable release's tag, and a numbered beta's: a promoted file keeps its beta's signature.
        {"signer": f"{PROJECT}//.gitlab-ci.yml@refs/tags/v3.25.0", "ref": "refs/tags/v3.25.0"},
        {"run": f"{PROJECT}//.gitlab-ci.yml@refs/tags/v3.25.0-beta.2", "ref": "refs/tags/v3.25.0-beta.2"},
    ],
)
def test_the_projects_pipeline_at_a_releases_tag_is_its_own(claims):
    attestations._gitlab_policy().verify(_gitlab_certificate(**claims))


@pytest.mark.parametrize(
    "claims",
    [
        # Another project's pipeline, however it is named, and a fork's.
        {"signer": "https://gitlab.com/someone/the-max-mix//.gitlab-ci.yml@refs/tags/v3.25.0-beta"},
        {"signer": f"{PROJECT}-fork//.gitlab-ci.yml@refs/tags/v3.25.0-beta"},
        {"repository": "https://gitlab.com/someone/the-max-mix"},
        {"run": "https://gitlab.com/someone/the-max-mix//.gitlab-ci.yml@refs/tags/v3.25.0-beta"},
        # The project's path, but not the project: one that took the path after it was given up.
        {"project_id": "90978522"},
        {"project_id": None},
        # Another pipeline file of the project's, or one that only starts like it.
        {"signer": f"{PROJECT}//.gitlab/ci/release.yml@refs/tags/v3.25.0-beta"},
        {"run": f"{PROJECT}//ci/.gitlab-ci.yml@refs/tags/v3.25.0-beta"},
        {"signer": f"{PROJECT}//.gitlab-ci.yml.evil@refs/tags/v3.25.0-beta"},
        {"signer": f"{PROJECT}/.gitlab-ci.yml@refs/tags/v3.25.0-beta"},
        # A branch, a merge request, and a tag that isn't a release's.
        {"signer": f"{PROJECT}//.gitlab-ci.yml@refs/heads/main"},
        {"run": f"{PROJECT}//.gitlab-ci.yml@refs/heads/main"},
        {"ref": "refs/heads/main"},
        {"ref": "refs/merge-requests/1/head"},
        {"signer": f"{PROJECT}//.gitlab-ci.yml@refs/tags/approve/v3.25.0-beta"},
        {"ref": "refs/tags/v3.25.0-rc1"},
        {"ref": "refs/tags/v3.25.0-beta\n"},
        {"ref": None},
        {"run": None},
        {"signer": None},
        # One of GitLab's own runners, which the project's jobs never run on.
        {"runner": "gitlab-hosted"},
        {"runner": None},
        # Not GitLab.com's token: GitHub's, or another GitLab's.
        {"issuer": ISSUER},
        {"issuer": "https://gitlab.example.com"},
        {"issuer": None},
    ],
)
def test_any_other_pipeline_is_refused(claims):
    with pytest.raises(VerificationError):
        attestations._gitlab_policy().verify(_gitlab_certificate(**claims))


def test_githubs_release_workflow_isnt_gitlabs_pipeline_nor_the_other_way_round():
    with pytest.raises(VerificationError):
        attestations._gitlab_policy().verify(_certificate())
    with pytest.raises(VerificationError):
        attestations._policy().verify(_gitlab_certificate())


def test_the_certificate_of_a_signature_the_pipeline_made_is_its_own():
    """Fulcio's real certificate for the-max-mix's v3.25.0-beta in GitLab, so the policy reads what Fulcio writes."""
    certificate = Bundle.from_json(REAL_SIGNATURE.read_bytes()).signing_certificate

    attestations._gitlab_policy().verify(certificate)
    with pytest.raises(VerificationError):
        attestations._policy().verify(certificate)
