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
from verielt.results import CheckResult
from verielt.runtime.engine import build_tables, connect, fetch_arrow, load_tables, lock_down
from verielt.verification import check_inputs
from verielt.verification.input_checks import assumptions_hold, drop_rows_failing_row_checks

Row = dict[str, Any]
Change = Callable[[dict[str, Any]], None]

DAY_1 = date(2026, 10, 1)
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


def with_placed_at(data: dict[str, Any]) -> None:
    data["inputs"]["orders"]["columns"]["placed_at"] = {"type": "TIMESTAMP", "nullable": True}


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


@pytest.mark.parametrize(("refund_amount", "hold"), [(100.0, True), (100.01, False)])
def test_assumptions_hold_unless_a_row_breaks_one(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract, refund_amount: float, hold: bool
) -> None:
    register(conn, contract, [order()], [refund(refund_amount=refund_amount)])

    assert assumptions_hold(conn, contract) is hold


def test_assumption_that_cannot_run_raises_instead_of_discarding(
    conn: duckdb.DuckDBPyConnection, contract_path: Path
) -> None:
    contract = edited(
        contract_path,
        lambda data: data["assumptions"][0].update(sql="SELECT COUNT(*) FROM no_such_table"),
    )
    register(conn, contract, [order()], [])

    with pytest.raises(ContractError, match="refunds_within_order.*no_such_table"):
        assumptions_hold(conn, contract)


@pytest.mark.parametrize("sql", ["SELECT FALSE", "SELECT NULL"])
def test_assumption_must_return_a_row_count(
    conn: duckdb.DuckDBPyConnection, contract_path: Path, sql: str
) -> None:
    contract = edited(contract_path, lambda data: data["assumptions"][0].update(sql=sql))
    register(conn, contract, [order()], [])

    result = by_id(check_inputs(conn, contract))["refunds_within_order"]

    assert not result.passed
    assert "count of violating rows" in (result.error or "")
