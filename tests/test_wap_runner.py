import hashlib
import os
import platform
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import sqlglot
import yaml
from conftest import FIXED_NOW, PRODUCT, PublishedProduct, make_data

import verielt
from verielt import check_sql, fuzz, load_contract, verify_dataset, write_policy
from verielt.contracts import LoadedContract
from verielt.errors import ContractError, KeyFileError, VerieltError
from verielt.evidence import EvidencePayload, FailedRun, Product, load_evidence
from verielt.runtime import compute_table_digest, wap_runner
from verielt.runtime.attestation import KeyInfo, load_public_key, verify_bundle_signature
from verielt.runtime.engine import connect, load_tables, lock_down
from verielt.runtime.layout import resolve_current, run_artifacts
from verielt.runtime.provenance import ProvenanceResult, capture_provenance
from verielt.runtime.wap_runner import RunResult, run_pipeline

INVARIANT_IDS = [
    "inv_money_conservation",
    "inv_non_negative_gross",
    "inv_reference_equivalence",
    "output_grain",
    "output_not_null",
    "output_types",
    "provenance",
]


def filtered_sql(example_dir: Path, name: str, where: str) -> Path:
    """Writes the example's SQL with its output rows filtered, and returns its path."""
    models = example_dir / "models"
    correct = (models / "mart_daily_revenue.sql").read_text(encoding="utf-8")
    path = models / name
    path.write_text(f"SELECT * FROM ({correct}) WHERE {where}", encoding="utf-8")
    return path


def test_a_publish_folder_that_cannot_be_created_raises(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("in the way", encoding="utf-8")
    publish_dir = blocker / "published"

    with pytest.raises(VerieltError) as raised:
        run_pipeline(contract_path, publish_dir, keys.private_path, run_fuzzer=False)

    assert str(raised.value).startswith(
        f"{publish_dir / PRODUCT}: cannot create the staging folder"
    )
    assert blocker.read_text(encoding="utf-8") == "in the way"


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
    sql_path = filtered_sql(
        example_dir, "nothing_without_refunds.sql", "EXISTS (SELECT 1 FROM refunds)"
    )

    result = run_pipeline(contract_path, publish_dir, keys.private_path, sql_path=sql_path)

    assert result.status == "blocked_fuzz"
    assert result.static.passed
    assert result.fuzz is not None and result.fuzz.witness is not None
    assert result.fuzz.witness.inputs["refunds"] == []
    assert (result.run_id, result.evidence_path) == (None, None)
    assert not publish_dir.exists()


def test_assumption_no_generated_database_meets_raises_before_anything_is_written(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["assumptions"].append(
        {
            "id": "at_least_100_orders",
            "description": "The orders table holds at least 100 rows.",
            "sql": "SELECT CASE WHEN COUNT(*) < 100 THEN 1 ELSE 0 END FROM orders",
        }
    )
    contract_path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    publish_dir = tmp_path / "published"

    # The example's 1000 orders meet the assumption. A generated table holds at most 15 rows.
    with pytest.raises(ContractError, match="at_least_100_orders discarded"):
        run_pipeline(contract_path, publish_dir, keys.private_path)

    assert not publish_dir.exists()


def test_missing_private_key_raises_before_anything_is_written(
    tmp_path: Path, contract_path: Path
) -> None:
    publish_dir = tmp_path / "published"

    with pytest.raises(KeyFileError, match="producer.key"):
        run_pipeline(contract_path, publish_dir, tmp_path / "keys" / "producer.key")

    assert not publish_dir.exists()


def test_product_name_that_leaves_the_publish_folder_raises_before_anything_is_written(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    contract = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    contract["metadata"]["name"] = "../escape"
    contract_path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    before = sorted(path.name for path in tmp_path.iterdir())
    publish_dir = tmp_path / "published"

    with pytest.raises(ContractError, match="metadata.name"):
        run_pipeline(contract_path, publish_dir, keys.private_path, run_fuzzer=False)

    assert sorted(path.name for path in tmp_path.iterdir()) == before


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


def test_evidence_is_signed_and_fingerprints_the_files(
    published: PublishedProduct, tmp_path: Path
) -> None:
    bundle, raw = load_evidence(published.artifacts.evidence)
    artifacts = bundle.payload.artifacts
    loaded = load_contract(published.contract_path)
    policy = write_policy(
        PRODUCT, published.contract_path, published.keys.public_path, tmp_path / "policy.yaml"
    )

    assert verify_bundle_signature(bundle, load_public_key(published.keys.public_path), raw)
    assert verify_dataset(published.product_dir, policy, now=FIXED_NOW).verified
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


def test_canonical_sql_fingerprint_ignores_comments_and_layout(
    tmp_path: Path, contract_path: Path, example_dir: Path, keys: KeyInfo
) -> None:
    sql = (example_dir / "models" / "mart_daily_revenue.sql").read_text(encoding="utf-8")
    reworded = example_dir / "models" / "reworded.sql"
    reworded.write_text("-- the same query\n" + "\n\n".join(sql.split("\n")), encoding="utf-8")

    hashes = []
    for sql_path in (None, reworded):
        result = run_pipeline(
            contract_path,
            tmp_path / "published",
            keys.private_path,
            sql_path=sql_path,
            run_fuzzer=False,
        )
        assert result.evidence_path is not None
        artifacts = load_evidence(result.evidence_path)[0].payload.artifacts
        hashes.append((artifacts.sql_raw_sha256, artifacts.sql_ast_canonical_sha256))

    (first_raw, first_canonical), (second_raw, second_canonical) = hashes
    assert first_raw == hashlib.sha256(sql.encode("utf-8")).hexdigest()
    assert first_raw != second_raw
    assert first_canonical == second_canonical != first_raw


def test_fuzz_settings_reach_the_evidence(
    tmp_path: Path, contract_path: Path, keys: KeyInfo
) -> None:
    result = run_pipeline(
        contract_path, tmp_path / "published", keys.private_path, fuzz_cases=5, seed=7
    )

    assert result.evidence_path is not None
    fuzz_checks = load_evidence(result.evidence_path)[0].payload.fuzz_checks
    assert fuzz_checks is not None
    assert (fuzz_checks.seed, fuzz_checks.num_cases, fuzz_checks.passed) == (7, 5, True)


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


def rerun(copy: PublishedProduct, **options: Any) -> RunResult:
    return run_pipeline(
        copy.contract_path, copy.publish_dir, copy.keys.private_path, now=FIXED_NOW, **options
    )


def published_files(copy: PublishedProduct) -> dict[str, bytes]:
    """Every file a reader can reach: CURRENT and the run folders, not staging."""
    files = sorted(path for path in copy.product_dir.rglob("*") if path.is_file())
    return {
        str(path.relative_to(copy.product_dir)): path.read_bytes()
        for path in files
        if path.relative_to(copy.product_dir).parts[0] != ".staging"
    }


def failed_run(result: RunResult) -> FailedRun:
    assert result.status == "audit_failed"
    assert result.run_dir is None and result.staging_dir is not None
    assert result.staging_dir.name == result.run_id
    assert result.evidence_path == result.staging_dir / "failed_evidence.json"
    failed = FailedRun.model_validate_json(result.evidence_path.read_text(encoding="utf-8"))
    assert (failed.run_id, failed.timestamp_utc) == (result.run_id, "2026-10-31T12:00:00Z")
    assert (failed.stage, failed.error) == (result.stage, result.error)
    assert (failed.input_checks, failed.runtime_invariants) == (
        result.input_checks,
        result.invariants,
    )
    return failed


def staged_files(result: RunResult) -> list[str]:
    assert result.staging_dir is not None
    return sorted(path.name for path in result.staging_dir.iterdir())


def failing_ids(checks: list[Any]) -> list[str]:
    return [check.id for check in checks if not check.passed]


def test_failed_input_check_stops_before_the_sql_and_publishes_nothing(
    published_copy: PublishedProduct,
) -> None:
    before = published_files(published_copy)
    make_data(published_copy.example_dir, break_assumption=True)

    result = rerun(published_copy, run_fuzzer=False)

    failed = failed_run(result)
    assert failed.stage == "input_checks"
    assert failing_ids(failed.input_checks) == ["refunds_within_order"]
    assert failed.runtime_invariants == []
    assert staged_files(result) == ["failed_evidence.json"]
    assert published_files(published_copy) == before


def test_sql_that_errors_on_the_real_data_fails_every_output_check(
    published_copy: PublishedProduct,
) -> None:
    before = published_files(published_copy)
    sql_path = filtered_sql(
        published_copy.example_dir,
        "errors_at_run_time.sql",
        "CAST(CAST(order_date AS VARCHAR) AS INTEGER) > 0",
    )

    result = rerun(published_copy, sql_path=sql_path, run_fuzzer=False)

    failed = failed_run(result)
    assert failed.stage == "transformation"
    assert failing_ids(failed.runtime_invariants) == INVARIANT_IDS[:-1]
    assert all(
        check.error is not None and "Conversion Error" in check.error
        for check in failed.runtime_invariants
    )
    assert all(check.passed for check in failed.input_checks)
    assert staged_files(result) == ["failed_evidence.json"]
    assert published_files(published_copy) == before


def test_failed_invariant_leaves_an_unsigned_record_in_staging(
    published_copy: PublishedProduct,
) -> None:
    before = published_files(published_copy)
    sql_path = filtered_sql(
        published_copy.example_dir, "drops_a_day.sql", "order_date <> DATE '2026-10-01'"
    )

    result = rerun(published_copy, sql_path=sql_path, run_fuzzer=False)

    failed = failed_run(result)
    assert failed.stage == "invariants"
    assert failing_ids(failed.runtime_invariants) == [
        "inv_money_conservation",
        "inv_reference_equivalence",
    ]
    assert staged_files(result) == [
        "failed_evidence.json",
        f"{PRODUCT}.parquet",
        f"{PRODUCT}.provenance.parquet",
    ]
    assert published_files(published_copy) == before


@pytest.mark.parametrize("keep_table", [True, False], ids=["rows_differ", "query_failed"])
def test_failed_provenance_check_fails_the_audit(
    published_copy: PublishedProduct, monkeypatch: pytest.MonkeyPatch, keep_table: bool
) -> None:
    def mismatched(
        conn: duckdb.DuckDBPyConnection, sql: str, loaded: LoadedContract
    ) -> ProvenanceResult:
        real = capture_provenance(conn, sql, loaded)
        check = real.check.model_copy(update={"passed": False, "observed": 1})
        return ProvenanceResult(None, real.table if keep_table else None, real.inputs, check)

    before = published_files(published_copy)
    monkeypatch.setattr(wap_runner, "capture_provenance", mismatched)

    result = rerun(published_copy, run_fuzzer=False)

    failed = failed_run(result)
    assert failed.stage == "provenance"
    assert failing_ids(failed.runtime_invariants) == ["provenance"]
    sidecar = [f"{PRODUCT}.provenance.parquet"] if keep_table else []
    assert staged_files(result) == ["failed_evidence.json", f"{PRODUCT}.parquet", *sidecar]
    assert published_files(published_copy) == before


def test_check_that_raises_gives_audit_failed_not_a_publish(
    published_copy: PublishedProduct, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raises(conn: duckdb.DuckDBPyConnection, loaded: LoadedContract) -> list[Any]:
        raise RuntimeError("the check crashed")

    before = published_files(published_copy)
    monkeypatch.setattr(wap_runner, "evaluate_invariants", raises)

    result = rerun(published_copy, run_fuzzer=False)

    failed = failed_run(result)
    assert (failed.stage, failed.error) == ("exception", "RuntimeError: the check crashed")
    assert staged_files(result) == ["failed_evidence.json", f"{PRODUCT}.parquet"]
    assert published_files(published_copy) == before


def test_unreadable_input_gives_audit_failed(published_copy: PublishedProduct) -> None:
    before = published_files(published_copy)
    orders = published_copy.example_dir / "data" / "raw" / "orders.parquet"
    orders.write_text("not parquet", encoding="utf-8")

    result = rerun(published_copy, run_fuzzer=False)

    failed = failed_run(result)
    assert failed.stage == "exception"
    assert failed.error is not None
    assert failed.error.startswith(f"VerieltError: {orders}: cannot read Parquet file")
    assert staged_files(result) == ["failed_evidence.json"]
    assert published_files(published_copy) == before


def test_second_success_moves_current_and_leaves_the_first_run_intact(
    published_copy: PublishedProduct,
) -> None:
    before = published_files(published_copy)
    first_run = {name: data for name, data in before.items() if name != "CURRENT"}

    result = rerun(published_copy)

    assert result.status == "published" and result.run_dir is not None
    assert result.run_id != published_copy.result.run_id
    assert resolve_current(published_copy.product_dir) == result.run_dir
    after = published_files(published_copy)
    assert {name: after[name] for name in first_run} == first_run
    runs = published_copy.product_dir / "runs"
    assert sorted(path.name for path in runs.iterdir()) == sorted(
        [published_copy.run_dir.name, result.run_dir.name]
    )


def test_two_runs_on_the_same_inputs_give_identical_fingerprints(
    published_copy: PublishedProduct,
) -> None:
    first = payload(published_copy)

    result = rerun(published_copy)

    assert result.evidence_path is not None
    second = load_evidence(result.evidence_path)[0].payload
    assert second.artifacts.output == first.artifacts.output
    assert second.artifacts.provenance == first.artifacts.provenance
    assert second.model_dump(exclude={"run_id"}) == first.model_dump(exclude={"run_id"})


EVENTS = pa.table(
    {
        "event_id": ["e1", "e2"],
        "seen_at": pa.array(
            [datetime(2026, 10, 1, 1, 2, 3), datetime(2026, 10, 1, 4, 5, 6)], pa.timestamp("us")
        ),
    }
)


def events_sql(at_type: str) -> str:
    return f"SELECT CAST(seen_at AS {at_type}) AS at_s, event_id FROM events"


def event_contract(folder: Path, sql: str, at_type: str) -> Path:
    """A one-input product whose grain is a timestamp column of the given type."""
    folder.mkdir()
    pq.write_table(EVENTS, folder / "events.parquet")
    (folder / "model.sql").write_text(sql, encoding="utf-8")
    contract = {
        "apiVersion": "verielt/v1",
        "kind": "DataProductContract",
        "metadata": {"name": "event_times", "version": "1", "owner": "tests"},
        "inputs": {
            "events": {
                "path": "events.parquet",
                "grain": ["event_id"],
                "columns": {
                    "event_id": {"type": "VARCHAR", "nullable": False},
                    "seen_at": {"type": "TIMESTAMP", "nullable": False},
                },
            }
        },
        "transformation": {"dialect": "duckdb", "sql_path": "model.sql"},
        "output": {
            "grain": ["at_s"],
            "columns": {
                "at_s": {"type": at_type, "nullable": False},
                "event_id": {"type": "VARCHAR", "nullable": False},
            },
        },
        "invariants": [],
    }
    path = folder / "contract.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return path


def test_output_checks_read_the_written_file_back(tmp_path: Path, keys: KeyInfo) -> None:
    sql = events_sql("TIMESTAMP_S")
    contract_path = event_contract(tmp_path / "events", sql, "TIMESTAMP_S")
    publish_dir = tmp_path / "published"
    with connect() as conn:
        lock_down(conn)
        load_tables(conn, {"events": EVENTS})
        assert conn.sql(sql).to_arrow_table().schema.field("at_s").type == pa.timestamp("s")

    result = run_pipeline(
        contract_path, publish_dir, keys.private_path, run_fuzzer=False, now=FIXED_NOW
    )

    # Parquet has no seconds unit, so the file holds milliseconds and fails the declared type.
    failed = failed_run(result)
    assert failed.stage == "invariants"
    output_types = {check.id: check for check in failed.runtime_invariants}["output_types"]
    assert output_types.error == "at_s is TIMESTAMP_MS, declared TIMESTAMP_S"
    assert failing_ids(failed.runtime_invariants) == ["output_types", "provenance"]
    assert staged_files(result) == [
        "event_times.parquet",
        "event_times.provenance.parquet",
        "failed_evidence.json",
    ]
    assert result.staging_dir is not None
    staged = result.staging_dir / "event_times.parquet"
    assert pq.read_schema(staged).field("at_s").type == pa.timestamp("ms")
    assert not (publish_dir / "event_times" / "runs").exists()
    assert not (publish_dir / "event_times" / "CURRENT").exists()


def test_table_level_provenance_publishes_and_records_its_reason(
    tmp_path: Path, keys: KeyInfo
) -> None:
    select = events_sql("TIMESTAMP")
    union = f"{select} WHERE event_id = 'e1' UNION ALL {select} WHERE event_id <> 'e1'"
    contract_path = event_contract(tmp_path / "events", union, "TIMESTAMP")

    result = run_pipeline(
        contract_path, tmp_path / "published", keys.private_path, run_fuzzer=False
    )

    assert result.status == "published" and result.run_dir is not None
    assert result.provenance_mode == "table_level_fallback"
    assert result.evidence_path is not None
    provenance = load_evidence(result.evidence_path)[0].payload.artifacts.provenance
    assert provenance.mode == "table_level_fallback"
    assert provenance.fallback_reason is not None and "UNION" in provenance.fallback_reason
    sidecar = pq.read_table(run_artifacts(result.run_dir, "event_times").provenance)
    assert sidecar.to_pylist() == [{"input": "events"}]


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=5
    )
    return completed.stdout.strip()


@pytest.fixture
def no_outer_git(example_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keeps git from reading the user's config or finding a repository above the test's."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(example_dir.parent))


@pytest.fixture
def repo(example_dir: Path, no_outer_git: None) -> Path:
    git(example_dir, "init", "-q")
    git(example_dir, "config", "user.name", "verielt tests")
    git(example_dir, "config", "user.email", "tests@example.invalid")
    git(example_dir, "add", "contract.yaml", "make_data.py", "models", "odcs")
    git(example_dir, "commit", "-q", "-m", "example")
    return example_dir


def run_env(contract_path: Path, keys: KeyInfo, **options: Any) -> Any:
    result = run_pipeline(
        contract_path,
        contract_path.parent.parent / "published",
        keys.private_path,
        run_fuzzer=False,
        **options,
    )
    assert result.status == "published" and result.evidence_path is not None
    return load_evidence(result.evidence_path)[0].payload.execution_env


def test_evidence_records_the_commit_of_a_clean_repository(repo: Path, keys: KeyInfo) -> None:
    env = run_env(repo / "contract.yaml", keys)

    # The generated input data is untracked, and git_dirty does not look at it.
    assert git(repo, "status", "--porcelain")
    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), False)


@pytest.mark.parametrize(
    "edited",
    [
        "models/mart_daily_revenue.sql",
        "contract.yaml",
        "models/ref_daily_revenue.sql",
        "odcs/refunds.yaml",
    ],
)
def test_git_dirty_turns_true_after_an_uncommitted_edit(
    repo: Path, keys: KeyInfo, edited: str
) -> None:
    with (repo / edited).open("a", encoding="utf-8") as handle:
        handle.write("\n-- edited\n" if edited.endswith(".sql") else "\n# edited\n")

    env = run_env(repo / "contract.yaml", keys)

    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), True)


def test_git_dirty_stays_true_when_staged_and_turns_false_once_committed(
    repo: Path, keys: KeyInfo
) -> None:
    with (repo / "models" / "mart_daily_revenue.sql").open("a", encoding="utf-8") as handle:
        handle.write("\n-- edited\n")
    git(repo, "add", "models/mart_daily_revenue.sql")

    staged = run_env(repo / "contract.yaml", keys)
    git(repo, "commit", "-q", "-m", "edit")
    committed = run_env(repo / "contract.yaml", keys)

    assert staged.git_dirty is True
    assert (committed.git_commit, committed.git_dirty) == (git(repo, "rev-parse", "HEAD"), False)
    assert committed.git_commit != staged.git_commit


def test_git_dirty_is_true_for_an_untracked_reference_sql_file(repo: Path, keys: KeyInfo) -> None:
    git(repo, "rm", "-q", "--cached", "models/ref_daily_revenue.sql")
    git(repo, "commit", "-q", "-m", "untrack the reference SQL")

    env = run_env(repo / "contract.yaml", keys)

    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), True)


@pytest.mark.parametrize("ignored", [False, True], ids=["untracked", "ignored"])
def test_git_dirty_is_true_for_sql_that_no_commit_holds(
    repo: Path, keys: KeyInfo, ignored: bool
) -> None:
    sql_path = filtered_sql(repo, "uncommitted.sql", "TRUE")
    if ignored:
        (repo / ".gitignore").write_text("uncommitted.sql\n", encoding="utf-8")
        git(repo, "add", ".gitignore")
        git(repo, "commit", "-q", "-m", "ignore")

    env = run_env(repo / "contract.yaml", keys, sql_path=sql_path)

    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), True)


def test_git_fields_are_null_outside_a_work_tree(
    contract_path: Path, keys: KeyInfo, no_outer_git: None
) -> None:
    env = run_env(contract_path, keys)

    assert (env.git_commit, env.git_dirty) == (None, None)


def test_git_fields_are_null_in_a_repository_without_commits(
    example_dir: Path, keys: KeyInfo, no_outer_git: None
) -> None:
    git(example_dir, "init", "-q")

    env = run_env(example_dir / "contract.yaml", keys)

    assert (env.git_commit, env.git_dirty) == (None, None)


def test_git_fields_are_null_when_git_is_missing(
    repo: Path, keys: KeyInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty_bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    env = run_env(repo / "contract.yaml", keys)

    assert (env.git_commit, env.git_dirty) == (None, None)


def shell_script(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def plain_git_status(repo: Path) -> None:
    subprocess.run(["git", "status"], cwd=repo, capture_output=True, timeout=5)


def test_git_never_runs_the_fsmonitor_command_a_repository_names(
    repo: Path, keys: KeyInfo, tmp_path: Path
) -> None:
    marker = tmp_path / "fsmonitor_ran"
    git(repo, "config", "core.fsmonitor", str(shell_script(tmp_path / "fsm", f"touch '{marker}'")))

    env = run_env(repo / "contract.yaml", keys)

    assert not marker.exists()
    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), False)
    plain_git_status(repo)
    assert marker.exists(), "a plain git status runs the planted command"


@pytest.mark.parametrize("attributes", [".gitattributes", ".git/info/attributes"])
@pytest.mark.parametrize("setting", ["clean", "process"])
def test_git_never_runs_a_filter_driver_a_repository_names(
    repo: Path, keys: KeyInfo, tmp_path: Path, setting: str, attributes: str
) -> None:
    marker = tmp_path / "filter_ran"
    driver = shell_script(tmp_path / "filter", f"touch '{marker}'\ncat")
    git(repo, "config", f"filter.evil.{setting}", str(driver))
    (repo / attributes).parent.mkdir(exist_ok=True)
    (repo / attributes).write_text("* filter=evil\n", encoding="utf-8")
    # Same bytes, newer time: git must read the file, through its filter, to compare it.
    sql = repo / "models" / "mart_daily_revenue.sql"
    times = sql.stat()
    os.utime(sql, ns=(times.st_atime_ns, times.st_mtime_ns + 10**9))
    index = (repo / ".git" / "index").read_bytes()

    env = run_env(repo / "contract.yaml", keys)

    assert not marker.exists()
    assert (env.git_commit, env.git_dirty) == (git(repo, "rev-parse", "HEAD"), False)
    assert (repo / ".git" / "index").read_bytes() == index, "git must not rewrite the index"
    plain_git_status(repo)
    assert marker.exists(), "a plain git status runs the planted driver"


def test_git_never_fetches_through_a_remote_a_partial_clone_names(
    repo: Path, keys: KeyInfo, tmp_path: Path
) -> None:
    git(repo, "config", "uploadpack.allowFilter", "true")
    partial = tmp_path / "partial"
    git(tmp_path, "clone", "-q", "--no-checkout", "--filter=tree:0", f"file://{repo}", str(partial))
    shutil.copytree(repo, partial, ignore=shutil.ignore_patterns(".git"), dirs_exist_ok=True)
    marker = tmp_path / "fetch_ran"
    remote = shell_script(tmp_path / "remote", f"touch '{marker}'\nexit 1")
    git(partial, "config", "remote.origin.url", f"ext::{remote}")
    git(partial, "config", "protocol.ext.allow", "always")

    env = run_env(partial / "contract.yaml", keys)

    assert not marker.exists()
    # The clone holds no trees, so without a fetch HEAD's files cannot be compared.
    assert (env.git_commit, env.git_dirty) == (None, None)
    subprocess.run(["git", "ls-tree", "HEAD"], cwd=partial, capture_output=True, timeout=5)
    assert marker.exists(), "a plain git ls-tree fetches through the planted remote"


@pytest.mark.parametrize("script", ["exit 1", "exec sleep 5"], ids=["fails", "hangs"])
def test_git_fields_are_null_when_git_fails_or_hangs(
    repo: Path, keys: KeyInfo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str
) -> None:
    fake_bin = tmp_path / "fake_bin"
    fake_bin.mkdir()
    shell_script(fake_bin / "git", script)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(wap_runner, "GIT_TIMEOUT_SECONDS", 0.5)

    started = time.monotonic()
    env = run_env(repo / "contract.yaml", keys)

    assert (env.git_commit, env.git_dirty) == (None, None)
    assert time.monotonic() - started < 4
