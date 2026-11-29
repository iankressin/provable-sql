from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from graphlib import TopologicalSorter
from typing import Any

import duckdb

from verielt.contracts import (
    ColumnSpec,
    DataProductContract,
    LoadedContract,
    RelationshipSpec,
    TableSpec,
)
from verielt.errors import ContractError
from verielt.results import CheckKind, CheckResult, Scalar
from verielt.runtime.engine import column_types, normalize_type, query, quote_identifier, run_into


class CheckError(Exception):
    """A query result no check can accept: the wrong shape, NULL, or a value that is not finite."""


@dataclass(frozen=True)
class Outcome:
    passed: bool
    lhs: float | None = None
    rhs: float | None = None
    delta: float | None = None
    tolerance: float | None = None
    observed: Scalar | None = None
    expected: Scalar | None = None
    error: str | None = None


@dataclass(frozen=True)
class Check:
    id: str
    kind: CheckKind
    description: str | None
    measure: Callable[[duckdb.DuckDBPyConnection], Outcome]

    def run(self, conn: duckdb.DuckDBPyConnection) -> CheckResult:
        try:
            outcome = self.measure(conn)
        except (duckdb.Error, ContractError, CheckError) as exc:
            return self.fail(str(exc))
        return self._result(outcome)

    def fail(self, error: str) -> CheckResult:
        return self._result(Outcome(passed=False, error=error))

    def _result(self, outcome: Outcome) -> CheckResult:
        return CheckResult(
            id=self.id, kind=self.kind, description=self.description, **asdict(outcome)
        )


def check_inputs(conn: duckdb.DuckDBPyConnection, contract: LoadedContract) -> list[CheckResult]:
    spec = contract.spec
    order = relationship_order(spec)
    schema = [_schema_check(name, spec.inputs[name]).run(conn) for name in order]
    data_checks = [
        *(check for name in order for check in _table_checks(name, spec.inputs[name])),
        *_assumption_checks(spec),
    ]
    if all(result.passed for result in schema):
        return schema + [check.run(conn) for check in data_checks]
    return schema + [check.fail("input schema check failed") for check in data_checks]


def drop_rows_failing_row_checks(conn: duckdb.DuckDBPyConnection, contract: LoadedContract) -> None:
    spec = contract.spec
    for name in relationship_order(spec):
        table = spec.inputs[name]
        keep = [
            *(f"{_parenthesized(check.sql)} IS TRUE" for check in table.checks),
            *(f"NOT {_is_orphan(name, relationship)}" for relationship in table.relationships),
        ]
        if not keep:
            continue
        kept_rows = f"SELECT * FROM {quote_identifier(name)} WHERE {' AND '.join(keep)}"
        try:
            run_into(conn, kept_rows, name)
        except duckdb.Error as exc:
            raise ContractError(f"inputs.{name}.checks: cannot run: {exc}") from exc


def broken_assumption(conn: duckdb.DuckDBPyConnection, contract: LoadedContract) -> str | None:
    for check in _assumption_checks(contract.spec):
        result = check.run(conn)
        # A discard on error would let a broken assumption pass every fuzz run.
        if result.error is not None:
            raise ContractError(f"assumption {result.id}: {result.error}")
        if not result.passed:
            return result.id
    return None


def relationship_order(spec: DataProductContract) -> list[str]:
    sorter = TopologicalSorter(
        {
            name: [relationship.references.input for relationship in table.relationships]
            for name, table in spec.inputs.items()
        }
    )
    return list(sorter.static_order())


def count_check(check_id: str, kind: CheckKind, description: str | None, sql: str) -> Check:
    def measure(conn: duckdb.DuckDBPyConnection) -> Outcome:
        violations = one_value(conn, sql)
        if type(violations) is not int:
            raise CheckError(f"query must return a count of violating rows, got {violations!r}")
        return Outcome(passed=violations == 0, observed=violations, expected=0)

    return Check(check_id, kind, description, measure)


def one_value(conn: duckdb.DuckDBPyConnection, sql: str) -> Any:
    rows = query(conn, sql)
    if len(rows) != 1:
        raise CheckError(f"query must return one row with one column, got {len(rows)} rows")
    if len(rows[0]) != 1:
        raise CheckError(f"query must return one row with one column, got {len(rows[0])} columns")
    return rows[0][0]


def duplicate_keys_sql(table: str, columns: Sequence[str], where: str = "TRUE") -> str:
    keys = ", ".join(quote_identifier(column) for column in columns)
    return (
        f"SELECT COUNT(*) FROM (SELECT 1 FROM {quote_identifier(table)} WHERE {where} "
        f"GROUP BY {keys} HAVING COUNT(*) > 1)"
    )


def null_rows_sql(table: str, columns: Mapping[str, ColumnSpec]) -> str:
    nulls = " OR ".join(
        f"{quote_identifier(name)} IS NULL"
        for name, column in columns.items()
        if column.nullable is False
    )
    return f"SELECT COUNT(*) FROM {quote_identifier(table)} WHERE {nulls or 'FALSE'}"


def type_mismatches(actual: Mapping[str, str], declared: Mapping[str, ColumnSpec]) -> list[str]:
    problems = []
    for name, column in declared.items():
        expected = normalize_type(column.type or "")
        found = actual.get(name)
        if found is None:
            problems.append(f"{name} is missing")
        elif found != expected:
            problems.append(f"{name} is {found}, declared {expected}")
    return problems


def _schema_check(name: str, table: TableSpec) -> Check:
    def measure(conn: duckdb.DuckDBPyConnection) -> Outcome:
        problems = type_mismatches(column_types(conn, name), table.columns)
        return Outcome(passed=not problems, error="; ".join(problems) or None)

    return Check(
        f"input_schema:{name}",
        "input_schema",
        f"{name} has every declared column with its declared type",
        measure,
    )


def _table_checks(name: str, table: TableSpec) -> Iterator[Check]:
    grain = table.grain or []
    yield count_check(
        f"input_grain:{name}",
        "input_grain",
        f"{name} has one row per ({', '.join(grain)})",
        duplicate_keys_sql(name, grain),
    )
    yield count_check(
        f"input_not_null:{name}",
        "input_not_null",
        f"{name} has no NULL in a column declared nullable: false",
        null_rows_sql(name, table.columns),
    )
    for index, relationship in enumerate(table.relationships):
        yield count_check(
            f"relationship:{name}:{index}",
            "relationship",
            _relationship_description(name, relationship),
            _relationship_sql(name, relationship),
        )
    for check in table.checks:
        yield count_check(
            check.id,
            "row_check",
            check.description,
            f"SELECT COUNT(*) FROM {quote_identifier(name)} "
            f"WHERE {_parenthesized(check.sql)} IS NOT TRUE",
        )


def _assumption_checks(spec: DataProductContract) -> list[Check]:
    return [
        count_check(assumption.id, "assumption", assumption.description, assumption.sql)
        for assumption in spec.assumptions
    ]


def _parenthesized(sql: str) -> str:
    # The line breaks keep a trailing "--" comment in the contract's SQL from eating the ")".
    return f"(\n{sql}\n)"


def _is_orphan(child: str, relationship: RelationshipSpec) -> str:
    child_table = quote_identifier(child)
    parent_table = quote_identifier(relationship.references.input)
    pairs = list(zip(relationship.columns, relationship.references.columns, strict=True))
    has_key = " AND ".join(
        f"{child_table}.{quote_identifier(column)} IS NOT NULL" for column, _ in pairs
    )
    same_key = " AND ".join(
        f"{parent_table}.{quote_identifier(parent)} = {child_table}.{quote_identifier(column)}"
        for column, parent in pairs
    )
    return f"({has_key} AND NOT EXISTS (SELECT 1 FROM {parent_table} WHERE {same_key}))"


def _relationship_sql(child: str, relationship: RelationshipSpec) -> str:
    orphans = (
        f"SELECT COUNT(*) FROM {quote_identifier(child)} WHERE {_is_orphan(child, relationship)}"
    )
    if relationship.cardinality == "many_to_one":
        return orphans
    has_key = " AND ".join(
        f"{quote_identifier(column)} IS NOT NULL" for column in relationship.columns
    )
    repeated = duplicate_keys_sql(child, relationship.columns, has_key)
    return f"SELECT ({orphans}) + ({repeated})"


def _relationship_description(child: str, relationship: RelationshipSpec) -> str:
    references = relationship.references
    once = ", at most once" if relationship.cardinality == "one_to_one" else ""
    return (
        f"every {child} ({', '.join(relationship.columns)}) exists in "
        f"{references.input} ({', '.join(references.columns)}){once}"
    )
