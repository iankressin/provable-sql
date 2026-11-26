from pathlib import Path

import pytest

from verielt.errors import KeyFileError
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.wap_runner import run_pipeline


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
