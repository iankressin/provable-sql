import dataclasses
import importlib
import json
import math
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import duckdb
import hypothesis
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
import yaml
from conftest import PRODUCT, PublishedProduct, resign_evidence

import verielt
from verielt import generate_keypair, run_pipeline, write_policy
from verielt.contracts import LoadedContract
from verielt.errors import VerieltError
from verielt.evidence import load_evidence
from verielt.results import CounterexampleWitness, FuzzResult
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.hashing import compute_table_digest
from verielt.runtime.layout import run_artifacts
from verielt.runtime.wap_runner import AuditOutcome

replay_module = importlib.import_module("verielt.consumer.replay")
wap_runner_module = importlib.import_module("verielt.runtime.wap_runner")
real_audit = replay_module.audit
VersionPair = replay_module.VersionPair

Mutate = Callable[[dict[str, Any]], None]
Audit = Callable[[LoadedContract, Mapping[str, pa.Table], Path], AuditOutcome]


@pytest.fixture
def policy(tmp_path: Path, published: PublishedProduct) -> Path:
    """A policy that trusts the published run's key and contract."""
    return write_policy(
        PRODUCT,
        published.contract_path,
        published.keys.public_path,
        tmp_path / "consumer" / "policy.yaml",
    )


@pytest.fixture
def no_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails the test if replay reaches the audit, which runs the SQL."""

    def audit(*args: Any) -> AuditOutcome:
        raise AssertionError("replay ran the SQL")

    monkeypatch.setattr(replay_module, "audit", audit)


def replay(product: PublishedProduct, policy: Path, **options: Any) -> Any:
    return replay_module.replay(
        product.contract_path, product.artifacts.evidence, policy, **options
    )


def names(report: Any) -> list[str]:
    return [difference.name for difference in report.differences]


def edit_column(path: Path, column: str, edit: Callable[[list[Any]], list[Any]]) -> None:
    table = pq.read_table(path)
    pq.write_table(edited(table, column, edit), path)


def edited(table: pa.Table, column: str, edit: Callable[[list[Any]], list[Any]]) -> pa.Table:
    index = table.schema.get_field_index(column)
    field = table.schema.field(index)
    values = edit(table.column(index).to_pylist())
    return table.set_column(index, field, pa.array(values, field.type))


def edit_yaml(path: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    edit(document)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")


def setting(value: Any, *keys: str) -> Mutate:
    def mutate(payload: dict[str, Any]) -> None:
        target: Any = payload
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return mutate


def editing_check(section: str, check_id: str, edit: Callable[[dict[str, Any]], None]) -> Mutate:
    def mutate(payload: dict[str, Any]) -> None:
        (check,) = [check for check in payload[section] if check["id"] == check_id]
        edit(check)

    return mutate


def resign(product: PublishedProduct, *mutations: Mutate) -> None:
    def mutate(payload: dict[str, Any]) -> None:
        for mutation in mutations:
            mutation(payload)

    resign_evidence(product.artifacts.evidence, mutate, product.keys.private_path)


def files_under(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def test_untouched_run_is_reproduced(published: PublishedProduct, policy: Path) -> None:
    report = verielt.replay(published.contract_path, published.artifacts.evidence, policy)

    assert (report.outcome, report.exit_code) == ("reproduced", 0)
    assert report.differences == []
    assert report.max_float_rel_diff is None
    assert report.versions == {"duckdb": VersionPair(duckdb.__version__, duckdb.__version__)}
    assert verielt.consumer.replay is verielt.replay is replay_module.replay


def test_report_shows_the_recorded_git_commit_and_dirty_flag(
    published_copy: PublishedProduct, policy: Path
) -> None:
    commit = "0123456789abcdef0123456789abcdef01234567"
    resign(
        published_copy,
        setting(commit, "execution_env", "git_commit"),
        setting(True, "execution_env", "git_dirty"),
    )

    report = replay(published_copy, policy)

    assert report.outcome == "reproduced"
    assert (report.git_commit, report.git_dirty) == (commit, True)


def test_replay_writes_only_inside_a_temporary_folder(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folders: list[Path] = []

    def audit(loaded: LoadedContract, tables: Mapping[str, pa.Table], out_dir: Path) -> Any:
        folders.append(out_dir)
        return real_audit(loaded, tables, out_dir)

    monkeypatch.setattr(replay_module, "audit", audit)
    before = files_under(published_copy.root)

    report = replay(published_copy, policy)

    assert report.outcome == "reproduced"
    assert files_under(published_copy.root) == before
    (folder,) = folders
    assert not folder.is_relative_to(published_copy.root)
    assert not folder.exists()


def change_input(product: PublishedProduct) -> dict[str, Any]:
    orders = product.example_dir / "data" / "raw" / "orders.parquet"
    edit_column(orders, "gross_amount", lambda values: [values[0] + 1, *values[1:]])
    return {}


def change_sql(product: PublishedProduct) -> dict[str, Any]:
    sql = product.example_dir / "models" / "mart_daily_revenue.sql"
    changed = product.root / "changed.sql"
    changed.write_text(sql.read_text(encoding="utf-8") + "-- reviewed\n", encoding="utf-8")
    return {"sql_path": changed}


def change_contract(product: PublishedProduct) -> dict[str, Any]:
    edit_yaml(product.contract_path, setting("Edited.", "metadata", "description"))
    return {}


def change_contract_and_move_an_input(product: PublishedProduct) -> dict[str, Any]:
    """A stale contract copy whose input path no longer exists."""
    change_contract(product)
    edit_yaml(product.contract_path, setting("./data/raw/gone.parquet", "inputs", "orders", "path"))
    return {}


def change_contract_and_override_an_input_it_lacks(product: PublishedProduct) -> dict[str, Any]:
    change_contract(product)
    return {"input_overrides": {"customers": product.root / "customers.parquet"}}


def change_sql_and_delete_an_input(product: PublishedProduct) -> dict[str, Any]:
    (product.example_dir / "data" / "raw" / "orders.parquet").unlink()
    return change_sql(product)


def change_input_override(product: PublishedProduct) -> dict[str, Any]:
    orders = product.root / "orders_elsewhere.parquet"
    shutil.copy(product.example_dir / "data" / "raw" / "orders.parquet", orders)
    edit_column(orders, "gross_amount", lambda values: [values[0] + 1, *values[1:]])
    return {"input_overrides": {"orders": orders}}


@pytest.mark.parametrize(
    ("change", "name"),
    [
        pytest.param(change_input, "artifacts.inputs.orders", id="input"),
        pytest.param(change_sql, "artifacts.sql_raw_sha256", id="SQL"),
        pytest.param(change_contract, "artifacts.contract_sha256", id="contract"),
        pytest.param(change_input_override, "artifacts.inputs.orders", id="input override"),
        pytest.param(
            change_contract_and_move_an_input,
            "artifacts.contract_sha256",
            id="contract, input path gone",
        ),
        pytest.param(
            change_contract_and_override_an_input_it_lacks,
            "artifacts.contract_sha256",
            id="contract, override for an unknown input",
        ),
        pytest.param(
            change_sql_and_delete_an_input, "artifacts.sql_raw_sha256", id="SQL, input deleted"
        ),
    ],
)
@pytest.mark.usefixtures("no_sql")
def test_changed_file_is_not_reproduced_before_any_sql_runs(
    published_copy: PublishedProduct,
    policy: Path,
    change: Callable[[PublishedProduct], dict[str, Any]],
    name: str,
) -> None:
    options = change(published_copy)

    report = replay(published_copy, policy, **options)

    assert (report.outcome, report.exit_code) == ("not_reproduced", 1)
    assert names(report) == [name]


def test_input_override_with_the_same_data_is_reproduced(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    orders = tmp_path / "orders.parquet"
    shutil.copy(published.example_dir / "data" / "raw" / "orders.parquet", orders)

    report = replay(published, policy, input_overrides={"orders": orders})

    assert report.outcome == "reproduced"


def test_input_override_for_an_unknown_input_raises(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    with pytest.raises(VerieltError, match="'customers'"):
        replay(published, policy, input_overrides={"customers": tmp_path / "customers.parquet"})


def tamper_payload(product: PublishedProduct, policy: Path) -> None:
    document = json.loads(product.artifacts.evidence.read_text(encoding="utf-8"))
    document["payload"]["execution_env"]["verielt_version"] = "9.9.9"
    product.artifacts.evidence.write_text(json.dumps(document), encoding="utf-8")


def sign_with_another_key(product: PublishedProduct, policy: Path) -> None:
    other = generate_keypair(product.root / "other_keys")
    resign_evidence(product.artifacts.evidence, lambda payload: None, other.private_path)


def unapprove_contract(product: PublishedProduct, policy: Path) -> None:
    edit_yaml(policy, setting(["0" * 64], "approved_contract_sha256"))


def expect_another_product(product: PublishedProduct, policy: Path) -> None:
    edit_yaml(policy, setting("another_product", "product_name"))


@pytest.mark.parametrize(
    ("break_trust", "failed"),
    [
        pytest.param(tamper_payload, ["signature"], id="bad signature"),
        pytest.param(sign_with_another_key, ["key"], id="untrusted key"),
        pytest.param(unapprove_contract, ["contract"], id="unapproved contract"),
        pytest.param(expect_another_product, ["product"], id="wrong product"),
    ],
)
@pytest.mark.usefixtures("no_sql")
def test_failed_trust_check_is_rejected_before_any_sql_runs(
    published_copy: PublishedProduct,
    policy: Path,
    break_trust: Callable[[PublishedProduct, Path], None],
    failed: list[str],
) -> None:
    break_trust(published_copy, policy)

    report = replay(published_copy, policy)

    assert (report.outcome, report.exit_code) == ("rejected", 1)
    assert names(report) == failed


def test_other_duckdb_version_is_inconclusive_and_still_compares(
    published_copy: PublishedProduct, policy: Path
) -> None:
    resign(
        published_copy,
        setting("0.0.1", "execution_env", "duckdb_version"),
        editing_check("input_checks", "fx_positive", setting(False, "passed")),
    )

    report = replay(published_copy, policy)

    assert (report.outcome, report.exit_code) == ("inconclusive", 1)
    assert names(report) == ["input_checks.fx_positive.passed"]
    assert report.versions == {"duckdb": VersionPair("0.0.1", duckdb.__version__)}


def scaling(factor: float, field: str) -> Callable[[dict[str, Any]], None]:
    def edit(check: dict[str, Any]) -> None:
        check[field] *= factor

    return edit


def failing_static_checks(payload: dict[str, Any]) -> None:
    violation = {
        "rule_id": "SEM003",
        "severity": "ERROR",
        "message": "fan-out",
        "sql_snippet": None,
    }
    payload["static_checks"] = {"passed": False, "violations": [violation]}


def dropping_check(section: str, check_id: str) -> Mutate:
    def mutate(payload: dict[str, Any]) -> None:
        payload[section] = [check for check in payload[section] if check["id"] != check_id]

    return mutate


CONSERVATION = "inv_money_conservation"


@pytest.mark.parametrize(
    ("mutate", "differences", "outcome"),
    [
        pytest.param(
            editing_check("runtime_invariants", CONSERVATION, scaling(1 + 1e-12, "lhs")),
            [f"runtime_invariants.{CONSERVATION}.lhs"],
            "reproduced_within_tolerance",
            id="float lhs within tolerance",
        ),
        pytest.param(
            editing_check("runtime_invariants", CONSERVATION, scaling(1 + 1e-6, "rhs")),
            [f"runtime_invariants.{CONSERVATION}.rhs"],
            "not_reproduced",
            id="float rhs beyond tolerance",
        ),
        pytest.param(
            editing_check("runtime_invariants", CONSERVATION, setting(123.0, "delta")),
            [],
            "reproduced",
            id="delta is not compared",
        ),
        pytest.param(
            editing_check("input_checks", "gross_non_negative", setting(False, "passed")),
            ["input_checks.gross_non_negative.passed"],
            "not_reproduced",
            id="passed",
        ),
        pytest.param(
            editing_check("runtime_invariants", "inv_non_negative_gross", setting(3, "observed")),
            ["runtime_invariants.inv_non_negative_gross.observed"],
            "not_reproduced",
            id="observed",
        ),
        pytest.param(
            dropping_check("runtime_invariants", "output_grain"),
            ["runtime_invariants.output_grain"],
            "not_reproduced",
            id="check missing from the evidence",
        ),
        pytest.param(failing_static_checks, ["static_checks"], "not_reproduced", id="static"),
    ],
)
def test_each_check_result_is_compared_with_the_evidence(
    published_copy: PublishedProduct,
    policy: Path,
    mutate: Mutate,
    differences: list[str],
    outcome: str,
) -> None:
    resign(published_copy, mutate)

    report = replay(published_copy, policy, accept_tolerance=1e-9)

    assert report.outcome == outcome
    assert names(report) == differences


def test_a_signed_run_whose_audit_fails_here_too_is_not_reproduced(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A producer whose tool signs a failed audit; the replay fails the same checks the same way."""
    correct = published_copy.example_dir / "models" / "mart_daily_revenue.sql"
    sql = published_copy.root / "drop_day.sql"
    # Passes the static checks, but loses a day of revenue, so two invariants fail.
    sql.write_text(
        f"SELECT * FROM ({correct.read_text(encoding='utf-8')}) "
        "WHERE order_date <> DATE '2026-10-01'",
        encoding="utf-8",
    )
    real_runner_audit = wap_runner_module.audit

    def signs_anyway(*args: Any) -> AuditOutcome:
        return dataclasses.replace(real_runner_audit(*args), stage=None)

    monkeypatch.setattr(wap_runner_module, "audit", signs_anyway)
    result = run_pipeline(
        published_copy.contract_path,
        published_copy.publish_dir,
        published_copy.keys.private_path,
        sql_path=sql,
        run_fuzzer=False,
    )
    assert result.run_dir is not None, result
    evidence = run_artifacts(result.run_dir, PRODUCT).evidence
    failed = {c.id for c in load_evidence(evidence)[0].payload.runtime_invariants if not c.passed}
    assert failed == {CONSERVATION, "inv_reference_equivalence"}

    report = replay_module.replay(
        published_copy.contract_path, evidence, policy, sql_path=sql, accept_tolerance=1.0
    )

    assert (report.outcome, report.exit_code) == ("not_reproduced", 1)
    assert names(report) == ["audit"]
    assert "invariants" in report.differences[0].detail
    assert report.max_float_rel_diff is None


def test_static_checks_that_fail_here_are_not_reproduced_though_the_evidence_agrees(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    resign(published_copy, failing_static_checks)
    recorded = load_evidence(published_copy.artifacts.evidence)[0].payload.static_checks
    monkeypatch.setattr(replay_module, "check_sql", lambda spec, sql: recorded)

    report = replay(published_copy, policy, accept_tolerance=1.0)

    assert (report.outcome, report.exit_code) == ("not_reproduced", 1)
    assert names(report) == ["static_checks"]
    assert "SEM003" in report.differences[0].detail
    assert report.max_float_rel_diff is None


def test_a_fuzzer_that_fails_here_is_not_reproduced_though_the_evidence_agrees(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fuzz = replay_module.fuzz
    witness = CounterexampleWitness(inputs={}, output=[], failures=[])

    def failing_fuzz(*args: Any) -> FuzzResult:
        rerun: FuzzResult = real_fuzz(*args)
        return rerun.model_copy(update={"passed": False, "witness": witness})

    monkeypatch.setattr(replay_module, "fuzz", failing_fuzz)
    resign(published_copy, setting(False, "fuzz_checks", "passed"))

    report = replay(published_copy, policy, run_fuzzer=True, accept_tolerance=1.0)

    assert (report.outcome, report.exit_code) == ("not_reproduced", 1)
    assert names(report) == ["fuzz_checks"]
    assert report.max_float_rel_diff is None


def drifting(edit: Callable[[pa.Table], pa.Table]) -> Audit:
    """An audit whose output file differs from the real one by edit."""

    def audit(loaded: LoadedContract, tables: Mapping[str, pa.Table], out_dir: Path) -> Any:
        outcome = real_audit(loaded, tables, out_dir)
        path = out_dir / outcome.output.path
        pq.write_table(edit(pq.read_table(path)), path)
        digest = compute_table_digest(path)[1]
        output = outcome.output.model_copy(update={"logical_digest_sha256": digest})
        return dataclasses.replace(outcome, output=output)

    return audit


def moving_first_cell(column: str) -> Callable[[pa.Table], pa.Table]:
    """Moves the first cell of column by 1e-12 relative."""

    def edit(table: pa.Table) -> pa.Table:
        return edited(table, column, lambda values: [values[0] * (1 + 1e-12), *values[1:]])

    return edit


move_one_cell = moving_first_cell("net_revenue")


def move_one_cell_and_drop_the_last_row(table: pa.Table) -> pa.Table:
    return move_one_cell(table).slice(0, table.num_rows - 1)


def add_a_moved_copy_of_the_first_row(table: pa.Table) -> pa.Table:
    return pa.concat_tables([table, move_one_cell(table.slice(0, 1))])


@pytest.mark.parametrize(
    ("tolerance", "outcome", "exit_code"),
    [
        pytest.param(None, "not_reproduced", 1, id="no tolerance"),
        pytest.param(1e-9, "reproduced_within_tolerance", 0, id="within 1e-9"),
        pytest.param(1e-13, "not_reproduced", 1, id="beyond 1e-13"),
    ],
)
def test_float_drift_reports_the_largest_relative_difference(
    published: PublishedProduct,
    policy: Path,
    monkeypatch: pytest.MonkeyPatch,
    tolerance: float | None,
    outcome: str,
    exit_code: int,
) -> None:
    monkeypatch.setattr(replay_module, "audit", drifting(move_one_cell))

    report = replay(published, policy, accept_tolerance=tolerance)

    assert (report.outcome, report.exit_code) == (outcome, exit_code)
    assert names(report) == ["artifacts.output"]
    assert report.max_float_rel_diff == pytest.approx(1e-12, rel=1e-3)
    assert "net_revenue" in report.differences[0].detail


def test_missing_row_is_not_reproduced_whatever_the_tolerance(
    published: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay_module, "audit", drifting(move_one_cell_and_drop_the_last_row))

    report = replay(published, policy, accept_tolerance=1.0)

    assert report.outcome == "not_reproduced"
    assert names(report) == ["artifacts.output"]
    assert report.max_float_rel_diff is None
    assert "only in the published output" in report.differences[0].detail


def test_unreadable_published_output_is_not_reproduced(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay_module, "audit", drifting(move_one_cell))
    published_copy.artifacts.data.unlink()

    report = replay(published_copy, policy, accept_tolerance=1e-9)

    assert report.outcome == "not_reproduced"
    assert names(report) == ["artifacts.output"]
    assert report.max_float_rel_diff is None
    assert "cannot read" in report.differences[0].detail


def test_row_that_shares_its_grain_with_another_is_not_reproduced(
    published: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(replay_module, "audit", drifting(add_a_moved_copy_of_the_first_row))

    report = replay(published, policy, accept_tolerance=1e-9)

    assert report.outcome == "not_reproduced"
    assert names(report) == ["artifacts.output"]
    assert report.max_float_rel_diff is None
    assert "grain" in report.differences[0].detail


def test_published_output_that_is_not_the_signed_one_is_not_compared(
    published_copy: PublishedProduct, policy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file swapped in near the replay's output must not pass for the signed output."""
    monkeypatch.setattr(replay_module, "audit", drifting(move_one_cell))
    data = published_copy.artifacts.data
    pq.write_table(moving_first_cell("gross_revenue")(pq.read_table(data)), data)

    report = replay(published_copy, policy, accept_tolerance=1e-9)

    assert report.outcome == "not_reproduced"
    assert names(report) == ["artifacts.output"]
    assert report.max_float_rel_diff is None
    assert "signed fingerprint" in report.differences[0].detail


STAMPS_CONTRACT = """
apiVersion: "verielt/v1"
kind: "DataProductContract"
metadata: { name: stamps, version: "1.0.0", owner: tests, description: Sightings by number. }
inputs:
  items:
    path: ./items.parquet
    grain: [item_id]
    columns:
      item_id: { type: BIGINT, nullable: false }
      number: { type: BIGINT, nullable: false }
transformation: { dialect: duckdb, sql_path: ./stamps.sql }
output:
  grain: [number]
  columns:
    number: { type: BIGINT, nullable: false }
    seen: { type: "SEEN_TYPE", nullable: false }
invariants: []
"""


def add_one_nanosecond(table: pa.Table) -> pa.Table:
    index = table.schema.get_field_index("seen")
    later = pc.add(table.column(index), pa.scalar(1, pa.duration("ns")))
    return table.set_column(index, table.schema.field(index), later)


def next_number(table: pa.Table) -> pa.Table:
    return edited(table, "number", lambda values: [value + 1 for value in values])


@pytest.mark.parametrize(
    ("aggregate", "kind", "edit", "detail"),
    [
        pytest.param(
            "MIN(seen)",
            "TIMESTAMP_NS",
            add_one_nanosecond,
            "seen at number=1: replay '1970-01-01 00:00:00.000000002'; "
            "signed '1970-01-01 00:00:00.000000001'",
            id="compared as text",
        ),
        pytest.param(
            "LIST(seen ORDER BY seen)",
            "TIMESTAMP_NS[]",
            next_number,
            "cannot compare cells",
            id="Python cannot hold",
        ),
    ],
)
def test_nanosecond_cells_give_a_difference_not_an_error(
    tmp_path: Path,
    keys: KeyInfo,
    monkeypatch: pytest.MonkeyPatch,
    aggregate: str,
    kind: str,
    edit: Callable[[pa.Table], pa.Table],
    detail: str,
) -> None:
    contract = tmp_path / "contract.yaml"
    contract.write_text(STAMPS_CONTRACT.replace("SEEN_TYPE", kind), encoding="utf-8")
    (tmp_path / "stamps.sql").write_text(
        f"SELECT number, {aggregate} AS seen FROM items GROUP BY number", encoding="utf-8"
    )
    seen = pa.array([1, 1000], pa.timestamp("ns"))
    items = pa.table({"item_id": [1, 2], "number": [1, 1], "seen": seen})
    pq.write_table(items, tmp_path / "items.parquet")
    result = run_pipeline(contract, tmp_path / "publish", keys.private_path, run_fuzzer=False)
    assert result.run_dir is not None, result
    policy = write_policy("stamps", contract, keys.public_path, tmp_path / "policy.yaml")
    monkeypatch.setattr(replay_module, "audit", drifting(edit))

    report = replay_module.replay(
        contract, run_artifacts(result.run_dir, "stamps").evidence, policy, accept_tolerance=1.0
    )

    assert report.outcome == "not_reproduced"
    assert names(report) == ["artifacts.output"]
    assert detail in report.differences[0].detail


def add_to_first_gross_revenue(path: Path) -> None:
    edit_column(path, "gross_revenue", lambda values: [values[0] + 1.0, *values[1:]])


def drop_first_order_id(path: Path) -> None:
    edit_column(path, "_prov_orders", lambda values: [values[0][1:], *values[1:]])


@pytest.mark.parametrize(
    ("artifact", "change", "name", "detail"),
    [
        pytest.param(
            "data", add_to_first_gross_revenue, "artifacts.output", "signed fingerprint", id="cell"
        ),
        pytest.param("data", Path.unlink, "artifacts.output", "cannot read", id="output gone"),
        pytest.param(
            "provenance", Path.unlink, "artifacts.provenance", "cannot read", id="sidecar gone"
        ),
        pytest.param(
            "provenance",
            drop_first_order_id,
            "artifacts.provenance",
            "signed fingerprint",
            id="sidecar ID",
        ),
    ],
)
def test_a_published_file_beside_the_evidence_that_is_not_the_signed_one_is_not_reproduced(
    published_copy: PublishedProduct,
    policy: Path,
    artifact: str,
    change: Callable[[Path], None],
    name: str,
    detail: str,
) -> None:
    """The replay matches the evidence, but the files a consumer would read do not."""
    change(getattr(published_copy.artifacts, artifact))

    report = replay(published_copy, policy, accept_tolerance=1.0)

    assert (report.outcome, report.exit_code) == ("not_reproduced", 1)
    assert names(report) == [name]
    assert detail in report.differences[0].detail
    assert report.max_float_rel_diff is None


@pytest.mark.parametrize("tolerance", [-1e-9, math.nan, math.inf])
def test_tolerance_that_is_not_a_finite_non_negative_number_raises(
    published: PublishedProduct, policy: Path, tolerance: float
) -> None:
    with pytest.raises(VerieltError, match="accept_tolerance"):
        replay(published, policy, accept_tolerance=tolerance)


def test_fuzz_rerun_with_the_recorded_seed_is_reproduced(
    published: PublishedProduct, policy: Path
) -> None:
    report = replay(published, policy, run_fuzzer=True)

    assert report.outcome == "reproduced", report.differences
    version = hypothesis.__version__
    assert report.versions["hypothesis"] == VersionPair(version, version)


def test_fuzz_counts_are_compared_and_another_hypothesis_is_inconclusive(
    published_copy: PublishedProduct, policy: Path
) -> None:
    def more_examples(payload: dict[str, Any]) -> None:
        payload["fuzz_checks"]["examples_run"] += 1

    resign(published_copy, more_examples, setting("0.0.1", "fuzz_checks", "engine_version"))

    report = replay(published_copy, policy, run_fuzzer=True)

    assert (report.outcome, report.exit_code) == ("inconclusive", 1)
    assert names(report) == ["fuzz_checks.examples_run"]
    assert report.versions["hypothesis"] == VersionPair("0.0.1", hypothesis.__version__)


def test_hypothesis_version_is_compared_only_when_the_fuzzer_runs(
    published_copy: PublishedProduct, policy: Path
) -> None:
    resign(published_copy, setting("0.0.1", "fuzz_checks", "engine_version"))

    report = replay(published_copy, policy)

    assert report.outcome == "reproduced"
    assert "hypothesis" not in report.versions


def test_evidence_without_a_fuzz_run_skips_the_fuzz_comparison(
    published_copy: PublishedProduct, policy: Path
) -> None:
    resign(published_copy, setting(None, "fuzz_checks"))

    report = replay(published_copy, policy, run_fuzzer=True)

    assert report.outcome == "reproduced"
    assert "hypothesis" not in report.versions
    assert any("no fuzz run" in note for note in report.notes)
