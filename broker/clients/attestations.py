"""Whether a file was built by the-max-mix's own release: GitHub's artifact attestations, and GitLab's signatures.

The-max-mix's release attests each phone wizard bundle it publishes (actions/attest-build-provenance): a Sigstore
bundle, kept by GitHub and served by digest, whose certificate says which repository and workflow signed it and whose
signed statement names the file's SHA-256. `verify` fetches the attestations of a digest from GitHub's API (public for
a public repository: no token) and takes the file only if one of them holds up:

- the bundle verifies against Sigstore's public-good trust root (the certificate chain, the transparency log's entry,
  the signature over the statement), which the `sigstore` library does;
- the certificate was issued to GitHub Actions for REPOSITORY, to a workflow of that repository run by its RELEASE
  workflow (the workflow itself, or a reusable workflow it calls);
- the statement is a SLSA provenance whose subject has the file's digest.

A stable release carries the bytes of the beta it was promoted from, so the beta's attestation, found by digest,
verifies it.

The-max-mix's release is also built in GitLab, by the pipeline of its mirror there, which signs the bundle it builds
as itself (cosign sign-blob, with the job's GitLab id token): a Sigstore bundle again, but a plain signature over the
file's bytes, and one GitLab doesn't keep, so the release carries it beside the file. `verify_signed` takes a file
with such a signature only if:

- the bundle verifies against the same trust root, as a signature over the file;
- the certificate was issued to GitLab.com's CI for GITLAB_PROJECT, by its number as well as its path (a path can be
  given up and taken by someone else; a number can't), to its own pipeline file, .gitlab-ci.yml;
- the pipeline ran for a release's tag (v1.2.3 or a beta of it), on a runner of the project's own. That the tag was
  one only a maintainer can make is the project's to see to (its protected tags): the certificate doesn't say.

Which tag isn't checked against the release asked for: a stable release's file was signed for its beta's tag.
"""

import json
import logging
import re
from typing import Any

import requests
from cryptography.hazmat import asn1
from cryptography.x509 import Certificate, ExtensionNotFound, SubjectAlternativeName, UniformResourceIdentifier
from cryptography.x509.oid import ObjectIdentifier
from sigstore.errors import Error as SigstoreError
from sigstore.errors import VerificationError
from sigstore.models import Bundle
from sigstore.verify import Verifier, policy

from broker.clients import snappy

logger = logging.getLogger(__name__)

REPOSITORY = "nvor-labs/the-max-mix"
REPOSITORY_URL = f"https://github.com/{REPOSITORY}"
# The workflow a release runs from. A reusable workflow it calls signs as itself, with this one as the run's.
RELEASE_WORKFLOW = ".github/workflows/release.yml"
ISSUER = "https://token.actions.githubusercontent.com"
API_BASE = "https://api.github.com"
TIMEOUT = 10

# The-max-mix's mirror on GitLab.com, whose pipeline builds the release too: its path, and the number GitLab gave it.
GITLAB = "https://gitlab.com"
GITLAB_PROJECT = "vorkinn-group/the-max-mix"
GITLAB_PROJECT_ID = "90978521"
GITLAB_PROJECT_URL = f"{GITLAB}/{GITLAB_PROJECT}"
# A runner the project registered itself, as GitLab names it, and not one of GitLab's own.
GITLAB_RUNNER = "self-hosted"

STATEMENT_TYPE = "application/vnd.in-toto+json"
PROVENANCE = "https://slsa.dev/provenance/v1"
# The largest bundle read from a `bundle_url`, packed or unpacked: one is about 10 kB.
MAX_BUNDLE = 1024 * 1024
# How many of a digest's attestations are looked at: a release makes one, and a promotion at most one more.
MOST_ATTESTATIONS = 10

# The certificate's "build config URI": the top-level workflow of the run, as <repository>/<path>@<ref>.
_BUILD_CONFIG_URI = ObjectIdentifier("1.3.6.1.4.1.57264.1.18")
# The certificate's identity (its SAN): the workflow that asked for it, one of the repository's own, at any ref.
_SIGNER = re.compile(rf"^{re.escape(REPOSITORY_URL)}/\.github/workflows/[A-Za-z0-9._-]+\.ya?ml@refs/.+$")
# The run's workflow, the release, as a tag's push runs it or as it is run by hand from main.
_RELEASE = re.compile(rf"^{re.escape(REPOSITORY_URL)}/{re.escape(RELEASE_WORKFLOW)}@refs/(tags/.+|heads/main)$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

# The certificate's "source repository ref": what the pipeline ran for.
_SOURCE_REF = ObjectIdentifier("1.3.6.1.4.1.57264.1.14")
# A release's tag, as wizard_bundles.TAG has it.
_RELEASE_TAG = r"refs/tags/v\d+\.\d+\.\d+(-beta(\.\d+)?)?"
_GITLAB_REF = re.compile(rf"^{_RELEASE_TAG}$")
# GitLab's pipeline file at such a tag: the certificate's identity, and the run's. The two slashes are GitLab's own,
# between the project's path and the file's.
_GITLAB_PIPELINE = re.compile(rf"^{re.escape(GITLAB_PROJECT_URL)}//\.gitlab-ci\.yml@{_RELEASE_TAG}$")


class AttestationError(Exception):
    """The file has no attestation that holds up: it wasn't built by the release workflow, as far as can be shown."""


class AttestationsUnavailableError(Exception):
    """GitHub (or Sigstore's trust root) couldn't be asked just now: nothing is known about the file either way."""


class _OwnWorkflow:
    """A sigstore verification policy: the certificate is one of REPOSITORY's workflows', run by its release."""

    def verify(self, cert: Certificate) -> None:
        """Raise sigstore's VerificationError unless the signer and the run's workflow are the repository's own."""
        if not any(_SIGNER.fullmatch(identity) for identity in _identities(cert)):
            msg = "the signer isn't a workflow of the repository"
            raise VerificationError(msg)
        try:
            run = cert.extensions.get_extension_for_oid(_BUILD_CONFIG_URI).value
        except ExtensionNotFound:
            msg = "the certificate doesn't say which workflow ran"
            raise VerificationError(msg) from None
        if not _RELEASE.fullmatch(_text(run.value)):  # ty: ignore[missing-attribute] -- an unrecognised extension
            msg = "the run wasn't the release workflow's"
            raise VerificationError(msg)


class _OwnPipeline:
    """A sigstore verification policy: the certificate is GITLAB_PROJECT's pipeline file's, run for a release's tag."""

    def verify(self, cert: Certificate) -> None:
        """Raise sigstore's VerificationError unless the signer and the run are the project's pipeline at a tag."""
        if not any(_GITLAB_PIPELINE.fullmatch(identity) for identity in _identities(cert)):
            msg = "the signer isn't the project's pipeline at a release's tag"
            raise VerificationError(msg)
        if not _GITLAB_PIPELINE.fullmatch(_extension(cert, _BUILD_CONFIG_URI)):
            msg = "the run wasn't the project's pipeline's at a release's tag"
            raise VerificationError(msg)
        if not _GITLAB_REF.fullmatch(_extension(cert, _SOURCE_REF)):
            msg = "the pipeline didn't run for a release's tag"
            raise VerificationError(msg)


def _extension(cert: Certificate, oid: ObjectIdentifier) -> str:
    """Return one of Fulcio's extensions as text, or "" for one the certificate doesn't have."""
    try:
        return _text(cert.extensions.get_extension_for_oid(oid).value.value)  # ty: ignore[missing-attribute]
    except ExtensionNotFound:
        return ""


def _identities(cert: Certificate) -> list[str]:
    try:
        names = cert.extensions.get_extension_for_class(SubjectAlternativeName).value
    except ExtensionNotFound:
        return []
    return names.get_values_for_type(UniformResourceIdentifier)


def _text(der: bytes) -> str:
    """Return a Fulcio extension's value, which is a DER UTF8String."""
    try:
        return asn1.decode_der(str, der)
    except ValueError:
        return ""


def _policy() -> policy.VerificationPolicy:
    return policy.AllOf(
        [
            policy.OIDCIssuerV2(ISSUER),
            policy.OIDCSourceRepositoryURI(REPOSITORY_URL),
            _OwnWorkflow(),
        ]
    )


def _gitlab_policy() -> policy.VerificationPolicy:
    return policy.AllOf(
        [
            policy.OIDCIssuerV2(GITLAB),
            policy.OIDCSourceRepositoryURI(GITLAB_PROJECT_URL),
            policy.OIDCSourceRepositoryIdentifier(GITLAB_PROJECT_ID),
            policy.OIDCRunnerEnvironment(GITLAB_RUNNER),
            _OwnPipeline(),
        ]
    )


def _verifier() -> Verifier:
    """Return a verifier with Sigstore's public-good trust root, refreshed if it can be, else as last kept."""
    try:
        return Verifier.production()
    except SigstoreError:
        logger.warning("Sigstore's trust root couldn't be refreshed; using the copy kept")
    try:
        return Verifier.production(offline=True)
    except SigstoreError as error:
        raise AttestationsUnavailableError(str(error)) from error


def _fetch(digest: str) -> list[dict[str, Any]]:
    """Return the Sigstore bundles GitHub has for a SHA-256 digest in REPOSITORY, as JSON objects.

    The build provenances only: GitHub's own attestation of a release (signed by GitHub, not by a workflow) says
    nothing of who built the file.
    """
    try:
        response = requests.get(
            f"{API_BASE}/repos/{REPOSITORY}/attestations/sha256:{digest}",
            params={"per_page": MOST_ATTESTATIONS, "predicate_type": PROVENANCE},
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            timeout=TIMEOUT,
        )
    except requests.RequestException as error:
        raise AttestationsUnavailableError(type(error).__name__) from error
    if response.status_code == requests.codes.not_found:
        return []
    if response.status_code != requests.codes.ok:
        # 403 and 429 are the rate limit (60 an hour without a token, by address); a 5xx is GitHub's own trouble.
        msg = f"GitHub answered {response.status_code}"
        raise AttestationsUnavailableError(msg)
    try:
        listed = response.json()["attestations"][:MOST_ATTESTATIONS]
        return [bundle for entry in listed if (bundle := _bundle(entry)) is not None]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        msg = "GitHub's answer wasn't a list of attestations"
        raise AttestationsUnavailableError(msg) from error


def _bundle(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Return one listed attestation's bundle: in the answer itself, or at its `bundle_url`, Snappy-compressed.

    GitHub sends the newer ones both ways and its older ones only by address. None for one with neither.
    """
    inline = entry.get("bundle")
    if isinstance(inline, dict):
        return inline
    url = entry.get("bundle_url")
    if not isinstance(url, str) or not url.startswith("https://"):
        return None
    try:
        # The address is GitHub's own blob store's, which answers itself.
        with requests.get(url, timeout=TIMEOUT, stream=True, allow_redirects=False) as response:
            if response.status_code != requests.codes.ok:
                msg = f"GitHub answered {response.status_code} for a bundle"
                raise AttestationsUnavailableError(msg)
            packed = response.raw.read(MAX_BUNDLE + 1, decode_content=True)
    except requests.RequestException as error:
        raise AttestationsUnavailableError(type(error).__name__) from error
    if len(packed) > MAX_BUNDLE:
        return None
    try:
        bundle = json.loads(snappy.decompress(packed, MAX_BUNDLE))
    except ValueError:
        return None
    return bundle if isinstance(bundle, dict) else None


def _attests(statement: bytes, digest: str) -> bool:
    """Whether a signed in-toto statement is a SLSA provenance with `digest` among its subjects."""
    try:
        parsed = json.loads(statement)
        subjects = parsed["subject"]
        return parsed["predicateType"] == PROVENANCE and any(
            subject["digest"].get("sha256") == digest for subject in subjects
        )
    except ValueError, KeyError, TypeError, AttributeError:
        return False


def verify(digest: str) -> None:
    """Take a file by its SHA-256 (hex) only if the release workflow attested it.

    Raises AttestationError if no attestation of it holds up, and AttestationsUnavailableError if GitHub or the trust
    root couldn't be asked.
    """
    if not _SHA256.fullmatch(digest):
        msg = "not a SHA-256 digest"
        raise AttestationError(msg)
    bundles = _fetch(digest)
    if not bundles:
        msg = "GitHub has no attestation of the file"
        raise AttestationError(msg)
    verifier = _verifier()
    checks = _policy()
    for raw in bundles:
        try:
            kind, statement = verifier.verify_dsse(Bundle.from_json(json.dumps(raw)), checks)
        except (SigstoreError, ValueError) as error:
            logger.info("An attestation of %s didn't verify: %s", digest, error)
            continue
        if kind == STATEMENT_TYPE and _attests(statement, digest):
            return
        logger.warning("A verified attestation of %s is of something else", digest)
    msg = "none of the file's attestations holds up"
    raise AttestationError(msg)


def verify_signed(file: bytes, signature: bytes) -> None:
    """Take a file only if `signature`, a Sigstore bundle, is GitLab's release pipeline's signature over its bytes.

    Raises AttestationError if it isn't, and AttestationsUnavailableError if the trust root couldn't be had.
    """
    try:
        bundle = Bundle.from_json(signature)
    except (SigstoreError, ValueError) as error:
        msg = "the signature isn't a Sigstore bundle"
        raise AttestationError(msg) from error
    verifier = _verifier()
    try:
        verifier.verify_artifact(file, bundle, _gitlab_policy())
    except (SigstoreError, ValueError) as error:
        logger.info("A signature didn't verify: %s", error)
        msg = "the file's signature doesn't hold up"
        raise AttestationError(msg) from error
