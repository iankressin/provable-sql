import math
import operator
from collections.abc import Callable
from decimal import Decimal
from functools import partial
from typing import Any

import duckdb

from verielt.contracts import (
    AssertionSpec,
    ConservationSpec,
    InvariantSpec,
    LoadedContract,
    OutputSpec,
    ReferenceEquivalenceSpec,
    RowPreservationSpec,
)
from verielt.results import CheckResult, Scalar
from verielt.runtime.engine import column_types, normalize_type, quote_identifier, run_into
from verielt.verification.input_checks import (
    Check,
    CheckError,
    Outcome,
    count_check,
    duplicate_keys_sql,
    null_rows_sql,
    one_value,
    type_mismatches,
)

OUTPUT_TABLE = "__output__"
REFERENCE_TABLE = "__ref_output__"
# TRUE on every row of a side, so NULL after the full outer join means the key is missing there.
PRESENT = '"__present__"'
FLOAT_TYPES = frozenset({"DOUBLE", "FLOAT"})
RELATIONS: dict[str, Callable[[int, int], bool]] = {
    "eq": operator.eq,
    "le": operator.le,
    "ge": operator.ge,
}


def evaluate_invariants(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract
) -> list[CheckResult]:
    return [check.run(conn) for check in invariant_checks(contract)]


def invariant_checks(contract: LoadedContract) -> list[Check]:
    output = contract.spec.output
    grain = output.grain or []
    return [
        *(
            Check(item.id, item.type, item.description, _measure(item, contract))
            for item in contract.spec.invariants
        ),
        count_check(
            "output_grain",
            "output_grain",
            f"the output has one row per ({', '.join(grain)})",
            duplicate_keys_sql(OUTPUT_TABLE, grain),
        ),
        count_check(
            "output_not_null",
            "output_not_null",
            "the output has no NULL in a column declared nullable: false",
            null_rows_sql(OUTPUT_TABLE, output.columns),
        ),
        Check(
            "output_types",
            "output_types",
            "the output has exactly the declared columns, each with its declared type",
            partial(_output_types, output),
        ),
    ]


def _measure(
    invariant: InvariantSpec, contract: LoadedContract
) -> Callable[[duckdb.DuckDBPyConnection], Outcome]:
    match invariant:
        case ConservationSpec():
            return partial(_conservation, invariant)
        case AssertionSpec():
            return partial(_assertion, invariant)
        case RowPreservationSpec():
            return partial(_row_preservation, invariant)
        case ReferenceEquivalenceSpec():
            return partial(
                _reference_equivalence,
                contract.reference_sql[invariant.id],
                _differences_sql(contract.spec.output, invariant.tolerance),
                invariant.tolerance,
            )


def _conservation(invariant: ConservationSpec, conn: duckdb.DuckDBPyConnection) -> Outcome:
    lhs = _finite_number(one_value(conn, invariant.lhs), "lhs")
    rhs = _finite_number(one_value(conn, invariant.rhs), "rhs")
    delta = _finite_number(abs(lhs - rhs), "the difference")
    return Outcome(
        passed=delta <= invariant.tolerance,
        lhs=lhs,
        rhs=rhs,
        delta=delta,
        tolerance=invariant.tolerance,
    )


def _assertion(invariant: AssertionSpec, conn: duckdb.DuckDBPyConnection) -> Outcome:
    observed = _scalar(one_value(conn, invariant.sql))
    return Outcome(
        passed=_equal(observed, invariant.expected),
        observed=observed,
        expected=invariant.expected,
    )


def _row_preservation(invariant: RowPreservationSpec, conn: duckdb.DuckDBPyConnection) -> Outcome:
    output_rows: int = one_value(conn, _row_count_sql(OUTPUT_TABLE))
    input_rows: int = one_value(conn, _row_count_sql(invariant.input))
    return Outcome(
        passed=RELATIONS[invariant.relation](output_rows, input_rows),
        lhs=float(output_rows),
        rhs=float(input_rows),
    )


def _reference_equivalence(
    reference_sql: str, differences_sql: str, tolerance: float, conn: duckdb.DuckDBPyConnection
) -> Outcome:
    run_into(conn, reference_sql, REFERENCE_TABLE)
    differences: int = one_value(conn, differences_sql)
    return Outcome(passed=differences == 0, observed=differences, expected=0, tolerance=tolerance)


def _output_types(output: OutputSpec, conn: duckdb.DuckDBPyConnection) -> Outcome:
    actual = column_types(conn, OUTPUT_TABLE)
    problems = [
        *type_mismatches(actual, output.columns),
        *(f"{name} is not declared" for name in actual if name not in output.columns),
    ]
    return Outcome(passed=not problems, error="; ".join(problems) or None)


def _differences_sql(output: OutputSpec, tolerance: float) -> str:
    grain = output.grain or []
    same_key = " AND ".join(
        f"o.{quote_identifier(column)} IS NOT DISTINCT FROM r.{quote_identifier(column)}"
        for column in grain
    )
    differs = [
        f"o.{PRESENT} IS NULL",
        f"r.{PRESENT} IS NULL",
        *(
            _cell_differs(quote_identifier(name), normalize_type(column.type or ""), tolerance)
            for name, column in output.columns.items()
            if name not in grain
        ),
    ]
    output_side = f"(SELECT *, TRUE AS {PRESENT} FROM {quote_identifier(OUTPUT_TABLE)}) o"
    reference_side = f"(SELECT *, TRUE AS {PRESENT} FROM {quote_identifier(REFERENCE_TABLE)}) r"
    # The join alone accepts a reference that repeats a key with equal cells; the row counts
    # do not.
    return (
        f"SELECT abs(({_row_count_sql(OUTPUT_TABLE)}) - ({_row_count_sql(REFERENCE_TABLE)})) + ("
        f"SELECT COUNT(*) FROM {output_side} FULL OUTER JOIN {reference_side} ON {same_key} "
        f"WHERE {' OR '.join(differs)})"
    )


def _cell_differs(column: str, type_name: str, tolerance: float) -> str:
    differs = f"o.{column} IS DISTINCT FROM r.{column}"
    if type_name not in FLOAT_TYPES:
        return differs
    within = f"COALESCE(abs(o.{column} - r.{column}) <= {tolerance!r}, FALSE)"
    return f"({differs} AND NOT {within})"


def _row_count_sql(table: str) -> str:
    return f"SELECT COUNT(*) FROM {quote_identifier(table)}"


def _finite_number(value: Any, side: str) -> float:
    if value is None:
        raise CheckError(f"{side} is NULL")
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise CheckError(f"{side} is not a number: {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise CheckError(f"{side} is not finite: {number}")
    return number


def _scalar(value: Any) -> Scalar | None:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, (float, Decimal)):
        return _finite_number(value, "the value")
    return str(value)


def _equal(observed: Scalar | None, expected: Scalar) -> bool:
    if _is_number(observed) and _is_number(expected):
        return observed == expected
    return type(observed) is type(expected) and observed == expected


def _is_number(value: Scalar | None) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
