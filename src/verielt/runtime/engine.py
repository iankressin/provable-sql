from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from functools import cache
from typing import TYPE_CHECKING, Any

import duckdb
import pyarrow as pa

from verielt.errors import ContractError

if TYPE_CHECKING:
    from verielt.contracts.models import DataProductContract


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(
        ":memory:",
        config={
            "threads": 1,
            "autoinstall_known_extensions": False,
            "autoload_known_extensions": False,
            "python_enable_replacements": False,
        },
    )
    # DuckDB 2.0.1 rejects TimeZone in the connect config once autoload is off.
    conn.execute("SET TimeZone = 'UTC'")
    return conn


def lock_down(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute("SET enable_external_access = false")
    conn.execute("SET lock_configuration = true")


def load_tables(conn: duckdb.DuckDBPyConnection, tables: Mapping[str, pa.Table]) -> None:
    for name, table in tables.items():
        conn.register(name, table)


def build_tables(
    contract: DataProductContract, rows: Mapping[str, Sequence[Mapping[str, Any]]]
) -> dict[str, pa.Table]:
    with connect() as conn:
        lock_down(conn)
        create_tables(conn, contract)
        for name in contract.inputs:
            insert_rows(conn, name, rows.get(name, ()))
        return {name: fetch_arrow(conn, name) for name in contract.inputs}


def create_tables(conn: duckdb.DuckDBPyConnection, contract: DataProductContract) -> None:
    for name, table in contract.inputs.items():
        columns = ", ".join(
            f"{quote_identifier(column)} {normalize_type(spec.type or '')}"
            for column, spec in table.columns.items()
        )
        conn.execute(f"CREATE TABLE {quote_identifier(name)} ({columns})")


def insert_rows(
    conn: duckdb.DuckDBPyConnection, name: str, rows: Sequence[Mapping[str, Any]]
) -> None:
    if not rows:
        return
    columns = list(rows[0])
    column_list = ", ".join(quote_identifier(column) for column in columns)
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(
        f"INSERT INTO {quote_identifier(name)} ({column_list}) VALUES ({placeholders})",
        [[row[column] for column in columns] for row in rows],
    )


def check_contract_sql(conn: duckdb.DuckDBPyConnection, sql: str) -> None:
    settings = conn.execute(
        "SELECT current_setting('enable_external_access'), current_setting('lock_configuration')"
    ).fetchall()
    if settings != [(False, True)]:
        raise RuntimeError("contract SQL must run on a locked-down connection")
    # DuckDB 2.0 runs DELETE, INSERT and UPDATE inside a CTE of a SELECT; only
    # Arrow views refuse those writes, so no base table may be in reach.
    base_tables = conn.execute("SELECT table_name FROM duckdb_tables()").fetchall()
    if base_tables:
        names = ", ".join(str(row[0]) for row in base_tables)
        raise RuntimeError(f"contract SQL must not run on a connection with base tables: {names}")
    try:
        statements = conn.extract_statements(sql)
    except duckdb.Error as exc:
        raise ContractError(f"contract SQL does not parse: {str(exc).splitlines()[0]}") from exc
    if len(statements) != 1:
        raise ContractError(
            f"contract SQL must be exactly one SELECT statement, found {len(statements)}"
        )
    kind = statements[0].type
    if kind != duckdb.StatementType.SELECT:
        raise ContractError(f"contract SQL must be a SELECT statement, found {kind.name}")


def run_into(conn: duckdb.DuckDBPyConnection, sql: str, table: str) -> None:
    check_contract_sql(conn, sql)
    conn.register(table, conn.sql(sql).to_arrow_table())


def query(conn: duckdb.DuckDBPyConnection, sql: str) -> list[tuple[Any, ...]]:
    check_contract_sql(conn, sql)
    return conn.execute(sql).fetchall()


def fetch_arrow(conn: duckdb.DuckDBPyConnection, table: str) -> pa.Table:
    return conn.sql(f"SELECT * FROM {quote_identifier(table)}").to_arrow_table()


def column_types(conn: duckdb.DuckDBPyConnection, table: str) -> dict[str, str]:
    rows = conn.execute(f"DESCRIBE {quote_identifier(table)}").fetchall()
    return {str(row[0]): str(row[1]) for row in rows}


@cache
def normalize_type(name: str) -> str:
    if not re.fullmatch(r"^[A-Za-z][A-Za-z0-9_ ]*(\([0-9, ]+\))?(\[\])?$", name):
        raise ContractError(
            f"unsupported type {name!r}; expected a name like VARCHAR, DECIMAL(18, 3) or INTEGER[]"
        )
    with connect() as conn:
        lock_down(conn)
        try:
            null = conn.sql(f"SELECT CAST(NULL AS {name}) AS v").to_arrow_table()
        except duckdb.Error as exc:
            raise ContractError(f"unknown type {name!r}: {str(exc).splitlines()[0]}") from exc
        conn.register("t", null)
        return column_types(conn, "t")["v"]
