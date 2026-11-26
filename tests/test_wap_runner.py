import hashlib
import platform
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq
import pytest
import sqlglot
from conftest import PRODUCT, PublishedProduct

import verielt
from verielt import check_sql, fuzz, load_contract
from verielt.errors import KeyFileError, VerieltError
from verielt.evidence import EvidencePayload, Product, load_evidence
from verielt.runtime import compute_table_digest
from verielt.runtime.attestation import KeyInfo, load_public_key, verify_bundle_signature
from verielt.runtime.engine import connect, load_tables, lock_down
from verielt.runtime.layout import resolve_current
from verielt.runtime.wap_runner import run_pipeline

INVARIANT_IDS = [
    "inv_money_conservation",
    "inv_non_negative_gross",
    "inv_reference_equivalence",
    "output_grain",
    "output_not_null",
    "output_types",
    "provenance",
]


def correct_sql(example_dir: Path) -> str:
    return (example_dir / "models" / "mart_daily_revenue.sql").read_text(encoding="utf-8")


def write_sql(example_dir: Path, name: str, sql: str) -> Path:
    path = example_dir / "models" / name
    path.write_text(sql, encoding="utf-8")
    return path


def test_static_failure_writes_nothing(
    tmp_path: Path, contract_path: Path, example_dir: Path, keys: KeyInfo
) -> None:
    publish_dir = tmp_path / "published"

    result = run_pipeline(
        contract_path,
        publish_dir,
        keys.private_path,
        sql_path=example_dir / "models" / "buggy_sum_fx_rate.sql",
    )

    assert result.status == "blocked_static"
    assert not result.static.passed
    assert "SEM001_NON_ADDITIVE_AGG" in {item.rule_id for item in result.static.violations}
    assert (result.fuzz, result.run_id, result.evidence_path) == (None, None, None)
    assert not publish_dir.exists()


def test_fuzz_failure_writes_nothing(
    tmp_path: Path, contract_path: Path, example_dir: Path, keys: KeyInfo
) -> None:
    publish_dir = tmp_path / "published"
    # Correct on the example data, which always has refunds; wrong on a database without any.
    sql_path = write_sql(
        example_dir,
        "nothing_without_refunds.sql",
        f"SELECT * FROM ({correct_sql(example_dir)}) WHERE EXISTS (SELECT 1 FROM refunds)",
    )

    result = run_pipeline(contract_path, publish_dir, keys.private_path, sql_path=sql_path)

    assert result.status == "blocked_fuzz"
    assert result.static.passed
    assert result.fuzz is not None and result.fuzz.witness is not None
    assert result.fuzz.witness.inputs["refunds"] == []
    assert (result.run_id, result.evidence_path) == (None, None)
    assert not publish_dir.exists()


def test_missing_private_key_raises_before_anything_is_written(
    tmp_path: Path, contract_path: Path
) -> None:
    publish_dir = tmp_path / "published"

    with pytest.raises(KeyFileError, match="producer.key"):
        run_pipeline(contract_path, publish_dir, tmp_path / "keys" / "producer.key")

    assert not publish_dir.exists()


def test_now_without_a_time_zone_raises_before_anything_is_written(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    publish_dir = tmp_path / "published"

    with pytest.raises(VerieltError, match="time zone"):
        run_pipeline(contract_path, publish_dir, keys.private_path, now=datetime(2026, 10, 31, 12))

    assert not publish_dir.exists()


def test_now_in_another_zone_is_recorded_in_utc(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    brasilia = timezone(timedelta(hours=-3))
    now = datetime(2026, 10, 31, 9, 0, 0, 999999, tzinfo=brasilia)

    result = run_pipeline(
        contract_path, tmp_path / "published", keys.private_path, run_fuzzer=False, now=now
    )

    assert result.evidence_path is not None
    evidence = load_evidence(result.evidence_path)[0].payload
    assert evidence.timestamp_utc == "2026-10-31T12:00:00Z"
    assert evidence.fuzz_checks is None


def payload(published: PublishedProduct) -> EvidencePayload:
    return load_evidence(published.artifacts.evidence)[0].payload


def test_success_publishes_three_files_and_points_current_at_them(
    published: PublishedProduct,
) -> None:
    result = published.result

    assert result.status == "published"
    assert (result.run_dir, result.evidence_path) == (
        published.run_dir,
        published.artifacts.evidence,
    )
    assert sorted(path.name for path in published.run_dir.iterdir()) == [
        f"{PRODUCT}.evidence.json",
        f"{PRODUCT}.parquet",
        f"{PRODUCT}.provenance.parquet",
    ]
    assert (published.product_dir / "CURRENT").read_text(encoding="ascii") == f"{result.run_id}\n"
    assert resolve_current(published.product_dir) == published.run_dir
    assert list((published.product_dir / ".staging").iterdir()) == []


def test_evidence_is_signed_and_fingerprints_the_files(published: PublishedProduct) -> None:
    bundle, raw = load_evidence(published.artifacts.evidence)
    artifacts = bundle.payload.artifacts
    loaded = load_contract(published.contract_path)

    # WP-6: also assert that verify_dataset accepts this evidence.
    assert verify_bundle_signature(bundle, load_public_key(published.keys.public_path), raw)
    assert bundle.signature.key_id == published.keys.key_id
    assert (artifacts.output.row_count, artifacts.output.logical_digest_sha256) == (
        compute_table_digest(published.artifacts.data)
    )
    assert (
        artifacts.provenance.logical_digest_sha256
        == (compute_table_digest(published.artifacts.provenance)[1])
    )
    assert (artifacts.output.path, artifacts.provenance.path) == (
        published.artifacts.data.name,
        published.artifacts.provenance.name,
    )
    assert {
        name: (item.row_count, item.logical_digest_sha256)
        for name, item in artifacts.inputs.items()
    } == {name: compute_table_digest(loaded.input_path(name)) for name in loaded.spec.inputs}


def test_evidence_records_the_contract_the_sql_and_every_check(
    published: PublishedProduct,
) -> None:
    evidence = payload(published)
    loaded = load_contract(published.contract_path)
    fuzz_result = fuzz(loaded, loaded.sql_text, 50, 42).model_dump()
    del fuzz_result["witness"]

    assert evidence.run_id == published.result.run_id
    assert evidence.timestamp_utc == "2026-10-31T12:00:00Z"
    assert evidence.product == Product(name=PRODUCT, version="1.1.0")
    assert evidence.artifacts.contract_sha256 == loaded.fingerprint
    assert (
        evidence.artifacts.sql_raw_sha256
        == hashlib.sha256(loaded.sql_path.read_bytes()).hexdigest()
    )
    assert evidence.artifacts.provenance.mode == "tuple_level"
    assert evidence.artifacts.provenance.fallback_reason is None
    assert evidence.static_checks == check_sql(loaded.spec, loaded.sql_text)
    assert evidence.fuzz_checks is not None
    assert evidence.fuzz_checks.model_dump() == fuzz_result
    assert evidence.input_checks == published.result.input_checks
    assert evidence.input_checks and all(check.passed for check in evidence.input_checks)
    assert [check.id for check in evidence.runtime_invariants] == INVARIANT_IDS
    assert all(check.passed for check in evidence.runtime_invariants)
    assert evidence.runtime_invariants == published.result.invariants
    assert evidence.proofs == []


def test_evidence_records_the_execution_environment(published: PublishedProduct) -> None:
    env = payload(published).execution_env

    assert (env.verielt_version, env.duckdb_version, env.sqlglot_version) == (
        verielt.__version__,
        duckdb.__version__,
        sqlglot.__version__,
    )
    assert (env.python_version, env.threads) == (platform.python_version(), 1)


def test_published_output_equals_the_output_of_the_unmodified_sql(
    published: PublishedProduct,
) -> None:
    loaded = load_contract(published.contract_path)
    with connect() as conn:
        lock_down(conn)
        load_tables(
            conn, {name: pq.read_table(loaded.input_path(name)) for name in loaded.spec.inputs}
        )
        expected = conn.sql(loaded.sql_text).to_arrow_table()

    assert rows(pq.read_table(published.artifacts.data)) == rows(expected)
    assert published.result.provenance_mode == "tuple_level"


def rows(table: Any) -> list[dict[str, Any]]:
    return sorted(table.to_pylist(), key=lambda row: row["order_date"])
