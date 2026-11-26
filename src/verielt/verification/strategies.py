import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from functools import partial
from typing import Any, Literal, Self

import sqlglot
from hypothesis import strategies as st
from sqlglot import exp

from verielt.contracts import LoadedContract, TableSpec
from verielt.errors import ContractError
from verielt.runtime.engine import normalize_type
from verielt.verification.input_checks import relationship_order

Row = dict[str, Any]
Database = dict[str, list[Row]]
# Hypothesis 6.170 removes at most five neighbouring choices in one shrink step. That is too
# few to delete a row of several columns, and deleting a parent row would shift the index each
# child row holds. A slot is a row or None, so one changed choice empties it and moves nothing.
Slots = list[Row | None]
Role = Literal["rate", "unit"] | None

MAX_ROWS = 15
# A slot holds a row when this draws its highest value: one slot in four. At one in two the
# example's tables held so many refunds that its assumption discarded three cases in four.
SLOT_FILL = st.integers(0, 3)
DATES = [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]
TIMESTAMPS = [datetime(day.year, day.month, day.day, hour) for day in DATES for hour in (0, 12)]
TYPE = re.compile(r"(?P<name>[^(]+)(\((?P<parameters>[0-9, ]+)\))?")
INFINITY = Decimal("Infinity")
NO_VALUES = "its per-row checks leave no value the fuzzer can generate"


@dataclass(frozen=True)
class Interval:
    low: Decimal = -INFINITY
    high: Decimal = INFINITY
    low_open: bool = False
    high_open: bool = False

    def within(self, other: Self) -> Self:
        low, low_open = max((self.low, self.low_open), (other.low, other.low_open))
        high, high_closed = min((self.high, not self.high_open), (other.high, not other.high_open))
        return type(self)(low, high, low_open, not high_closed)

    def contains(self, value: float) -> bool:
        number = Decimal(value)
        above = number > self.low or (number == self.low and not self.low_open)
        below = number < self.high or (number == self.high and not self.high_open)
        return above and below

    def multiples(self, quantum: Decimal) -> range:
        low = (self.low / quantum).to_integral_value(ROUND_CEILING)
        high = (self.high / quantum).to_integral_value(ROUND_FLOOR)
        if self.low_open and low * quantum == self.low:
            low += 1
        if self.high_open and high * quantum == self.high:
            high -= 1
        return range(int(low), int(high) + 1)


EVERY_NUMBER = Interval()
SMALL = Interval(Decimal(-10), Decimal(10))
# A per-row check of the form `column > 5` narrows the column to the values that pass it.
NARROWINGS: Mapping[type, Callable[[Decimal], Interval]] = {
    exp.GT: lambda number: Interval(low=number, low_open=True),
    exp.GTE: lambda number: Interval(low=number),
    exp.LT: lambda number: Interval(high=number, high_open=True),
    exp.LTE: lambda number: Interval(high=number),
}
MIRRORED: Mapping[type, type] = {
    exp.GT: exp.LT,
    exp.GTE: exp.LTE,
    exp.LT: exp.GT,
    exp.LTE: exp.GTE,
}


@dataclass(frozen=True)
class Domain:
    values: st.SearchStrategy[Any]
    forced: Any


def _small_whole_numbers(
    allowed: Interval, convert: Callable[[int], Any]
) -> list[st.SearchStrategy[Any]]:
    whole = SMALL.within(allowed).multiples(Decimal(1))
    return [st.integers(whole[0], whole[-1]).map(convert)] if whole else []


def _double(outer: Interval, pool: Sequence[float], checked: Interval) -> Domain:
    allowed = outer.within(checked)
    if allowed.low > allowed.high or (
        allowed.low == allowed.high and (allowed.low_open or allowed.high_open)
    ):
        raise ContractError(NO_VALUES)
    in_pool = [value for value in pool if allowed.contains(value)]
    floats = st.floats(
        float(allowed.low),
        float(allowed.high),
        exclude_min=allowed.low_open,
        exclude_max=allowed.high_open,
        allow_nan=False,
        allow_infinity=False,
    )
    pooled = [st.sampled_from(in_pool)] if in_pool else []
    return Domain(st.one_of(*_small_whole_numbers(allowed, float), *pooled, floats), 1.0)


def _decimal(checked: Interval, precision: int, scale: int) -> Domain:
    quantum = Decimal(10) ** -scale
    bound = min(Decimal(10) ** 6, Decimal(10) ** (precision - scale) - quantum)
    allowed = Interval(-bound, bound).within(checked)
    grid = allowed.multiples(quantum)
    if not grid:
        raise ContractError(NO_VALUES)
    decimals = st.decimals(
        grid[0] * quantum, grid[-1] * quantum, places=scale, allow_nan=False, allow_infinity=False
    )
    small = _small_whole_numbers(allowed, lambda number: Decimal(number).quantize(quantum))
    return Domain(st.one_of(*small, decimals), min(Decimal(1), bound))


def _integer(checked: Interval) -> Domain:
    allowed = Interval(Decimal(-1_000_000), Decimal(1_000_000)).within(checked)
    whole = allowed.multiples(Decimal(1))
    if not whole:
        raise ContractError(NO_VALUES)
    integers = st.integers(whole[0], whole[-1])
    return Domain(st.one_of(*_small_whole_numbers(allowed, int), integers), 1)


def _fixed(values: st.SearchStrategy[Any], forced: Any) -> Callable[[Interval], Domain]:
    return lambda _checked: Domain(values, forced)


# Small whole numbers come first in each numeric domain, so a witness shrinks to an order of
# 1.0 with refunds of 1.0 and not to the pool's 1e6 and 1e-9.
DOMAINS: Mapping[tuple[str, Role], Callable[..., Domain]] = {
    ("DOUBLE", None): partial(
        _double, Interval(Decimal(-1_000_000), Decimal(1_000_000)), [0.0, -0.01, 1e-9, 1e6]
    ),
    ("DOUBLE", "rate"): partial(
        _double, Interval(Decimal("1e-6"), Decimal(100)), [1.0, 1e-6, 100.0]
    ),
    ("DECIMAL", None): _decimal,
    ("INTEGER", None): _integer,
    ("BIGINT", None): _integer,
    ("VARCHAR", None): _fixed(
        st.text(alphabet="abcdefghij0123456789", min_size=1, max_size=6), "a"
    ),
    ("VARCHAR", "unit"): _fixed(st.sampled_from(["USD", "EUR", "BRL"]), "USD"),
    ("DATE", None): _fixed(st.sampled_from(DATES), DATES[0]),
    ("TIMESTAMP", None): _fixed(st.sampled_from(TIMESTAMPS), TIMESTAMPS[0]),
    ("BOOLEAN", None): _fixed(st.booleans(), True),
}


def database_strategy(contract: LoadedContract) -> st.SearchStrategy[Database]:
    inputs = contract.spec.inputs
    order = relationship_order(contract.spec)
    free = {
        name: _free_columns(inputs[name], domains)
        for name, domains in input_domains(contract).items()
    }

    @st.composite
    def databases(draw: st.DrawFn) -> Database:
        slots: dict[str, Slots] = {}
        for name in order:
            table = inputs[name]
            parents = [
                st.sampled_from(_parent_candidates(draw, slots[relationship.references.input]))
                for relationship in table.relationships
            ]
            slot = _slot(table, free[name], parents)
            slots[name] = _without_repeated_keys(table, [draw(slot) for _ in range(MAX_ROWS)])
        return {name: [row for row in slots[name] if row is not None] for name in inputs}

    return databases()


def input_domains(contract: LoadedContract) -> dict[str, dict[str, Domain]]:
    domains = {}
    for name, table in contract.spec.inputs.items():
        checked = _checked_intervals(name, table)
        domains[name] = {
            column: _domain(name, table, column, checked.get(column, EVERY_NUMBER))
            for column in table.columns
        }
    return domains


def _domain(input_name: str, table: TableSpec, column: str, checked: Interval) -> Domain:
    field = f"inputs.{input_name}.columns.{column}"
    normalized = normalize_type(table.columns[column].type or "")
    parsed = TYPE.fullmatch(normalized)
    name = parsed["name"] if parsed else normalized
    domain = DOMAINS.get((name, _role(table, column))) or DOMAINS.get((name, None))
    if domain is None:
        supported = ", ".join(sorted({type_name for type_name, _ in DOMAINS}))
        raise ContractError(
            f"{field}.type: the fuzzer cannot generate {normalized} values; it supports {supported}"
        )
    parameters = (parsed["parameters"] or "") if parsed else ""
    try:
        return domain(
            checked, *(int(parameter) for parameter in parameters.split(",") if parameter)
        )
    except ContractError as exc:
        raise ContractError(f"{field}: {exc}") from exc


def _checked_intervals(input_name: str, table: TableSpec) -> dict[str, Interval]:
    declared = {column.lower(): column for column in table.columns}
    intervals: dict[str, Interval] = {}
    for check in table.checks:
        try:
            comparison = sqlglot.parse_one(check.sql, read="duckdb").unnest()
        except sqlglot.errors.SqlglotError:
            continue
        kind = type(comparison)
        if kind not in NARROWINGS:
            continue
        column, number = comparison.this.unnest(), comparison.expression.unnest()
        if isinstance(number, exp.Column):
            column, number, kind = number, column, MIRRORED[kind]
        name = _column_name(column, input_name, declared)
        if name is None or not number.is_number:
            continue
        narrowed = NARROWINGS[kind](Decimal(number.to_py()))
        intervals[name] = intervals.get(name, EVERY_NUMBER).within(narrowed)
    return intervals


def _column_name(
    column: exp.Expression, input_name: str, declared: Mapping[str, str]
) -> str | None:
    if not isinstance(column, exp.Column) or column.db or column.catalog:
        return None
    if column.table and column.table.lower() != input_name.lower():
        return None
    return declared.get(column.name.lower())


def _role(table: TableSpec, column: str) -> Role:
    if table.columns[column].converts is not None:
        return "rate"
    unit_columns = {
        unit_column
        for spec in table.columns.values()
        for unit_column in (spec.unit_column, spec.converts and spec.converts.unit_column)
    }
    return "unit" if column in unit_columns else None


def with_parent_keys(table: TableSpec, row: Row, parents: Sequence[Row]) -> Row:
    keyed = dict(row)
    for relationship, parent in zip(table.relationships, parents, strict=True):
        references = relationship.references.columns
        for column, parent_column in zip(relationship.columns, references, strict=True):
            keyed[column] = parent[parent_column]
    return keyed


def _free_columns(
    table: TableSpec, domains: Mapping[str, Domain]
) -> dict[str, st.SearchStrategy[Any]]:
    child_keys = {column for relationship in table.relationships for column in relationship.columns}
    return {
        column: st.none() | domains[column].values if spec.nullable else domains[column].values
        for column, spec in table.columns.items()
        if column not in child_keys
    }


@st.composite
def _slot(
    draw: st.DrawFn,
    table: TableSpec,
    free: Mapping[str, st.SearchStrategy[Any]],
    parents: Sequence[st.SearchStrategy[Row | None]],
) -> Row | None:
    if draw(SLOT_FILL) < 3:
        return None
    chosen = [draw(parent) for parent in parents]
    # The columns are drawn even under an empty parent slot, so emptying a parent does not
    # shift the choices of the slots after this one.
    row = {column: draw(free[column]) if column in free else None for column in table.columns}
    parent_rows = [parent for parent in chosen if parent is not None]
    if len(parent_rows) < len(chosen):
        return None
    return with_parent_keys(table, row, parent_rows)


def _parent_candidates(draw: st.DrawFn, parent: Slots) -> Slots:
    # One shared parent gives the repeated keys a fan-out needs and leaves the others
    # childless; any slot spreads the children out.
    if draw(st.booleans()):
        return parent
    return [next((row for row in parent if row is not None), None)]


def _without_repeated_keys(table: TableSpec, slots: Slots) -> Slots:
    unique_keys = [
        table.grain or [],
        *(
            relationship.columns
            for relationship in table.relationships
            if relationship.cardinality == "one_to_one"
        ),
    ]
    seen: list[set[tuple[Any, ...]]] = [set() for _ in unique_keys]
    unique: Slots = []
    for row in slots:
        keys = [] if row is None else [_key(columns, row) for columns in unique_keys]
        if row is None or any(key in taken for key, taken in zip(keys, seen, strict=True)):
            unique.append(None)
            continue
        for key, taken in zip(keys, seen, strict=True):
            taken.add(key)
        unique.append(row)
    return unique


def _key(columns: Sequence[str], row: Row) -> tuple[Any, ...]:
    return tuple(row[column] for column in columns)
