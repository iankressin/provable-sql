import secrets
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from typing import Final, Literal

import duckdb
import pyarrow as pa
from sqlglot import exp
from sqlglot.optimizer.scope import Scope

from verielt.contracts import LoadedContract, TableSpec
from verielt.errors import ContractError
from verielt.results import CheckResult
from verielt.runtime.engine import connect, fetch_arrow, quote_identifier, run_into
from verielt.static_analysis.lineage import DIALECT, ScopeView, parse, scope_views
from verielt.verification.input_checks import Check, CheckError, Outcome, count_check
from verielt.verification.invariants import OUTPUT_TABLE

ProvenanceMode = Literal["tuple_level", "table_level_fallback"]

CHECK_ID: Final = "provenance"
PROV_TABLE = "__prov__"
SOURCE_ALIAS = "__src"
LIST_TYPE = "VARCHAR[]"
EMPTY_LIST = f"CAST([] AS {LIST_TYPE})"
# Registered Arrow inputs live in DuckDB's temp catalog and resolve with these qualifiers.
INPUT_QUALIFIERS = frozenset({("", ""), ("", "main"), ("", "temp"), ("temp", "main")})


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


UNSUPPORTED: tuple[tuple[str, Callable[[exp.Expr], bool]], ...] = (
    ("recursive CTE", lambda node: isinstance(node, exp.With) and bool(node.args.get("recursive"))),
    ("UNION", lambda node: isinstance(node, exp.Union)),
    ("INTERSECT", lambda node: isinstance(node, exp.Intersect)),
    ("EXCEPT", lambda node: isinstance(node, exp.Except)),
    ("UNPIVOT", lambda node: isinstance(node, exp.Pivot) and bool(node.args.get("unpivot"))),
    ("PIVOT", lambda node: isinstance(node, exp.Pivot) and not node.args.get("unpivot")),
    ("a window function", lambda node: isinstance(node, exp.Window)),
    ("IN (SELECT ...)", lambda node: isinstance(node, exp.In) and bool(node.args.get("query"))),
    ("a scalar subquery", _is_scalar_subquery),
    ("LATERAL", lambda node: isinstance(node, exp.Lateral)),
    ("COLUMNS(...)", lambda node: isinstance(node, exp.Columns)),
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
    rewritten = rewrite_for_provenance(sql, contract)
    if isinstance(rewritten, Fallback):
        table = pa.table({"input": pa.array(inputs, pa.string())})
        return ProvenanceResult(rewritten.reason, table, inputs, _fallback_check(conn))
    grain = contract.spec.output.grain or []
    check = count_check(
        CHECK_ID,
        CHECK_ID,
        "the provenance sidecar has the same grain keys as the output",
        _unmatched_keys_sql(grain),
    )
    try:
        run_into(conn, rewritten.sql, PROV_TABLE)
        _require_list_columns_last(conn, list(rewritten.columns.values()))
        run_into(conn, _sidecar_sql(grain, inputs, rewritten.columns), PROV_TABLE)
        _require_list_columns_last(conn, [prov_column(name) for name in inputs])
    except (duckdb.Error, ContractError, CheckError) as exc:
        return ProvenanceResult(None, None, inputs, check.fail(str(exc)))
    return ProvenanceResult(None, fetch_arrow(conn, PROV_TABLE), inputs, check.run(conn))


def rewrite_for_provenance(sql: str, contract: LoadedContract) -> Rewritten | Fallback:
    try:
        tree = parse(sql)
        nodes = list(tree.walk())
        for construct, found in UNSUPPORTED:
            if any(found(node) for node in nodes):
                raise Unsupported(construct)
        # The SQL cannot know this suffix, so no column it names or builds can take a list's
        # place. DuckDB binds a repeated name to its first column without an error.
        token = _run_token()
        columns = {name: f"{prov_column(name)}_{token}" for name in contract.spec.inputs}
        _name_unaliased_subqueries(tree, token)
        exposed: dict[Scope, tuple[str, ...]] = {}
        views = scope_views(tree)
        for view in views:
            exposed[view.scope] = _instrument(view, exposed, contract.spec.inputs, columns)
        traced = exposed[views[-1].scope]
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
    exposed: Mapping[Scope, tuple[str, ...]],
    inputs: Mapping[str, TableSpec],
    columns: Mapping[str, str],
) -> tuple[str, ...]:
    select = view.scope.expression
    if view.scope.is_subquery:
        raise Unsupported("a subquery outside FROM")
    if isinstance(select, exp.Values | exp.Unnest):
        # VALUES rows come from constants; UNNEST rows from a row the scope already traces.
        return ()
    if not isinstance(select, exp.Select):
        raise Unsupported(select.key.upper())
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
        alias: _source_inputs(source, exposed, inputs, columns)
        for alias, source in view.sources.items()
    }
    for step in view.joins:
        earlier = {name for alias in step.before for name in reads[alias]}
        shared = earlier.intersection(reads[step.alias])
        if step.join.method == "NATURAL" and shared:
            raise Unsupported(f"a NATURAL JOIN of two sources that both read {min(shared)}")
    _exclude_from_stars(select, reads, columns)
    lists: dict[str, list[exp.Expr]] = {}
    for alias, names in reads.items():
        for name in names:
            lists.setdefault(name, []).append(exp.column(columns[name], alias, quoted=True))
    traced = tuple(name for name in inputs if name in lists)
    for name in traced:
        value = _merge(lists[name], aggregated)
        select.select(exp.alias_(value, columns[name], quoted=True), append=True, copy=False)
    return traced


def _source_inputs(
    source: exp.Table | Scope,
    exposed: Mapping[Scope, tuple[str, ...]],
    inputs: Mapping[str, TableSpec],
    columns: Mapping[str, str],
) -> tuple[str, ...]:
    if isinstance(source, Scope):
        return exposed[source]
    name = _input_named(source, inputs)
    if name is None:
        raise Unsupported(f"reading {source.sql(dialect=DIALECT)}, which is not a contract input")
    source.replace(_scan(source, columns[name], inputs[name].grain or []))
    return (name,)


def _input_named(table: exp.Table, inputs: Mapping[str, TableSpec]) -> str | None:
    if not isinstance(table.this, exp.Identifier):
        return None
    if (table.catalog.lower(), table.db.lower()) not in INPUT_QUALIFIERS:
        return None
    return next((name for name in inputs if name.lower() == table.name.lower()), None)


def _scan(table: exp.Table, column: str, grain: Sequence[str]) -> exp.Subquery:
    alias = table.args.get("alias") or exp.TableAlias(this=exp.to_identifier(table.name))
    inner = table.copy()
    inner.set("alias", exp.TableAlias(this=exp.to_identifier(SOURCE_ALIAS)))
    ids = exp.Array(expressions=[source_row_id(SOURCE_ALIAS, grain)])
    scan = exp.select(exp.Star(), exp.alias_(ids, column, quoted=True))
    return exp.Subquery(this=scan.from_(inner), alias=alias.copy())


def _exclude_from_stars(
    select: exp.Select, reads: Mapping[str, tuple[str, ...]], columns: Mapping[str, str]
) -> None:
    # A star that copied a source's list would hide the merged list added after it.
    by_alias = {alias.lower(): names for alias, names in reads.items()}
    for projection in select.expressions:
        if isinstance(projection, exp.Star):
            star, covered = projection, list(by_alias.values())
        elif isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
            star, covered = projection.this, [by_alias.get(projection.table.lower(), ())]
        else:
            continue
        names = sorted({columns[name] for names in covered for name in names})
        if names:
            excluded = star.args.get("except_") or []
            star.set("except_", [*excluded, *(exp.column(name, quoted=True) for name in names)])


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
    return isinstance(node, exp.Anonymous) and node.name.lower() in _duckdb_aggregates()


@cache
def _duckdb_aggregates() -> frozenset[str]:
    with connect() as conn:
        rows = conn.execute(
            "SELECT function_name FROM duckdb_functions() WHERE function_type = 'aggregate'"
        ).fetchall()
    return frozenset(str(row[0]).lower() for row in rows)


def _fallback_check(conn: duckdb.DuckDBPyConnection) -> CheckResult:
    check = Check(
        CHECK_ID,
        CHECK_ID,
        "the query falls back to table-level provenance",
        lambda _: Outcome(passed=True),
    )
    return check.run(conn)


def _require_list_columns_last(conn: duckdb.DuckDBPyConnection, names: Sequence[str]) -> None:
    # A view renames a repeated column (p, p_1) while SELECT p still reads the first copy,
    # so a copy of a list column shows up as a renamed column in the last places.
    described = [
        (str(row[0]), str(row[1]))
        for row in conn.execute(f"DESCRIBE {quote_identifier(PROV_TABLE)}").fetchall()
    ]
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


def _unmatched_keys_sql(grain: Sequence[str]) -> str:
    keys = ", ".join(quote_identifier(column) for column in grain)
    prov = f"SELECT {keys} FROM {quote_identifier(PROV_TABLE)}"
    output = f"SELECT {keys} FROM {quote_identifier(OUTPUT_TABLE)}"
    # EXCEPT ALL also counts a grain key that the provenance query repeats.
    return (
        f"SELECT COUNT(*) FROM (({prov} EXCEPT ALL {output}) "
        f"UNION ALL ({output} EXCEPT ALL {prov}))"
    )


def _call(name: str, *args: exp.Expr) -> exp.Expr:
    return exp.Anonymous(this=name, expressions=list(args))


def _as_text(node: exp.Expr) -> exp.Expr:
    return exp.cast(node, exp.DataType.Type.VARCHAR)
