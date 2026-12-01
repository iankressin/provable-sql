import base64
import importlib.util
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from verielt import generate_keypair, run_pipeline, write_policy
from verielt.evidence import canonical_payload_bytes
from verielt.runtime.attestation import KeyInfo, key_id_for, load_private_key, public_key_pem
from verielt.runtime.layout import ArtifactPaths, run_artifacts
from verielt.runtime.wap_runner import RunResult

FIXED_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
EXAMPLE_SOURCE = Path(__file__).resolve().parents[1] / "examples" / "ecommerce_revenue"
# Each would name a folder outside the publish folder, or no folder at all.
BAD_PRODUCT_NAMES = [
    pytest.param("../escape", id="parent path"),
    pytest.param("..", id="dot dot"),
    pytest.param(".", id="dot"),
    pytest.param("a/b", id="slash"),
    pytest.param("a\\b", id="backslash"),
    pytest.param("/tmp/escape", id="absolute"),
    pytest.param("", id="empty"),
    pytest.param("a" * 129, id="129 characters"),
    pytest.param("a\x00b", id="NUL"),
    pytest.param("mart\n", id="trailing newline"),
]


def _load_make_data() -> Callable[..., None]:
    spec = importlib.util.spec_from_file_location("make_data", EXAMPLE_SOURCE / "make_data.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    make_data: Callable[..., None] = module.make_data
    return make_data


make_data = _load_make_data()


@pytest.fixture
def example_dir(tmp_path: Path) -> Path:
    target = tmp_path / "ecommerce_revenue"
    shutil.copytree(EXAMPLE_SOURCE, target, ignore=shutil.ignore_patterns("data", "__pycache__"))
    make_data(target)
    return target


@pytest.fixture
def contract_path(example_dir: Path) -> Path:
    return example_dir / "contract.yaml"


@pytest.fixture
def keys(tmp_path: Path) -> KeyInfo:
    return generate_keypair(tmp_path / "keys")


@pytest.fixture
def other_keys(tmp_path: Path) -> KeyInfo:
    return generate_keypair(tmp_path / "other_keys")


@pytest.fixture
def policy_path(tmp_path: Path, contract_path: Path, keys: KeyInfo) -> Path:
    return write_policy(
        "mart_daily_revenue", contract_path, keys.public_path, tmp_path / "consumer" / "policy.yaml"
    )


@pytest.fixture
def fixed_now() -> datetime:
    return FIXED_NOW


PRODUCT = "mart_daily_revenue"


@dataclass(frozen=True)
class PublishedProduct:
    """An example copy, its key pair and one published run, all under root."""

    root: Path
    # Its paths name the session's folder, even in a copy; the properties name root's.
    result: RunResult
    key_id: str

    @property
    def example_dir(self) -> Path:
        return self.root / "ecommerce_revenue"

    @property
    def contract_path(self) -> Path:
        return self.example_dir / "contract.yaml"

    @property
    def keys(self) -> KeyInfo:
        return KeyInfo(
            self.key_id, self.root / "keys" / "producer.key", self.root / "keys" / "producer.pub"
        )

    @property
    def publish_dir(self) -> Path:
        return self.root / "publish"

    @property
    def product_dir(self) -> Path:
        return self.publish_dir / PRODUCT

    @property
    def run_dir(self) -> Path:
        assert self.result.run_id is not None
        return self.product_dir / "runs" / self.result.run_id

    @property
    def artifacts(self) -> ArtifactPaths:
        return run_artifacts(self.run_dir, PRODUCT)


@pytest.fixture(scope="session")
def published(tmp_path_factory: pytest.TempPathFactory) -> PublishedProduct:
    root = tmp_path_factory.mktemp("published")
    example = root / "ecommerce_revenue"
    shutil.copytree(EXAMPLE_SOURCE, example, ignore=shutil.ignore_patterns("data", "__pycache__"))
    make_data(example)
    keys = generate_keypair(root / "keys")
    result = run_pipeline(
        example / "contract.yaml", root / "publish", keys.private_path, now=FIXED_NOW
    )
    assert result.status == "published", result
    return PublishedProduct(root, result, keys.key_id)


@pytest.fixture
def published_copy(tmp_path: Path, published: PublishedProduct) -> PublishedProduct:
    root = tmp_path / "published_copy"
    shutil.copytree(published.root, root)
    return PublishedProduct(root, published.result, published.key_id)


def resign_evidence(
    evidence_path: Path, mutate: Callable[[dict[str, Any]], None], private_key_path: Path
) -> None:
    """Edits the evidence payload and signs it again, as whoever holds the key could.

    The new signature block names the signing key, so a key the policy does not list shows up
    as that key, not as a bad signature under a trusted one.
    """
    document = json.loads(evidence_path.read_text(encoding="utf-8"))
    mutate(document["payload"])
    private_key = load_private_key(private_key_path)
    signature = private_key.sign(canonical_payload_bytes(document["payload"]))
    document["signature"] = {
        "algorithm": "Ed25519",
        "key_id": key_id_for(private_key.public_key()),
        "public_key_pem": public_key_pem(private_key.public_key()),
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }
    evidence_path.write_text(json.dumps(document, indent=2), encoding="utf-8")
