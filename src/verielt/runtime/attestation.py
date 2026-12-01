import base64
import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from verielt.errors import KeyFileError
from verielt.evidence import (
    EvidenceBundle,
    EvidencePayload,
    SignatureBlock,
    canonical_payload_bytes,
)

PRIVATE_KEY_NAME = "producer.key"
PUBLIC_KEY_NAME = "producer.pub"


@dataclass(frozen=True)
class KeyInfo:
    key_id: str
    private_path: Path
    public_path: Path


def key_id_for(public_key: Ed25519PublicKey) -> str:
    raw = public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()


def public_key_pem(public_key: Ed25519PublicKey) -> str:
    return public_key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode("ascii")


def generate_keypair(out_dir: Path) -> KeyInfo:
    out_dir = Path(out_dir)
    try:
        return _generate_keypair(out_dir)
    except OSError as exc:
        raise KeyFileError(f"{out_dir}: cannot write the key pair: {exc}") from exc


def _generate_keypair(out_dir: Path) -> KeyInfo:
    private_path = out_dir / PRIVATE_KEY_NAME
    public_path = out_dir / PUBLIC_KEY_NAME
    for path in (private_path, public_path):
        if path.exists():
            raise KeyFileError(f"{path}: already exists; refusing to overwrite")
    out_dir.mkdir(parents=True, exist_ok=True)
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    _write_new(private_path, private_pem, 0o600)
    _write_new(public_path, public_key_pem(private_key.public_key()).encode("ascii"), 0o644)
    return KeyInfo(key_id_for(private_key.public_key()), private_path, public_path)


def _write_new(path: Path, data: bytes, mode: int) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    except FileExistsError as exc:
        raise KeyFileError(f"{path}: already exists; refusing to overwrite") from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _read_key_file(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError as exc:
        raise KeyFileError(f"{path}: cannot read key file: {exc.strerror}") from exc


def load_private_key(path: Path) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(_read_key_file(path), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise KeyFileError(f"{path}: not an unencrypted PEM private key") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise KeyFileError(f"{path}: not an Ed25519 private key")
    return key


def load_public_key(path: Path) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(_read_key_file(path))
    except (ValueError, UnsupportedAlgorithm) as exc:
        raise KeyFileError(f"{path}: not a PEM public key") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise KeyFileError(f"{path}: not an Ed25519 public key")
    return key


def sign_payload(payload: EvidencePayload, private_key: Ed25519PrivateKey) -> EvidenceBundle:
    message = canonical_payload_bytes(payload.model_dump(mode="json"))
    public_key = private_key.public_key()
    return EvidenceBundle(
        schema_version="verielt-evidence/v1",
        payload=payload,
        signature=SignatureBlock(
            algorithm="Ed25519",
            key_id=key_id_for(public_key),
            public_key_pem=public_key_pem(public_key),
            signature_b64=base64.b64encode(private_key.sign(message)).decode("ascii"),
        ),
    )


def verify_bundle_signature(
    bundle: EvidenceBundle, public_key: Ed25519PublicKey, raw_payload: Mapping[str, Any]
) -> bool:
    try:
        signature = base64.b64decode(bundle.signature.signature_b64, validate=True)
        public_key.verify(signature, canonical_payload_bytes(raw_payload))
    except Exception:
        return False
    return True
