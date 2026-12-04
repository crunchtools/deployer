"""Verifying the fleet's cosign signature on an image digest, without cosign.

The deployer image carries no cosign binary (and no package manager to get
one), so the check is done here, against the one signature shape the fleet
writes. sdlc's ``promote`` signs every image it publishes with the fleet key,
``--tlog-upload=false`` and cosign's legacy format, so the signature lives in
the registry at ``<repo>:sha256-<hex>.sig``: an OCI manifest whose layers are
"simple signing" payloads, each carrying an ECDSA signature over its bytes in
the ``dev.cosignproject.cosign/signature`` annotation. The payload names the
signed manifest digest and carries the ``-a`` annotations in ``optional``.

A digest verifies when at least one layer of that manifest:

- is signed by :data:`FLEET_PUBLIC_KEY` (P-256, SHA-256, DER signature),
- names that exact digest in ``critical.image.docker-manifest-digest``,
- names the image's repository in ``critical.identity.docker-reference``, and
- carries ``repo=<the publishing repo>`` in ``optional``.

Those are the rules ``cosign verify --insecure-ignore-tlog --key fleet.pub
-a repo=<repo>`` applies, which is what sdlc's ``verify_parent`` runs on a
fleet parent image, plus the identity check, which cosign leaves to policy.
There is no transparency log to consult: the fleet signs without one.
"""

from __future__ import annotations

import base64
import binascii
import json
from typing import Any, Final, Protocol

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_public_key

from .oci import OciError

__all__ = ["FLEET_PUBLIC_KEY", "ManifestReader", "SignatureError", "SignatureVerifier"]

#: The fleet's cosign key, public half. The same PEM sdlc verifies with
#: (sdlc_jobs/_core.py ``FLEET_PUBLIC_KEY``); a rotation changes both.
FLEET_PUBLIC_KEY: Final = b"""-----BEGIN PUBLIC KEY-----
MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE5TlIf0f5VMBaCLJGtmh9fL3C/xYM
nHVNg0KnBqqs/x+WThX8zEKaGmiZ2SM5336mPfJKZl68/lXBnoWlU0E9Tg==
-----END PUBLIC KEY-----
"""

SIMPLE_SIGNING: Final = "application/vnd.dev.cosign.simplesigning.v1+json"
SIGNATURE_ANNOTATION: Final = "dev.cosignproject.cosign/signature"
PAYLOAD_TYPE: Final = "cosign container image signature"


class SignatureError(Exception):
    """The digest is unsigned, or nothing that signs it passes. Never deploy it."""


class ManifestReader(Protocol):
    """The registry reads verification needs: :class:`deployer.oci.RegistryReader`."""

    async def manifest_bytes(self, image: str, reference: str) -> tuple[str, bytes] | None:
        """The digest and bytes of the manifest ``reference`` names, or None when it is absent."""
        ...

    async def blob(self, image: str, digest: str) -> bytes:
        """The blob ``digest`` names, checked against it; OciError when unreadable or mismatched."""
        ...


class SignatureVerifier:
    """Resolves a tag to a digest and verifies the fleet's signature on it."""

    def __init__(self, reader: ManifestReader, key: bytes = FLEET_PUBLIC_KEY) -> None:
        public = load_pem_public_key(key)
        if not isinstance(public, ec.EllipticCurvePublicKey):
            raise SignatureError("the verification key is not an ECDSA public key")
        self._reader = reader
        self._key = public

    async def resolve(self, image: str, tag: str) -> str | None:
        """The digest ``image:tag`` names in the registry now, or None if no such tag."""
        try:
            found = await self._reader.manifest_bytes(image, tag)
        except OciError as exc:
            raise SignatureError(f"cannot resolve {image}:{tag}: {exc}") from None
        return found[0] if found else None

    async def verify(self, image: str, digest: str, repo: str) -> None:
        """Raise :class:`SignatureError` unless the fleet key signed ``image@digest`` for ``repo``."""
        where = f"{image}@{digest}"
        algorithm, _, hexpart = digest.partition(":")
        try:
            found = await self._reader.manifest_bytes(image, f"{algorithm}-{hexpart}.sig")
        except OciError as exc:
            raise SignatureError(f"cannot read the signature of {where}: {exc}") from None
        if found is None:
            raise SignatureError(f"{where} is not signed: the registry has no {algorithm}-{hexpart}.sig")
        try:
            manifest = json.loads(found[1])
        except ValueError:
            raise SignatureError(f"the signature manifest of {where} is not JSON") from None
        layers = manifest.get("layers") if isinstance(manifest, dict) else None
        reasons: list[str] = []
        for layer in layers if isinstance(layers, list) else []:
            reason = await self._layer(image, digest, repo, layer)
            if reason is None:
                return
            reasons.append(reason)
        why = "; ".join(reasons) or "no signature layers"
        raise SignatureError(f"{where} carries no valid fleet signature for {repo}: {why}")

    async def _layer(self, image: str, digest: str, repo: str, layer: Any) -> str | None:
        """None when this layer is a valid signature; otherwise why it is not."""
        if not isinstance(layer, dict) or layer.get("mediaType") != SIMPLE_SIGNING:
            return "a layer that is not a simple-signing payload"
        annotations = layer.get("annotations")
        encoded = annotations.get(SIGNATURE_ANNOTATION) if isinstance(annotations, dict) else None
        blob_digest = layer.get("digest")
        if not isinstance(encoded, str) or not isinstance(blob_digest, str):
            return "a layer with no signature annotation"
        try:
            signature = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return "a signature that is not base64"
        try:
            payload = await self._reader.blob(image, blob_digest)
        except OciError as exc:
            return f"an unreadable payload ({exc})"
        # Signature first, then content: an unsigned payload says nothing.
        try:
            self._key.verify(signature, payload, ec.ECDSA(hashes.SHA256()))
        except InvalidSignature:
            return "a signature the fleet key did not make"
        return _payload_problem(payload, image, digest, repo)


def _payload_problem(payload: bytes, image: str, digest: str, repo: str) -> str | None:
    """None when a signed payload is for this image, this digest and this repo."""
    try:
        doc = json.loads(payload)
    except ValueError:
        return "a signed payload that is not JSON"
    critical = doc.get("critical") if isinstance(doc, dict) else None
    optional = doc.get("optional") if isinstance(doc, dict) else None
    if not isinstance(critical, dict) or critical.get("type") != PAYLOAD_TYPE:
        return "a signed payload that is not a container image signature"
    signed = critical.get("image")
    signed_digest = signed.get("docker-manifest-digest") if isinstance(signed, dict) else None
    if signed_digest != digest:
        return f"a signature for {signed_digest!r}, another digest"
    identity = critical.get("identity")
    reference = identity.get("docker-reference") if isinstance(identity, dict) else None
    if not isinstance(reference, str) or _repository(reference) != image:
        return f"a signature for {reference!r}, another repository"
    signed_repo = optional.get("repo") if isinstance(optional, dict) else None
    if signed_repo != repo:
        return f"a signature with repo={signed_repo!r}, not {repo}"
    return None


def _repository(reference: str) -> str:
    """``registry/path`` with any tag or digest dropped."""
    name = reference.partition("@")[0]
    head, sep, tail = name.rpartition(":")
    return head if sep and "/" not in tail else name
