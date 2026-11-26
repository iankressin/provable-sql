import importlib.util
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from verielt import generate_keypair, write_policy
from verielt.runtime.attestation import KeyInfo

FIXED_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
EXAMPLE_SOURCE = Path(__file__).resolve().parents[1] / "examples" / "ecommerce_revenue"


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
    shutil.copytree(
        EXAMPLE_SOURCE, target, ignore=shutil.ignore_patterns("data", "__pycache__")
    )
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
