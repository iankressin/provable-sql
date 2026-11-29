from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pytest
import yaml

from verielt import load_contract
from verielt.contracts import LoadedContract
from verielt.errors import ContractError
from verielt.results import CheckResult, Scalar
from verielt.runtime.engine import build_tables, connect, fetch_arrow, load_tables, lock_down
from verielt.verification import check_inputs, evaluate_invariants
from verielt.verification.input_checks import broken_assumption, drop_rows_failing_row_checks

Row = dict[str, Any]
Change = Callable[[dict[str, Any]], None]

DAY_1, DAY_2, DAY_3 = date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)
INPUT_CHECK_IDS = [
    "input_schema:orders",
    "input_schema:refunds",
    "input_grain:orders",
    "input_not_null:orders",
    "gross_non_negative",
    "fx_positive",
    "input_grain:refunds",
    "input_not_null:refunds",
    "relationship:refunds:0",
    "refund_positive",
    "refunds_within_order",
]
INVARIANT_IDS = [
    "inv_money_conservation",
    "inv_non_negative_gross",
    "inv_reference_equivalence",
    "output_grain",
    "output_not_null",
    "output_types",
]
OUTPUT_SCHEMA = pa.schema(
    [
        ("order_date", pa.date32()),
        ("gross_revenue", pa.float64()),
        ("total_refunds", pa.float64()),
        ("net_revenue", pa.float64()),
    ]
)
CORRECT_OUTPUT = [(DAY_1, 100.0, 10.0, 90.0), (DAY_2, 50.0, 0.0, 50.0)]
SECOND_STATEMENT = "FALSE) IS NOT TRUE; SELECT COUNT(*) FROM orders WHERE (TRUE"


def order(order_id: str = "o1", **changes: Any) -> Row:
    row = {
        "order_id": order_id,
        "order_date": DAY_1,
        "currency": "USD",
        "gross_amount": 100.0,
        "fx_rate": 1.0,
    }
    return row | changes


def refund(refund_id: str = "r1", **changes: Any) -> Row:
    return {"refund_id": refund_id, "order_id": "o1", "refund_amount": 10.0} | changes


def output(*rows: tuple[Any, ...], schema: pa.Schema = OUTPUT_SCHEMA) -> pa.Table:
    return pa.Table.from_pylist(
        [dict(zip(schema.names, row, strict=True)) for row in rows], schema=schema
    )


def edited(contract_path: Path, change: Change) -> LoadedContract:
    data = yaml.safe_load(contract_path.read_text(encoding="utf-8"))
    change(data)
    contract_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return load_contract(contract_path)


def unchanged(data: dict[str, Any]) -> None:
    pass


def one_to_one(data: dict[str, Any]) -> None:
    data["inputs"]["refunds"]["relationships"][0]["cardinality"] = "one_to_one"


def nullable_gross_amount(data: dict[str, Any]) -> None:
    data["inputs"]["orders"]["columns"]["gross_amount"]["nullable"] = True


def grain_nullable_unset(data: dict[str, Any]) -> None:
    del data["inputs"]["orders"]["columns"]["order_id"]["nullable"]
    del data["output"]["columns"]["order_date"]["nullable"]


def with_placed_at(data: dict[str, Any]) -> None:
    data["inputs"]["orders"]["columns"]["placed_at"] = {"type": "TIMESTAMP", "nullable": True}


def invariant(data: dict[str, Any], invariant_id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(item for item in data["invariants"] if item["id"] == invariant_id)
    return found


def assertion_sql(sql: str, expected: Scalar = 0) -> Change:
    def change(data: dict[str, Any]) -> None:
        invariant(data, "inv_non_negative_gross").update(sql=sql, expected=expected)

    return change


def register(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract, orders: list[Row], refunds: list[Row]
) -> None:
    load_tables(conn, build_tables(contract.spec, {"orders": orders, "refunds": refunds}))


def by_id(results: list[CheckResult]) -> dict[str, CheckResult]:
    return {result.id: result for result in results}


def failed_ids(results: list[CheckResult]) -> set[str]:
    return {result.id for result in results if not result.passed}


@pytest.fixture
def contract(contract_path: Path) -> LoadedContract:
    return load_contract(contract_path)


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    with connect() as conn:
        lock_down(conn)
        yield conn


@pytest.fixture
def audited(conn: duckdb.DuckDBPyConnection, contract: LoadedContract) -> duckdb.DuckDBPyConnection:
    register(
        conn, contract, [order("o1"), order("o2", order_date=DAY_2, gross_amount=50.0)], [refund()]
    )
    conn.register("__output__", output(*CORRECT_OUTPUT))
    return conn


def test_valid_inputs_pass_every_check_in_relationship_order(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> None:
    register(conn, contract, [order()], [refund("r1"), refund("r2")])

    results = check_inputs(conn, contract)

    assert [result.id for result in results] == INPUT_CHECK_IDS
    assert failed_ids(results) == set()
    assert by_id(results)["refunds_within_order"].kind == "assumption"
    assert by_id(results)["refund_positive"].kind == "row_check"


INPUT_VIOLATIONS = [
    pytest.param(unchanged, [order(), order()], [], "input_grain:orders", id="duplicate grain"),
    pytest.param(
        unchanged,
        [order(currency=None)],
        [],
        "input_not_null:orders",
        id="NULL in a non-null column",
    ),
    pytest.param(
        grain_nullable_unset,
        [order(order_id=None)],
        [],
        "input_not_null:orders",
        id="NULL in a grain column that leaves nullable unset",
    ),
    pytest.param(
        unchanged, [order()], [refund(order_id="o9")], "relationship:refunds:0", id="orphan child"
    ),
    pytest.param(
        one_to_one,
        [order()],
        [refund("r1"), refund("r2")],
        "relationship:refunds:0",
        id="duplicate one_to_one key",
    ),
    pytest.param(
        unchanged,
        [order(gross_amount=-1.0)],
        [],
        "gross_non_negative",
        id="failing per-row check",
    ),
    pytest.param(
        nullable_gross_amount,
        [order(gross_amount=None)],
        [],
        "gross_non_negative",
        id="per-row check that evaluates to NULL",
    ),
    pytest.param(
        unchanged,
        [order()],
        [refund(refund_amount=100.01)],
        "refunds_within_order",
        id="broken assumption",
    ),
]


@pytest.mark.parametrize(("change", "orders", "refunds", "check_id"), INPUT_VIOLATIONS)
def test_each_input_check_catches_its_violation(
    conn: duckdb.DuckDBPyConnection,
    contract_path: Path,
    change: Change,
    orders: list[Row],
    refunds: list[Row],
    check_id: str,
) -> None:
    contract = edited(contract_path, change)
    register(conn, contract, orders, refunds)

    results = check_inputs(conn, contract)

    assert {result.id: result.observed for result in results if not result.passed} == {check_id: 1}


@pytest.mark.parametrize("change", [unchanged, one_to_one])
def test_relationship_check_ignores_a_null_child_key(
    conn: duckdb.DuckDBPyConnection, contract_path: Path, change: Change
) -> None:
    contract = edited(contract_path, change)
    register(conn, contract, [order()], [refund("r1", order_id=None), refund("r2", order_id=None)])

    assert failed_ids(check_inputs(conn, contract)) == {"input_not_null:refunds"}


def replace_column(table: pa.Table, name: str, values: pa.Array) -> pa.Table:
    return table.set_column(table.column_names.index(name), name, values)


SCHEMA_FAILURES = [
    pytest.param(
        lambda table: table.drop_columns(["currency"]),
        "currency is missing",
        id="missing declared column",
    ),
    pytest.param(
        lambda table: replace_column(table, "order_date", pa.array(["2026-10-01"] * 2)),
        "order_date is VARCHAR, declared DATE",
        id="DATE stored as VARCHAR",
    ),
    pytest.param(
        lambda table: replace_column(table, "placed_at", pa.array([None] * 2, pa.timestamp("ns"))),
        "placed_at is TIMESTAMP_NS, declared TIMESTAMP",
        id="TIMESTAMP stored as timestamp[ns]",
    ),
]


@pytest.mark.parametrize(("change_table", "error"), SCHEMA_FAILURES)
def test_schema_failure_fails_the_other_input_checks_without_running_them(
    conn: duckdb.DuckDBPyConnection,
    contract_path: Path,
    change_table: Callable[[pa.Table], pa.Table],
    error: str,
) -> None:
    contract = edited(contract_path, with_placed_at)
    duplicated = [order(placed_at=None), order(placed_at=None)]
    tables = build_tables(contract.spec, {"orders": duplicated})
    load_tables(conn, tables | {"orders": change_table(tables["orders"])})

    results = check_inputs(conn, contract)

    assert [result.id for result in results] == INPUT_CHECK_IDS
    schema, others = results[:2], results[2:]
    assert [(result.passed, result.error) for result in schema] == [(False, error), (True, None)]
    # Had the grain check run, it would have counted the repeated order instead.
    assert {(result.passed, result.observed, result.error) for result in others} == {
        (False, None, "input schema check failed")
    }


def test_input_schema_allows_an_extra_column(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> None:
    tables = build_tables(contract.spec, {"orders": [order()]})
    with_note = tables["orders"].append_column("note", pa.array(["gift"]))
    load_tables(conn, tables | {"orders": with_note})

    assert failed_ids(check_inputs(conn, contract)) == set()


def test_input_check_that_cannot_run_fails_with_the_error_text(
    conn: duckdb.DuckDBPyConnection, contract_path: Path
) -> None:
    contract = edited(
        contract_path,
        lambda data: data["inputs"]["orders"]["checks"][0].update(sql="no_such_column >= 0"),
    )
    register(conn, contract, [order()], [])

    results = check_inputs(conn, contract)

    assert failed_ids(results) == {"gross_non_negative"}
    assert "no_such_column" in (by_id(results)["gross_non_negative"].error or "")


def test_per_row_check_cannot_smuggle_in_a_second_statement(
    conn: duckdb.DuckDBPyConnection, contract_path: Path
) -> None:
    contract = edited(
        contract_path,
        lambda data: data["inputs"]["orders"]["checks"][0].update(sql=SECOND_STATEMENT),
    )
    register(conn, contract, [order()], [])

    result = by_id(check_inputs(conn, contract))["gross_non_negative"]

    # Run unguarded, the second statement counts no rows and the check would pass.
    assert not result.passed
    assert "exactly one SELECT statement, found 2" in (result.error or "")


def test_contract_sql_cannot_read_a_local_file(
    audited: duckdb.DuckDBPyConnection, contract_path: Path, tmp_path: Path
) -> None:
    local_file = tmp_path / "local.csv"
    local_file.write_text("a\n", encoding="utf-8")
    sql = f"SELECT COUNT(*) FROM read_csv('{local_file}')"

    def read_local_file(data: dict[str, Any]) -> None:
        data["assumptions"][0]["sql"] = sql
        invariant(data, "inv_non_negative_gross")["sql"] = sql

    contract = edited(contract_path, read_local_file)

    assumption = by_id(check_inputs(audited, contract))["refunds_within_order"]
    assertion = by_id(evaluate_invariants(audited, contract))["inv_non_negative_gross"]

    # The file has no rows, so each check would pass if it could read it.
    for result in (assumption, assertion):
        assert not result.passed
        assert "file system operations are disabled" in (result.error or "")


def test_dropping_rows_that_fail_a_check_drops_their_child_rows(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> None:
    orders = [order("o1"), order("o2", gross_amount=-1.0)]
    refunds = [
        refund("r1", order_id="o1"),
        refund("r2", order_id="o2"),
        refund("r3", order_id="o1", refund_amount=0.0),
        refund("r4", order_id="o1", refund_amount=None),
    ]
    register(conn, contract, orders, refunds)

    drop_rows_failing_row_checks(conn, contract)

    assert fetch_arrow(conn, "orders").to_pylist() == [order("o1")]
    assert fetch_arrow(conn, "refunds").to_pylist() == [refund("r1", order_id="o1")]


@pytest.mark.parametrize(
    ("refund_amount", "broken"), [(100.0, None), (100.01, "refunds_within_order")]
)
def test_broken_assumption_is_the_one_a_row_breaks(
    conn: duckdb.DuckDBPyConnection,
    contract: LoadedContract,
    refund_amount: float,
    broken: str | None,
) -> None:
    register(conn, contract, [order()], [refund(refund_amount=refund_amount)])

    assert broken_assumption(conn, contract) == broken


def test_assumption_that_cannot_run_raises_instead_of_discarding(
    conn: duckdb.DuckDBPyConnection, contract_path: Path
) -> None:
    contract = edited(
        contract_path,
        lambda data: data["assumptions"][0].update(sql="SELECT COUNT(*) FROM no_such_table"),
    )
    register(conn, contract, [order()], [])

    with pytest.raises(ContractError, match="refunds_within_order.*no_such_table"):
        broken_assumption(conn, contract)


@pytest.mark.parametrize("sql", ["SELECT FALSE", "SELECT NULL"])
def test_assumption_must_return_a_row_count(
    conn: duckdb.DuckDBPyConnection, contract_path: Path, sql: str
) -> None:
    contract = edited(contract_path, lambda data: data["assumptions"][0].update(sql=sql))
    register(conn, contract, [order()], [])

    result = by_id(check_inputs(conn, contract))["refunds_within_order"]

    assert not result.passed
    assert "count of violating rows" in (result.error or "")


def test_correct_output_passes_every_invariant(
    audited: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> None:
    results = evaluate_invariants(audited, contract)

    assert [result.id for result in results] == INVARIANT_IDS
    assert failed_ids(results) == set()
    conservation = by_id(results)["inv_money_conservation"]
    assert (conservation.lhs, conservation.rhs, conservation.delta, conservation.tolerance) == (
        150.0,
        150.0,
        0.0,
        0.01,
    )
    assert conservation.description == (
        "Net revenue plus refunds equals raw gross order amounts in USD, within one cent."
    )


@pytest.mark.parametrize(("net_revenue", "passed"), [(90.009, True), (90.02, False)])
def test_conservation_allows_a_difference_up_to_the_tolerance(
    audited: duckdb.DuckDBPyConnection, contract: LoadedContract, net_revenue: float, passed: bool
) -> None:
    audited.register("__output__", output((DAY_1, 100.0, 10.0, net_revenue), CORRECT_OUTPUT[1]))

    result = by_id(evaluate_invariants(audited, contract))["inv_money_conservation"]

    assert result.passed is passed
    assert result.delta == pytest.approx(net_revenue - 90.0)


def plain_sum(data: dict[str, Any]) -> None:
    invariant(data, "inv_money_conservation")["lhs"] = "SELECT SUM(net_revenue) FROM __output__"


NOT_A_FINITE_NUMBER = [
    pytest.param(plain_sum, [], "lhs is NULL", id="NULL"),
    pytest.param(
        unchanged, [(DAY_1, 100.0, 10.0, float("inf"))], "lhs is not finite: inf", id="infinity"
    ),
]


@pytest.mark.parametrize(("change", "rows", "error"), NOT_A_FINITE_NUMBER)
def test_conservation_fails_on_a_side_that_is_not_a_finite_number(
    audited: duckdb.DuckDBPyConnection,
    contract_path: Path,
    change: Change,
    rows: list[tuple[Any, ...]],
    error: str,
) -> None:
    contract = edited(contract_path, change)
    audited.register("__output__", output(*rows))

    result = by_id(evaluate_invariants(audited, contract))["inv_money_conservation"]

    assert (result.passed, result.error) == (False, error)


def test_assertion_fails_when_the_value_differs_from_expected(
    audited: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> None:
    audited.register("__output__", output((DAY_1, -100.0, 10.0, -110.0), CORRECT_OUTPUT[1]))

    result = by_id(evaluate_invariants(audited, contract))["inv_non_negative_gross"]

    assert (result.passed, result.observed, result.expected) == (False, 1, 0)


ASSERTION_VALUES = [
    ("SELECT 0.0", 0, True),
    ("SELECT CAST(0 AS DOUBLE)", 0, True),
    ("SELECT 1", 1.0, True),
    ("SELECT FALSE", 0, False),
    ("SELECT '0'", 0, False),
    ("SELECT NULL", 0, False),
    ("SELECT 'ok'", "ok", True),
    ("SELECT 'OK'", "ok", False),
    ("SELECT TRUE", True, True),
    ("SELECT 1", True, False),
]


@pytest.mark.parametrize(("sql", "expected", "passed"), ASSERTION_VALUES)
def test_assertion_compares_numbers_as_numbers_and_the_rest_exactly(
    audited: duckdb.DuckDBPyConnection,
    contract_path: Path,
    sql: str,
    expected: Scalar,
    passed: bool,
) -> None:
    contract = edited(contract_path, assertion_sql(sql, expected))

    result = by_id(evaluate_invariants(audited, contract))["inv_non_negative_gross"]

    assert result.passed is passed
    assert result.error is None


ASSERTION_ERRORS = [
    ("SELECT no_such_column FROM __output__", "no_such_column"),
    ("SELECT 1, 2", "one row with one column, got 2 columns"),
    ("SELECT 1 WHERE FALSE", "one row with one column, got 0 rows"),
    ("SELECT 'nan'::DOUBLE", "not finite"),
    ("DELETE FROM orders", "must be a SELECT statement, found DELETE"),
]


@pytest.mark.parametrize(("sql", "error"), ASSERTION_ERRORS)
def test_invariant_that_cannot_run_fails_with_the_error_text(
    audited: duckdb.DuckDBPyConnection, contract_path: Path, sql: str, error: str
) -> None:
    contract = edited(contract_path, assertion_sql(sql))

    results = evaluate_invariants(audited, contract)

    assert failed_ids(results) == {"inv_non_negative_gross"}
    assert error in (by_id(results)["inv_non_negative_gross"].error or "")


def with_row_preservation(data: dict[str, Any]) -> None:
    data["invariants"] += [
        {
            "id": f"rows_{relation}",
            "description": f"Output rows {relation} orders.",
            "type": "row_preservation",
            "input": "orders",
            "relation": relation,
        }
        for relation in ("eq", "le", "ge")
    ]


ROW_COUNTS = [
    (1, {"rows_eq": False, "rows_le": True, "rows_ge": False}),
    (2, {"rows_eq": True, "rows_le": True, "rows_ge": True}),
    (3, {"rows_eq": False, "rows_le": False, "rows_ge": True}),
]


@pytest.mark.parametrize(("output_rows", "passed"), ROW_COUNTS)
def test_row_preservation_compares_output_rows_with_input_rows(
    audited: duckdb.DuckDBPyConnection,
    contract_path: Path,
    output_rows: int,
    passed: dict[str, bool],
) -> None:
    contract = edited(contract_path, with_row_preservation)
    days = [DAY_1, DAY_2, DAY_3][:output_rows]
    audited.register("__output__", output(*((day, 1.0, 0.0, 1.0) for day in days)))

    results = by_id(evaluate_invariants(audited, contract))

    assert {check_id: results[check_id].passed for check_id in passed} == passed
    assert (results["rows_le"].lhs, results["rows_le"].rhs) == (float(output_rows), 2.0)


REFERENCE_COMPARISONS = [
    pytest.param(list(reversed(CORRECT_OUTPUT)), 0, id="reordered rows"),
    pytest.param(
        [(DAY_1, 100.004, 10.0, 90.004), (DAY_2, 50.0, 0.0, 50.0)], 0, id="float noise in tolerance"
    ),
    pytest.param([(DAY_1, 100.02, 10.0, 90.0), CORRECT_OUTPUT[1]], 1, id="float beyond tolerance"),
    pytest.param(CORRECT_OUTPUT[:1], 2, id="missing grain key"),
    pytest.param([*CORRECT_OUTPUT, (DAY_3, 0.0, 0.0, 0.0)], 2, id="grain key the reference lacks"),
    pytest.param([CORRECT_OUTPUT[0], (DAY_2, 50.0, None, 50.0)], 1, id="NULL against a value"),
]


@pytest.mark.parametrize(("rows", "differences"), REFERENCE_COMPARISONS)
def test_reference_equivalence_joins_on_grain_and_compares_cells(
    audited: duckdb.DuckDBPyConnection,
    contract: LoadedContract,
    rows: list[tuple[Any, ...]],
    differences: int,
) -> None:
    audited.register("__output__", output(*rows))

    result = by_id(evaluate_invariants(audited, contract))["inv_reference_equivalence"]

    assert (result.passed, result.observed, result.expected, result.tolerance) == (
        differences == 0,
        differences,
        0,
        0.01,
    )


def test_reference_equivalence_fails_when_the_reference_repeats_a_row(
    audited: duckdb.DuckDBPyConnection, example_dir: Path, contract_path: Path
) -> None:
    reference = example_dir / "models" / "ref_daily_revenue.sql"
    once = reference.read_text(encoding="utf-8")
    reference.write_text(f"SELECT * FROM ({once}) UNION ALL SELECT * FROM ({once})")

    results = evaluate_invariants(audited, load_contract(contract_path))

    assert failed_ids(results) == {"inv_reference_equivalence"}


def test_reference_equivalence_counts_a_key_missing_from_either_side(
    audited: duckdb.DuckDBPyConnection, example_dir: Path, contract_path: Path
) -> None:
    reference = example_dir / "models" / "ref_daily_revenue.sql"
    reference.write_text("SELECT DISTINCT order_date FROM orders", encoding="utf-8")

    def keep_only_the_grain(data: dict[str, Any]) -> None:
        data["output"]["columns"] = {"order_date": {"type": "DATE", "nullable": False}}

    contract = edited(contract_path, keep_only_the_grain)
    days = pa.schema([("order_date", pa.date32())])
    audited.register("__output__", output((DAY_1,), (DAY_3,), schema=days))

    result = by_id(evaluate_invariants(audited, contract))["inv_reference_equivalence"]

    # Both sides hold two rows and no other cell exists to differ.
    assert (result.passed, result.observed) == (False, 2)


OUTPUT_CHECK_FAILURES = [
    pytest.param(
        output(CORRECT_OUTPUT[0], CORRECT_OUTPUT[0]), "output_grain", 1, None, id="repeated grain"
    ),
    pytest.param(
        output((DAY_1, 100.0, 10.0, None)), "output_not_null", 1, None, id="NULL in non-null"
    ),
    pytest.param(
        output(
            (DAY_1, 100, 10.0, 90.0),
            schema=OUTPUT_SCHEMA.set(1, pa.field("gross_revenue", pa.int32())),
        ),
        "output_types",
        None,
        "gross_revenue is INTEGER, declared DOUBLE",
        id="wrong type",
    ),
    pytest.param(
        output((DAY_1, 100.0, 10.0), schema=OUTPUT_SCHEMA.remove(3)),
        "output_types",
        None,
        "net_revenue is missing",
        id="missing column",
    ),
    pytest.param(
        output(
            (DAY_1, 100.0, 10.0, 90.0, "gift"),
            schema=OUTPUT_SCHEMA.append(pa.field("note", pa.string())),
        ),
        "output_types",
        None,
        "note is not declared",
        id="undeclared column",
    ),
]


def test_output_grain_column_that_leaves_nullable_unset_holds_no_null(
    audited: duckdb.DuckDBPyConnection, contract_path: Path
) -> None:
    contract = edited(contract_path, grain_nullable_unset)
    audited.register("__output__", output((None, 100.0, 10.0, 90.0)))

    result = by_id(evaluate_invariants(audited, contract))["output_not_null"]

    assert (result.passed, result.observed) == (False, 1)


@pytest.mark.parametrize(("table", "check_id", "observed", "error"), OUTPUT_CHECK_FAILURES)
def test_each_always_run_output_check_catches_its_violation(
    audited: duckdb.DuckDBPyConnection,
    contract: LoadedContract,
    table: pa.Table,
    check_id: str,
    observed: int | None,
    error: str | None,
) -> None:
    audited.register("__output__", table)

    result = by_id(evaluate_invariants(audited, contract))[check_id]

    assert (result.passed, result.observed, result.error) == (False, observed, error)
