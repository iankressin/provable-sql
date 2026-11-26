import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from hypothesis import strategies as st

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
DATES = [date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)]
TIMESTAMPS = [datetime(day.year, day.month, day.day, hour) for day in DATES for hour in (0, 12)]
TYPE = re.compile(r"(?P<name>[^(]+)(\((?P<parameters>[0-9, ]+)\))?")


@dataclass(frozen=True)
class Domain:
    values: st.SearchStrategy[Any]
    forced: Any


def _decimal(precision: int, scale: int) -> Domain:
    bound = min(Decimal(10) ** 6, Decimal(10) ** (precision - scale) - Decimal(10) ** -scale)
    values = st.decimals(-bound, bound, places=scale, allow_nan=False, allow_infinity=False)
    return Domain(values, min(Decimal(1), bound))


def _integer() -> Domain:
    return Domain(st.integers(-1_000_000, 1_000_000), 1)


# Each simple value comes first, so a witness shrinks to 0.0, a rate of 1.0 or USD.
DOMAINS: Mapping[tuple[str, Role], Callable[..., Domain]] = {
    ("DOUBLE", None): lambda: Domain(
        st.floats(-1e6, 1e6, allow_nan=False, allow_infinity=False)
        | st.sampled_from([0.0, -0.01, 1e-9, 1e6]),
        1.0,
    ),
    ("DOUBLE", "rate"): lambda: Domain(
        st.sampled_from([1.0, 1e-6, 100.0]) | st.floats(1e-6, 100), 1.0
    ),
    ("DECIMAL", None): _decimal,
    ("INTEGER", None): _integer,
    ("BIGINT", None): _integer,
    ("VARCHAR", None): lambda: Domain(
        st.text(alphabet="abcdefghij0123456789", min_size=1, max_size=6), "a"
    ),
    ("VARCHAR", "unit"): lambda: Domain(st.sampled_from(["USD", "EUR", "BRL"]), "USD"),
    ("DATE", None): lambda: Domain(st.sampled_from(DATES), DATES[0]),
    ("TIMESTAMP", None): lambda: Domain(st.sampled_from(TIMESTAMPS), TIMESTAMPS[0]),
    ("BOOLEAN", None): lambda: Domain(st.booleans(), True),
}


def database_strategy(contract: LoadedContract) -> st.SearchStrategy[Database]:
    inputs = contract.spec.inputs
    domains = input_domains(contract)
    order = relationship_order(contract.spec)

    @st.composite
    def databases(draw: st.DrawFn) -> Database:
        slots: dict[str, Slots] = {}
        for name in order:
            slots[name] = draw(_slots(inputs[name], domains[name], slots))
        return {name: [row for row in slots[name] if row is not None] for name in inputs}

    return databases()


def input_domains(contract: LoadedContract) -> dict[str, dict[str, Domain]]:
    return {
        name: {column: _domain(name, table, column) for column in table.columns}
        for name, table in contract.spec.inputs.items()
    }


def _domain(input_name: str, table: TableSpec, column: str) -> Domain:
    normalized = normalize_type(table.columns[column].type or "")
    parsed = TYPE.fullmatch(normalized)
    name = parsed["name"] if parsed else normalized
    domain = DOMAINS.get((name, _role(table, column))) or DOMAINS.get((name, None))
    if domain is None:
        supported = ", ".join(sorted({type_name for type_name, _ in DOMAINS}))
        raise ContractError(
            f"inputs.{input_name}.columns.{column}.type: the fuzzer cannot generate "
            f"{normalized} values; it supports {supported}"
        )
    parameters = parsed["parameters"] if parsed else None
    return domain(*(int(parameter) for parameter in (parameters or "").split(",") if parameter))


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


@st.composite
def _slots(
    draw: st.DrawFn, table: TableSpec, domains: Mapping[str, Domain], slots: Mapping[str, Slots]
) -> Slots:
    parents = [
        draw(_parent_candidates(slots[relationship.references.input]))
        for relationship in table.relationships
    ]
    child_keys = {column for relationship in table.relationships for column in relationship.columns}
    free = {
        column: st.none() | domains[column].values if spec.nullable else domains[column].values
        for column, spec in table.columns.items()
        if column not in child_keys
    }

    @st.composite
    def one_row(draw: st.DrawFn) -> Row | None:
        chosen = [draw(st.sampled_from(candidates)) for candidates in parents]
        row = {column: draw(free[column]) if column in free else None for column in table.columns}
        present = [parent for parent in chosen if parent is not None]
        return with_parent_keys(table, row, present) if len(present) == len(chosen) else None

    rows = draw(st.lists(st.none() | one_row(), min_size=MAX_ROWS, max_size=MAX_ROWS))
    return _without_repeated_keys(table, rows)


def _parent_candidates(parent: Slots) -> st.SearchStrategy[Slots]:
    # One shared parent gives the repeated keys a fan-out needs and leaves the others
    # childless; any slot spreads the children out.
    first_row = next((row for row in parent if row is not None), None)
    return st.sampled_from([[first_row], parent])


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
