from collections.abc import Iterator

import duckdb
import pytest

from verielt.errors import ContractError
from verielt.runtime.engine import connect, lock_down, run_into

PAYLOAD = "SELECT 1 AS a; DROP TABLE orders; CREATE TABLE __prov__ (forged INTEGER)"
ORDER_IDS = [(1,), (2,), (3,)]


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = connect()
    conn.execute("CREATE TABLE orders (id INTEGER)")
    conn.executemany("INSERT INTO orders VALUES (?)", ORDER_IDS)
    lock_down(conn)
    yield conn
    conn.close()


def table_names(conn: duckdb.DuckDBPyConnection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT table_name FROM duckdb_tables()").fetchall()}


def order_ids(conn: duckdb.DuckDBPyConnection) -> list[tuple[int]]:
    return conn.execute("SELECT id FROM orders ORDER BY id").fetchall()


def test_multi_statement_payload_runs_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ContractError, match="found 3"):
        run_into(conn, PAYLOAD, "__output__")

    assert table_names(conn) == {"orders"}
    assert order_ids(conn) == ORDER_IDS


@pytest.mark.parametrize(
    ("sql", "kind"), [("DELETE FROM orders", "DELETE"), ("CREATE TABLE x (a INT)", "CREATE")]
)
def test_non_select_is_rejected(conn: duckdb.DuckDBPyConnection, sql: str, kind: str) -> None:
    with pytest.raises(ContractError, match=f"found {kind}"):
        run_into(conn, sql, "__output__")

    assert table_names(conn) == {"orders"}
    assert order_ids(conn) == ORDER_IDS


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id * 10 AS a FROM orders",
        "WITH scaled AS (SELECT id * 10 AS a FROM orders) SELECT a FROM scaled",
    ],
)
def test_select_creates_target_table(conn: duckdb.DuckDBPyConnection, sql: str) -> None:
    run_into(conn, sql, "__output__")

    rows = conn.execute("SELECT a FROM __output__ ORDER BY a").fetchall()
    assert rows == [(10,), (20,), (30,)]


def test_unparsable_sql_is_rejected(conn: duckdb.DuckDBPyConnection) -> None:
    with pytest.raises(ContractError, match="does not parse"):
        run_into(conn, "SELEC 1", "__output__")
