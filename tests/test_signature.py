"""Signature verifier tests.

The ones that matter: a digest verifies only when the fleet key signed a payload
naming that exact digest, that repository and that publishing repo, and every
other shape (unsigned, wrong key, another digest, another repository, junk)
is refused rather than waved through.
"""

from __future__ import annotations

import base64
import hashlib
import json

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from deployer.oci import OciError
from deployer.signature import (
    FLEET_PUBLIC_KEY,
    SIGNATURE_ANNOTATION,
    SIMPLE_SIGNING,
    SignatureError,
    SignatureVerifier,
)

IMAGE = "quay.io/crunchtools/acquacotta"
REPO = "crunchtools/acquacotta"
TARGET = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
SIG_TAG = "sha256-" + "a" * 64 + ".sig"

KEY = ec.generate_private_key(ec.SECP256R1())
STRANGER = ec.generate_private_key(ec.SECP256R1())


def pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def sha(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def payload(
    digest: str = TARGET,
    reference: str = IMAGE,
    optional: dict[str, str] | None = None,
) -> bytes:
    doc = {
        "critical": {
            "identity": {"docker-reference": reference},
            "image": {"docker-manifest-digest": digest},
            "type": "cosign container image signature",
        },
        "optional": {"repo": REPO} if optional is None else optional,
    }
    return json.dumps(doc).encode()


def sign(content: bytes, key: ec.EllipticCurvePrivateKey = KEY) -> str:
    return base64.b64encode(key.sign(content, ec.ECDSA(hashes.SHA256()))).decode()


class FakeReader:
    """A registry holding a few manifests by reference and blobs by digest."""

    def __init__(self) -> None:
        self.manifests: dict[str, bytes] = {}
        self.blobs: dict[str, bytes] = {}
        self.error: OciError | None = None

    def add_signature(self, *layers: tuple[bytes, str | None], tag: str = SIG_TAG) -> None:
        """Publish a ``.sig`` manifest with one layer per ``(payload, signature)``."""
        entries: list[dict[str, object]] = []
        for content, signature in layers:
            self.blobs[sha(content)] = content
            entry: dict[str, object] = {
                "mediaType": SIMPLE_SIGNING,
                "digest": sha(content),
                "size": len(content),
            }
            if signature is not None:
                entry["annotations"] = {SIGNATURE_ANNOTATION: signature}
            entries.append(entry)
        self.manifests[tag] = json.dumps({"schemaVersion": 2, "layers": entries}).encode()

    async def manifest_bytes(self, image: str, reference: str) -> tuple[str, bytes] | None:
        if self.error:
            raise self.error
        content = self.manifests.get(reference)
        return None if content is None else (sha(content), content)

    async def blob(self, image: str, digest: str) -> bytes:
        if self.error:
            raise self.error
        if digest not in self.blobs:
            raise OciError(f"no blob {digest}")
        return self.blobs[digest]


def signed(content: bytes, key: ec.EllipticCurvePrivateKey = KEY) -> FakeReader:
    fake = FakeReader()
    fake.add_signature((content, sign(content, key)))
    return fake


async def refused(fake: FakeReader, fragment: str = "carries no valid") -> None:
    with pytest.raises(SignatureError, match=fragment):
        await SignatureVerifier(fake, key=pem(KEY)).verify(IMAGE, TARGET, REPO)


async def test_a_valid_signature_passes() -> None:
    await SignatureVerifier(signed(payload()), key=pem(KEY)).verify(IMAGE, TARGET, REPO)


async def test_an_unsigned_digest_is_refused() -> None:
    await refused(FakeReader(), "is not signed")


async def test_a_signature_by_another_key_is_refused() -> None:
    await refused(signed(payload(), STRANGER), "did not make")


async def test_a_signature_for_another_publishing_repo_is_refused() -> None:
    await refused(signed(payload(optional={"repo": "crunchtools/other"})), "repo='crunchtools/other'")


async def test_a_signature_with_no_repo_annotation_is_refused() -> None:
    await refused(signed(payload(optional={})), "repo=None")


async def test_a_signature_for_another_digest_is_refused() -> None:
    await refused(signed(payload(digest=OTHER)), "another digest")


async def test_a_signature_for_another_repository_is_refused() -> None:
    await refused(signed(payload(reference="quay.io/crunchtools/mcp-nagios")), "another repository")


async def test_a_reference_with_a_tag_or_digest_is_still_this_repository() -> None:
    for reference in (f"{IMAGE}:latest", f"{IMAGE}@{TARGET}", f"{IMAGE}:v1@{TARGET}"):
        await SignatureVerifier(signed(payload(reference=reference)), key=pem(KEY)).verify(
            IMAGE, TARGET, REPO
        )


async def test_a_registry_port_is_not_mistaken_for_a_tag() -> None:
    fake = signed(payload(reference="localhost:5000/x"))
    with pytest.raises(SignatureError, match="another repository"):
        await SignatureVerifier(fake, key=pem(KEY)).verify(IMAGE, TARGET, REPO)


async def test_one_good_layer_among_bad_ones_passes() -> None:
    good = payload()
    fake = FakeReader()
    fake.add_signature(
        (payload(digest=OTHER), sign(payload(digest=OTHER))),
        (good, sign(good, STRANGER)),
        (b"not json", "!!!"),
        (good, sign(good)),
    )
    await SignatureVerifier(fake, key=pem(KEY)).verify(IMAGE, TARGET, REPO)


async def test_a_layer_that_is_not_a_simple_signing_payload_is_skipped() -> None:
    content = payload()
    fake = signed(content)
    manifest = json.loads(fake.manifests[SIG_TAG])
    manifest["layers"].insert(0, {"mediaType": "text/plain", "digest": sha(b"x")})
    manifest["layers"].insert(0, "junk")
    fake.manifests[SIG_TAG] = json.dumps(manifest).encode()
    await SignatureVerifier(fake, key=pem(KEY)).verify(IMAGE, TARGET, REPO)


async def test_a_layer_without_a_signature_annotation_is_refused() -> None:
    fake = FakeReader()
    fake.add_signature((payload(), None))
    await refused(fake, "no signature annotation")


async def test_garbled_base64_is_refused() -> None:
    fake = FakeReader()
    fake.add_signature((payload(), "not base64 at all!"))
    await refused(fake, "not base64")


async def test_a_signed_payload_that_is_not_json_is_refused() -> None:
    junk = b"this is not json"
    await refused(signed(junk), "not JSON")


@pytest.mark.parametrize(
    "doc",
    [
        b"[]",
        b'{"critical": []}',
        b'{"critical": {"type": "something else"}}',
    ],
)
async def test_a_signed_payload_of_the_wrong_shape_is_refused(doc: bytes) -> None:
    await refused(signed(doc), "not a container image signature")


@pytest.mark.parametrize("manifest", [b"not json", b"[]", b"{}", b'{"layers": "x"}', b'{"layers": []}'])
async def test_a_signature_manifest_without_usable_layers_is_refused(manifest: bytes) -> None:
    fake = FakeReader()
    fake.manifests[SIG_TAG] = manifest
    await refused(fake, "is not JSON" if manifest == b"not json" else "carries no valid")


async def test_an_unreadable_payload_blob_is_refused() -> None:
    fake = signed(payload())
    fake.blobs.clear()
    await refused(fake, "unreadable payload")


async def test_a_registry_error_reading_the_signature_is_a_signature_error() -> None:
    fake = FakeReader()
    fake.error = OciError("down")
    await refused(fake, "cannot read the signature")


async def test_resolve_gives_the_digest_or_none() -> None:
    fake = FakeReader()
    fake.manifests["latest"] = b'{"x": 1}'
    verifier = SignatureVerifier(fake, key=pem(KEY))
    assert await verifier.resolve(IMAGE, "latest") == sha(b'{"x": 1}')
    assert await verifier.resolve(IMAGE, "missing") is None


async def test_a_registry_error_resolving_a_tag_is_a_signature_error() -> None:
    fake = FakeReader()
    fake.error = OciError("down")
    with pytest.raises(SignatureError, match="cannot resolve"):
        await SignatureVerifier(fake, key=pem(KEY)).resolve(IMAGE, "latest")


def test_the_shipped_fleet_key_loads() -> None:
    assert SignatureVerifier(FakeReader(), key=FLEET_PUBLIC_KEY)
    assert SignatureVerifier(FakeReader())


def test_a_key_that_is_not_ecdsa_is_refused() -> None:
    from cryptography.hazmat.primitives.asymmetric import ed25519

    key = (
        ed25519.Ed25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )
    with pytest.raises(SignatureError, match="not an ECDSA"):
        SignatureVerifier(FakeReader(), key=key)
