import time
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import duckdb
import pyarrow as pa
import pytest

from verielt import load_contract
from verielt.errors import ContractError
from verielt.runtime import engine
from verielt.runtime.engine import (
    build_tables,
    check_contract_sql,
    column_types,
    connect,
    fetch_arrow,
    load_tables,
    lock_down,
    normalize_type,
    run_into,
)

PAYLOAD = "SELECT 1 AS a; DROP TABLE orders; CREATE TABLE __prov__ (forged INTEGER)"
ORDER_IDS = [1, 2, 3]
ORDERS = pa.table({"id": pa.array(ORDER_IDS, pa.int32())})
CTE_DELETE = "WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d"
CTE_WRITES = [
    CTE_DELETE,
    "WITH d AS (INSERT INTO orders VALUES (4) RETURNING *) SELECT * FROM d",
    "WITH d AS (UPDATE orders SET id = 0 RETURNING *) SELECT * FROM d",
]


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = connect()
    load_tables(conn, {"orders": ORDERS})
    lock_down(conn)
    yield conn
    conn.close()


def relation_names(conn: duckdb.DuckDBPyConnection) -> set[str]:
    rows = conn.execute("SELECT table_name FROM information_schema.tables").fetchall()
    return {row[0] for row in rows}


def base_table_names(conn: duckdb.DuckDBPyConnection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT table_name FROM duckdb_tables()").fetchall()}


def order_ids(conn: duckdb.DuckDBPyConnection) -> list[int]:
    return [row[0] for row in conn.execute("SELECT id FROM orders ORDER BY id").fetchall()]


def test_multi_statement_payload_runs_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ContractError, match="found 3"):
        run_into(conn, PAYLOAD, "__output__")

    assert relation_names(conn) == {"orders"}
    assert order_ids(conn) == ORDER_IDS


@pytest.mark.parametrize(
    ("sql", "kind"), [("DELETE FROM orders", "DELETE"), ("CREATE TABLE x (a INT)", "CREATE")]
)
def test_non_select_is_rejected(conn: duckdb.DuckDBPyConnection, sql: str, kind: str) -> None:
    with pytest.raises(ContractError, match=f"found {kind}"):
        run_into(conn, sql, "__output__")

    assert relation_names(conn) == {"orders"}
    assert order_ids(conn) == ORDER_IDS


@pytest.mark.parametrize("sql", CTE_WRITES)
def test_write_inside_cte_leaves_inputs_unchanged(
    conn: duckdb.DuckDBPyConnection, sql: str
) -> None:
    with pytest.raises(duckdb.Error):
        run_into(conn, sql, "__output__")

    assert order_ids(conn) == ORDER_IDS


def test_connection_with_base_table_is_refused() -> None:
    conn = connect()
    try:
        conn.execute("CREATE TABLE orders (id INTEGER)")
        conn.executemany("INSERT INTO orders VALUES (?)", [[order_id] for order_id in ORDER_IDS])
        lock_down(conn)

        with pytest.raises(RuntimeError, match="base tables: orders"):
            run_into(conn, CTE_DELETE, "__output__")

        assert order_ids(conn) == ORDER_IDS
    finally:
        conn.close()


@pytest.mark.parametrize(
    "settings",
    [[], ["SET enable_external_access = false"], ["SET lock_configuration = true"]],
)
def test_connection_not_locked_down_is_refused(settings: list[str]) -> None:
    with connect() as conn:
        for setting in settings:
            conn.execute(setting)

        with pytest.raises(RuntimeError, match="locked-down"):
            check_contract_sql(conn, "SELECT 1")


def test_copy_inside_cte_writes_no_file(conn: duckdb.DuckDBPyConnection, tmp_path: Path) -> None:
    target = tmp_path / "out.csv"

    with pytest.raises(duckdb.PermissionException):
        run_into(conn, f"WITH c AS (COPY (SELECT 1) TO '{target}') SELECT * FROM c", "__output__")

    assert not target.exists()


def test_python_variables_are_not_readable_by_name() -> None:
    leak = ORDERS  # noqa: F841  read only by name, through DuckDB's replacement scan

    with connect() as conn, pytest.raises(duckdb.CatalogException):
        conn.execute("SELECT * FROM leak")


@pytest.fixture
def tokyo_local_zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # On a machine already in UTC the test would pass even without TimeZone = 'UTC'.
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.usefixtures("tokyo_local_zone")
def test_zoned_timestamps_leave_in_utc() -> None:
    with connect() as conn:
        lock_down(conn)
        run_into(conn, "SELECT TIMESTAMPTZ '2026-10-01 12:00:00+02' AS t", "__output__")

        assert fetch_arrow(conn, "__output__").schema.field("t").type.tz == "UTC"


@pytest.mark.parametrize(
    ("name", "normalized"), [("HUGEINT", "DECIMAL(38,0)"), ("FLOAT8", "DOUBLE")]
)
def test_normalize_type_gives_arrow_round_trip_type(name: str, normalized: str) -> None:
    assert normalize_type(name) == normalized


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id * 10 AS a FROM orders",
        "WITH scaled AS (SELECT id * 10 AS a FROM orders) SELECT a FROM scaled",
    ],
)
def test_select_result_is_registered_as_view(conn: duckdb.DuckDBPyConnection, sql: str) -> None:
    run_into(conn, sql, "__output__")

    assert base_table_names(conn) == set()
    assert fetch_arrow(conn, "__output__").to_pylist() == [{"a": 10}, {"a": 20}, {"a": 30}]
    assert column_types(conn, "__output__") == {"a": "INTEGER"}


def test_run_into_replaces_earlier_result(conn: duckdb.DuckDBPyConnection) -> None:
    run_into(conn, "SELECT id AS a FROM orders", "__output__")
    run_into(conn, "SELECT id * 10 AS b FROM orders WHERE id > 1", "__output__")

    assert fetch_arrow(conn, "__output__").to_pylist() == [{"b": 20}, {"b": 30}]


def test_unparsable_sql_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ContractError, match="does not parse"):
        run_into(conn, "SELEC 1", "__output__")


def test_build_tables_returns_every_input_typed(
    contract_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = load_contract(contract_path).spec
    opened: list[duckdb.DuckDBPyConnection] = []

    def recording_connect() -> duckdb.DuckDBPyConnection:
        opened.append(connect())
        return opened[-1]

    monkeypatch.setattr(engine, "connect", recording_connect)
    order = {
        "order_id": "o1",
        "order_date": date(2026, 10, 1),
        "currency": "USD",
        "gross_amount": 12.5,
        "fx_rate": 1.0,
    }

    tables = build_tables(contract, {"orders": [order]})

    assert set(tables) == {"orders", "refunds"}
    assert tables["orders"].schema.field("order_date").type == pa.date32()
    assert tables["orders"].to_pylist() == [order]
    assert tables["refunds"].num_rows == 0
    assert tables["refunds"].column_names == list(contract.inputs["refunds"].columns)
    assert opened
    for opened_conn in opened:
        with pytest.raises(duckdb.ConnectionException, match="already closed"):
            opened_conn.execute("SELECT 1")
