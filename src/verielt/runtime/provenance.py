import re
import secrets
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, partial
from typing import Final, Literal

import duckdb
import pyarrow as pa
import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from verielt.contracts import ConservationSpec, LoadedContract, ReferenceEquivalenceSpec, TableSpec
from verielt.errors import ContractError
from verielt.results import CheckResult
from verielt.runtime.engine import column_types, connect, fetch_arrow, quote_identifier, run_into
from verielt.static_analysis.lineage import DIALECT, ScopeView, parse, scope_views
from verielt.verification.input_checks import Check, CheckError, Outcome, one_value
from verielt.verification.invariants import FLOAT_TYPES, OUTPUT_TABLE

ProvenanceMode = Literal["tuple_level", "table_level_fallback"]

CHECK_ID: Final = "provenance"
PROV_TABLE = "__prov__"
SOURCE_ALIAS = "__src"
LIST_TYPE = "VARCHAR[]"
EMPTY_LIST = f"CAST([] AS {LIST_TYPE})"
# Registered Arrow inputs live in DuckDB's temp catalog and resolve with these qualifiers.
INPUT_QUALIFIERS = frozenset({("", ""), ("", "main"), ("", "temp"), ("temp", "main")})
# Node types a SELECT scope may hold. Anything else falls back, so SQL can only reach a
# list column through constructs the rewrite understands, and a new DuckDB feature falls
# back until it is added here.
ALLOWED_NODES: tuple[type[exp.Expr], ...] = (
    exp.Select,
    exp.From,
    exp.Join,
    exp.Table,
    exp.TableAlias,
    exp.Subquery,
    exp.With,
    exp.CTE,
    exp.Values,
    exp.Where,
    exp.Group,
    exp.Rollup,
    exp.Cube,
    exp.GroupingSets,
    exp.Having,
    exp.Order,
    exp.Ordered,
    exp.Limit,
    exp.Offset,
    exp.Distinct,
    exp.Column,
    exp.Identifier,
    exp.Star,
    exp.Literal,
    exp.Null,
    exp.Boolean,
    exp.Alias,
    exp.Tuple,
    exp.Array,
    exp.Struct,
    exp.PropertyEQ,
    exp.Bracket,
    exp.DataType,
    exp.DataTypeParam,
    exp.ColumnDef,
    exp.Interval,
    exp.Var,
    exp.Binary,
    exp.Unary,
    exp.Predicate,
    exp.Case,
    exp.Cast,
    exp.Func,
    exp.IgnoreNulls,
    exp.RespectNulls,
    exp.Filter,
)
FUNCTION_KINDS = frozenset({"scalar", "aggregate", "macro"})
# DuckDB reads these keywords as calls to get_current_timestamp and its kin, which
# duckdb_functions() does not list under these names.
CLOCK_KEYWORDS = frozenset({"current_timestamp", "current_time", "localtimestamp", "localtime"})
# Nodes a scope walk steps past without visiting: the aliases on CTEs and FROM subqueries.
SCOPE_FRAME: tuple[type[exp.Expr], ...] = (exp.TableAlias, exp.Identifier)


class Unsupported(Exception):
    """A construct whose output rows the rewriter cannot trace to source rows."""

    def __init__(self, construct: str) -> None:
        super().__init__(f"row-level provenance does not support {construct}")


def _is_scalar_subquery(node: exp.Expr) -> bool:
    return (
        isinstance(node, exp.Subquery)
        and node.parent is not None
        and not isinstance(
            node.parent,
            exp.From | exp.Join | exp.In | exp.Lateral | exp.Subquery | exp.SetOperation,
        )
    )


def _is_star_modifier(node: exp.Expr) -> bool:
    if not isinstance(node, exp.Star):
        return False
    pattern = isinstance(node.parent, exp.Like | exp.ILike | exp.Glob | exp.RegexpFullMatch)
    # Any argument narrows or changes the star, so a modifier sqlglot adds later falls back too.
    return pattern or any(node.args.get(key) for key in exp.Star.arg_types)


# Checked over every statement before any rewrite. A set operation and PIVOT need no entry:
# the allow-list, or the check that every node was checked, names them.
UNSUPPORTED: tuple[tuple[str, Callable[[exp.Expr], bool]], ...] = (
    ("recursive CTE", lambda node: isinstance(node, exp.With) and bool(node.args.get("recursive"))),
    # sqlglot parses UNPIVOT as a Pivot node, which the allow-list would name PIVOT.
    ("UNPIVOT", lambda node: isinstance(node, exp.Pivot) and bool(node.args.get("unpivot"))),
    ("a window function", lambda node: isinstance(node, exp.Window)),
    ("IN (SELECT ...)", lambda node: isinstance(node, exp.In) and bool(node.args.get("query"))),
    ("a scalar subquery", _is_scalar_subquery),
    ("LATERAL", lambda node: isinstance(node, exp.Lateral)),
    ("SEMI JOIN", lambda node: isinstance(node, exp.Join) and node.kind == "SEMI"),
    ("ANTI JOIN", lambda node: isinstance(node, exp.Join) and node.kind == "ANTI"),
    ("COLUMNS(...)", lambda node: isinstance(node, exp.Columns)),
    ("a star modifier", _is_star_modifier),
    ("UNNEST", lambda node: isinstance(node, exp.Unnest | exp.Explode)),
)


@dataclass(frozen=True)
class Rewritten:
    sql: str
    # Each input the query reads, mapped to the column of the query's result that holds its list.
    columns: dict[str, str]


@dataclass(frozen=True)
class Fallback:
    reason: str


@dataclass(frozen=True)
class ProvenanceResult:
    fallback_reason: str | None
    # None when the provenance query failed or gave list columns the rewrite did not make.
    table: pa.Table | None
    inputs: tuple[str, ...]
    check: CheckResult

    @property
    def mode(self) -> ProvenanceMode:
        return "tuple_level" if self.fallback_reason is None else "table_level_fallback"


@dataclass(frozen=True)
class _ScopeOutput:
    inputs: tuple[str, ...]
    # The scope's column names, for expanding a star over it; None when one has no name.
    columns: list[str] | None


def prov_column(input_name: str) -> str:
    return f"_prov_{input_name}"


def source_row_id(alias: str, grain: Sequence[str]) -> exp.Expr:
    values = [_as_text(exp.column(column, table=alias, quoted=True)) for column in grain]
    if len(values) == 1:
        return values[0]
    # A DuckDB list needs one element type, and JSON keeps ("a|b", "c") apart from ("a", "b|c").
    return _as_text(exp.Anonymous(this="to_json", expressions=[exp.Array(expressions=values)]))


def capture_provenance(
    conn: duckdb.DuckDBPyConnection, sql: str, contract: LoadedContract
) -> ProvenanceResult:
    inputs = tuple(contract.spec.inputs)
    input_columns = {name: list(column_types(conn, name)) for name in inputs}
    rewritten = rewrite_for_provenance(sql, contract, input_columns)
    if isinstance(rewritten, Fallback):
        table = pa.table({"input": pa.array(inputs, pa.string())})
        return ProvenanceResult(rewritten.reason, table, inputs, _fallback_check(conn))
    grain = contract.spec.output.grain or []
    tolerance = _float_tolerance(contract)
    check = Check(
        CHECK_ID,
        CHECK_ID,
        "the provenance query gives the output's rows, with DOUBLE cells within the tolerance",
        partial(_rows_match, grain, tolerance),
    )
    try:
        _require_grain_values(conn, contract, rewritten.columns)
        run_into(conn, rewritten.sql, PROV_TABLE)
        _require_list_columns_last(conn, list(rewritten.columns.values()))
        # The provenance query is sqlglot's copy of the SQL, run a second time, so any change
        # between the two runs must show in the rows, not only in the grain keys.
        result = check.run(conn)
        run_into(conn, _sidecar_sql(grain, inputs, rewritten.columns), PROV_TABLE)
        _require_list_columns_last(conn, [prov_column(name) for name in inputs])
    except (duckdb.Error, ContractError, CheckError) as exc:
        return ProvenanceResult(None, None, inputs, check.fail(str(exc)))
    return ProvenanceResult(None, fetch_arrow(conn, PROV_TABLE), inputs, result)


def rewrite_for_provenance(
    sql: str,
    contract: LoadedContract,
    input_columns: Mapping[str, Sequence[str]] | None = None,
) -> Rewritten | Fallback:
    """input_columns gives each input's columns in DuckDB's order; the contract's by default."""
    inputs = contract.spec.inputs
    if input_columns is None:
        input_columns = {name: list(table.columns) for name, table in inputs.items()}
    try:
        statements = [statement for statement in sqlglot.parse(sql, read=DIALECT) if statement]
        for construct, found in UNSUPPORTED:
            if any(found(node) for statement in statements for node in statement.walk()):
                raise Unsupported(construct)
        # The output and the provenance query each draw their own value from such a function.
        for statement in statements:
            for node in statement.walk():
                name = _function_name(node)
                if name in _unstable_functions():
                    raise Unsupported(f"{name}, whose value can change from one run to the next")
        tree = parse(sql)
        nodes = list(tree.walk())
        # The SQL cannot know this suffix, so no column it names or builds can take a list's
        # place. DuckDB binds a repeated name to its first column without an error.
        token = _run_token()
        columns = {name: f"{prov_column(name)}_{token}" for name in inputs}
        _name_unaliased_subqueries(tree, token)
        views = scope_views(tree)
        checked: set[int] = set()
        for view in views:
            checked |= _checked_nodes(view)
        # A body sqlglot cannot scope, such as SUMMARIZE in a CTE, is in no scope's walk.
        for node in nodes:
            if id(node) not in checked and not isinstance(node, SCOPE_FRAME):
                raise Unsupported(node.key.upper())
        outputs: dict[Scope, _ScopeOutput] = {}
        for view in views:
            outputs[view.scope] = _instrument(view, outputs, inputs, input_columns, columns)
        traced = outputs[views[-1].scope].inputs
        return Rewritten(tree.sql(dialect=DIALECT), {name: columns[name] for name in traced})
    except Exception as exc:  # the plan turns any rewrite failure into table-level provenance
        if isinstance(exc, Unsupported):
            return Fallback(str(exc))
        return Fallback(f"{type(exc).__name__}: {exc}")


def _run_token() -> str:
    return secrets.token_hex(8)


def _name_unaliased_subqueries(tree: exp.Expr, token: str) -> None:
    # sqlglot names an unaliased FROM subquery "", which no column reference can use.
    unnamed = [
        node
        for node in tree.find_all(exp.Subquery)
        if isinstance(node.parent, exp.From | exp.Join) and not node.alias
    ]
    for index, node in enumerate(unnamed):
        node.set("alias", exp.TableAlias(this=exp.to_identifier(f"__from_{index}_{token}")))


def _instrument(
    view: ScopeView,
    outputs: Mapping[Scope, _ScopeOutput],
    inputs: Mapping[str, TableSpec],
    input_columns: Mapping[str, Sequence[str]],
    columns: Mapping[str, str],
) -> _ScopeOutput:
    select = view.scope.expression
    if isinstance(select, exp.Values):
        # VALUES rows come from constants, so they read no input.
        return _ScopeOutput((), _values_columns(select))
    assert isinstance(select, exp.Select), "the allow-list admits no other scope"
    _expand_stars(view, select, outputs, inputs, input_columns)
    names = [projection.alias_or_name for projection in select.expressions]
    aggregated = _aggregates(view)
    distinct = select.args.get("distinct")
    if distinct is not None and distinct.args.get("on") is None:
        if select.args.get("group") is not None:
            raise Unsupported("DISTINCT with GROUP BY")
        if not aggregated:
            # Grouping by every projection keeps the rows DISTINCT keeps and lets lists merge.
            select.set("distinct", None)
            select.set("group", exp.Group(all=True))
            aggregated = True
    reads = {
        alias: _source_inputs(source, outputs, inputs, columns)
        for alias, source in view.sources.items()
    }
    for step in view.joins:
        earlier = {name for alias in step.before for name in reads[alias]}
        shared = earlier.intersection(reads[step.alias])
        if step.join.method == "NATURAL" and shared:
            raise Unsupported(f"a NATURAL JOIN of two sources that both read {min(shared)}")
    lists: dict[str, list[exp.Expr]] = {}
    for alias, read in reads.items():
        for name in read:
            lists.setdefault(name, []).append(exp.column(columns[name], alias, quoted=True))
    traced = tuple(name for name in inputs if name in lists)
    for name in traced:
        value = _merge(lists[name], aggregated)
        select.select(exp.alias_(value, columns[name], quoted=True), append=True, copy=False)
    return _ScopeOutput(traced, names if all(names) else None)


def _checked_nodes(view: ScopeView) -> set[int]:
    """Raise unless the scope holds only nodes the rewrite understands; return their ids."""
    scope = view.scope
    if scope.is_subquery:
        raise Unsupported("a subquery outside FROM")
    # DuckDB reads a bare table or CTE alias as the whole row, list column included.
    aliases: set[str] = set()
    enclosing: Scope | None = scope
    while enclosing is not None:
        aliases |= {alias.lower() for alias in enclosing.selected_sources}
        enclosing = enclosing.parent
    checked: set[int] = set()
    for node in scope.walk():
        if isinstance(node, exp.Column) and not node.table and node.name.lower() in aliases:
            raise Unsupported("a table or CTE alias used as a value")
        if isinstance(node, exp.Anonymous):
            if not _duckdb_functions().get(node.name.lower(), set()) & FUNCTION_KINDS:
                raise Unsupported(f"the function {node.name}")
        elif not isinstance(node, ALLOWED_NODES) or (
            isinstance(node, exp.UDTF) and not isinstance(node, exp.Values)
        ):
            raise Unsupported(node.key.upper())
        checked.add(id(node))
    return checked


def _values_columns(values: exp.Values) -> list[str]:
    first = values.expressions[0] if values.expressions else None
    width = len(first.expressions) if isinstance(first, exp.Tuple) else 1
    return _renamed([f"col{index}" for index in range(width)], values.args.get("alias"))


def _expand_stars(
    view: ScopeView,
    select: exp.Select,
    outputs: Mapping[Scope, _ScopeOutput],
    inputs: Mapping[str, TableSpec],
    input_columns: Mapping[str, Sequence[str]],
) -> None:
    # Expanding stars here keeps every user projection from seeing a list column.
    from_ = select.args.get("from_")
    order = [from_.this.alias_or_name] if from_ is not None else []
    order += [step.alias for step in view.joins]
    by_alias = {alias.lower(): alias for alias in view.scope.selected_sources}
    merges_columns = any(
        step.join.args.get("using") or step.join.method == "NATURAL" for step in view.joins
    )
    expanded: list[exp.Expr] = []
    for projection in select.expressions:
        if isinstance(projection, exp.Star):
            if merges_columns:
                raise Unsupported("a star over a USING or NATURAL join")
            covered = order
        elif isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
            if projection.table.lower() not in by_alias:
                raise Unsupported("struct .*")
            covered = [by_alias[projection.table.lower()]]
        else:
            expanded.append(projection)
            continue
        for alias in covered:
            names = _source_columns(
                view.scope.selected_sources[alias], outputs, inputs, input_columns
            )
            expanded.extend(exp.column(name, table=alias, quoted=True) for name in names)
    select.set("expressions", expanded)
    for projection in expanded:
        for node in projection.find_all(exp.Star):
            if not isinstance(node.parent, exp.Count):
                raise Unsupported("struct .*")


def _source_columns(
    selected: tuple[exp.Expr, exp.Table | Scope],
    outputs: Mapping[Scope, _ScopeOutput],
    inputs: Mapping[str, TableSpec],
    input_columns: Mapping[str, Sequence[str]],
) -> list[str]:
    node, source = selected
    if isinstance(source, Scope):
        names = outputs[source].columns
        if names is None:
            raise Unsupported("a star over a column with no name")
        cte = source.expression.parent
        if isinstance(cte, exp.CTE):
            names = _renamed(names, cte.args.get("alias"))
    else:
        names = list(input_columns[_input_of(source, inputs)])
    return _renamed(names, node.args.get("alias"))


def _alias_columns(alias: exp.Expr | None) -> list[str]:
    if not isinstance(alias, exp.TableAlias):
        return []
    return [column.name for column in alias.columns]


def _renamed(names: list[str], alias: exp.Expr | None) -> list[str]:
    renamed = _alias_columns(alias)
    return renamed + names[len(renamed) :]


def _source_inputs(
    source: exp.Table | Scope,
    outputs: Mapping[Scope, _ScopeOutput],
    inputs: Mapping[str, TableSpec],
    columns: Mapping[str, str],
) -> tuple[str, ...]:
    if isinstance(source, Scope):
        return outputs[source].inputs
    name = _input_of(source, inputs)
    source.replace(_scan(source, columns[name], inputs[name].grain or []))
    return (name,)


def _input_of(table: exp.Table, inputs: Mapping[str, TableSpec]) -> str:
    qualifiers = (table.catalog.lower(), table.db.lower())
    if isinstance(table.this, exp.Identifier) and qualifiers in INPUT_QUALIFIERS:
        for name in inputs:
            if name.lower() == table.name.lower():
                return name
    raise Unsupported(f"reading {table.sql(dialect=DIALECT)}, which is not a contract input")


def _scan(table: exp.Table, column: str, grain: Sequence[str]) -> exp.Subquery:
    alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
    inner = table.copy()
    inner.set("alias", exp.TableAlias(this=exp.to_identifier(SOURCE_ALIAS)))
    ids = exp.Array(expressions=[source_row_id(SOURCE_ALIAS, grain)])
    scan = exp.select(exp.Star(), exp.alias_(ids, column, quoted=True))
    return exp.Subquery(this=scan.from_(inner), alias=alias.copy())


def _merge(lists: list[exp.Expr], aggregated: bool) -> exp.Expr:
    row = lists[0] if len(lists) == 1 else _call("list_concat", *lists)
    if aggregated:
        return _sorted_set(_call("flatten", _call("list", row)))
    return row if len(lists) == 1 else _sorted_set(row)


def _sorted_set(node: exp.Expr) -> exp.Expr:
    return _call("list_sort", _call("list_distinct", node))


def _aggregates(view: ScopeView) -> bool:
    select = view.scope.expression
    return (
        select.args.get("group") is not None
        or select.args.get("having") is not None
        or any(_is_aggregate(node) for node in view.scope.find_all(exp.Func))
    )


def _is_aggregate(node: exp.Expr) -> bool:
    if isinstance(node, exp.AggFunc):
        return True
    # sqlglot leaves some DuckDB aggregates, such as fsum and product, as anonymous calls.
    kinds = _duckdb_functions().get(node.name.lower(), set())
    return isinstance(node, exp.Anonymous) and "aggregate" in kinds


def _function_name(node: exp.Expr) -> str | None:
    if isinstance(node, exp.Anonymous):
        return node.name.lower()
    if not isinstance(node, exp.Func):
        return None
    # sqlglot's class names differ from DuckDB's (Rand is random), so read the name DuckDB gets.
    match = re.match(r"[A-Za-z_][A-Za-z0-9_]*", node.sql(dialect=DIALECT))
    return match.group(0).lower() if match else None


@cache
def _unstable_functions() -> frozenset[str]:
    """Names with no CONSISTENT overload, keywords that read the clock, and macros using them.

    A name with any CONSISTENT overload stays: DuckDB marks + and date_trunc on TIMESTAMPTZ
    CONSISTENT_WITHIN_QUERY only because they read the time zone, which both runs share.
    """
    with connect() as conn:
        rows = conn.execute(
            "SELECT lower(function_name), stability, lower(coalesce(macro_definition, '')) "
            "FROM duckdb_functions()"
        ).fetchall()
    stabilities: dict[str, set[str | None]] = {}
    macros: dict[str, str] = {}
    for name, stability, definition in rows:
        stabilities.setdefault(name, set()).add(stability)
        if definition:
            macros[name] = definition
    consistent = {name for name, kinds in stabilities.items() if "CONSISTENT" in kinds}
    unstable = {name for name, kinds in stabilities.items() if kinds - {None, "CONSISTENT"}}
    unstable = (unstable - consistent) | CLOCK_KEYWORDS
    # error() is VOLATILE because it raises, so a macro that calls it on bad input still
    # gives one answer per input.
    spreading = unstable - {"error"}
    while found := {
        name
        for name, definition in macros.items()
        if name not in spreading | consistent
        and spreading & set(re.findall(r"[a-z_][a-z0-9_]*", definition))
    }:
        spreading |= found
    return frozenset(unstable | spreading)


@cache
def _duckdb_functions() -> dict[str, set[str]]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT function_name, function_type FROM duckdb_functions()"
        ).fetchall()
    kinds: dict[str, set[str]] = {}
    for name, kind in rows:
        kinds.setdefault(str(name).lower(), set()).add(str(kind))
    return kinds


def _fallback_check(conn: duckdb.DuckDBPyConnection) -> CheckResult:
    check = Check(
        CHECK_ID,
        CHECK_ID,
        "the query falls back to table-level provenance",
        lambda _: Outcome(passed=True),
    )
    return check.run(conn)


def _require_grain_values(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract, traced: Iterable[str]
) -> None:
    # A NULL grain gives a NULL source ID, which list_distinct drops from a merged list.
    for name in traced:
        grain = contract.spec.inputs[name].grain or []
        nulls = " OR ".join(f"{quote_identifier(column)} IS NULL" for column in grain)
        count = one_value(conn, f"SELECT COUNT(*) FROM {quote_identifier(name)} WHERE {nulls}")
        if count:
            rows = "1 row" if count == 1 else f"{count} rows"
            raise CheckError(
                f"input {name} has {rows} with NULL in its grain ({', '.join(grain)}); "
                "a NULL grain gives no source ID"
            )


def _require_list_columns_last(conn: duckdb.DuckDBPyConnection, names: Sequence[str]) -> None:
    # A view renames a repeated column (p, p_1) while SELECT p still reads the first copy,
    # so a copy of a list column shows up as a renamed column in the last places.
    described = _described(conn, PROV_TABLE)
    found = described[len(described) - len(names) :]
    seen = [name.lower() for name, _ in described]
    if found != [(name, LIST_TYPE) for name in names] or any(
        seen.count(name.lower()) != 1 for name in names
    ):
        raise CheckError(
            f"provenance needs the {LIST_TYPE} columns {list(names)} last, once each; "
            f"found {described}"
        )


def _sidecar_sql(grain: Sequence[str], inputs: Sequence[str], columns: Mapping[str, str]) -> str:
    selected = [quote_identifier(column) for column in grain]
    for name in inputs:
        value = (
            f"coalesce({quote_identifier(columns[name])}, {EMPTY_LIST})"
            if name in columns
            else EMPTY_LIST
        )
        selected.append(f"{value} AS {quote_identifier(prov_column(name))}")
    keys = ", ".join(quote_identifier(column) for column in grain)
    return f"SELECT {', '.join(selected)} FROM {quote_identifier(PROV_TABLE)} ORDER BY {keys}"


def _float_tolerance(contract: LoadedContract) -> float:
    """The smallest tolerance the contract declares; with none, DOUBLE cells must be equal."""
    tolerances = [
        invariant.tolerance
        for invariant in contract.spec.invariants
        if isinstance(invariant, ConservationSpec | ReferenceEquivalenceSpec)
    ]
    return min(tolerances, default=0.0)


def _rows_match(grain: Sequence[str], tolerance: float, conn: duckdb.DuckDBPyConnection) -> Outcome:
    unmatched = one_value(conn, _unmatched_rows_sql(conn, grain, tolerance))
    return Outcome(passed=unmatched == 0, observed=unmatched, expected=0, tolerance=tolerance)


def _unmatched_rows_sql(
    conn: duckdb.DuckDBPyConnection, grain: Sequence[str], tolerance: float
) -> str:
    """Count output and provenance rows with no equal row on the other side.

    A row pairs with one that has the same grain key and the same number within that key,
    so a key repeated on one side leaves a row unmatched, as a multiset comparison would.
    DOUBLE runs can differ in the last bits because the rewritten plan sums in another order.
    """
    output = _described(conn, OUTPUT_TABLE)
    prov = _described(conn, PROV_TABLE)[: len(output)]
    if [kind for _, kind in prov] != [kind for _, kind in output]:
        raise CheckError(f"the provenance query gives columns {prov}, the output {output}")
    names = [name.lower() for name, _ in output]
    missing = [column for column in grain if column.lower() not in names]
    if missing:
        raise CheckError(f"the output has no grain column {', '.join(missing)}")
    keys = [names.index(column.lower()) for column in grain]
    cells = [f"c{index}" for index in range(len(output))]

    def numbered(table: str, columns: list[tuple[str, str]]) -> str:
        renamed = ", ".join(
            f"{quote_identifier(name)} AS {cell}"
            for (name, _), cell in zip(columns, cells, strict=True)
        )
        partition = ", ".join(cells[index] for index in keys)
        return (
            f"SELECT *, row_number() OVER (PARTITION BY {partition} ORDER BY {', '.join(cells)}) "
            f"AS __row__ FROM (SELECT {renamed} FROM {quote_identifier(table)})"
        )

    same = [f"o.{cells[index]} IS NOT DISTINCT FROM p.{cells[index]}" for index in keys]
    same.append("o.__row__ = p.__row__")
    differs = [
        "o.__row__ IS NULL",
        "p.__row__ IS NULL",
        *(
            _cell_differs(cell, kind, tolerance)
            for index, (cell, (_, kind)) in enumerate(zip(cells, output, strict=True))
            if index not in keys
        ),
    ]
    return (
        f"WITH o AS ({numbered(OUTPUT_TABLE, output)}), p AS ({numbered(PROV_TABLE, prov)}) "
        f"SELECT COUNT(*) FROM o FULL OUTER JOIN p ON {' AND '.join(same)} "
        f"WHERE {' OR '.join(differs)}"
    )


def _cell_differs(cell: str, kind: str, tolerance: float) -> str:
    differs = f"o.{cell} IS DISTINCT FROM p.{cell}"
    if kind not in FLOAT_TYPES:
        return differs
    within = f"COALESCE(abs(o.{cell} - p.{cell}) <= {tolerance!r}, FALSE)"
    return f"({differs} AND NOT {within})"


def _described(conn: duckdb.DuckDBPyConnection, table: str) -> list[tuple[str, str]]:
    rows = conn.execute(f"DESCRIBE {quote_identifier(table)}").fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _call(name: str, *args: exp.Expr) -> exp.Expr:
    return exp.Anonymous(this=name, expressions=list(args))


def _as_text(node: exp.Expr) -> exp.Expr:
    return exp.cast(node, exp.DataType.Type.VARCHAR)
