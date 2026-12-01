from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import cached_property

from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope

from verielt.contracts.models import DataProductContract, OutputSpec
from verielt.results import SemanticViolation, Severity, StaticCheckResult
from verielt.static_analysis.lineage import (
    DIALECT,
    JoinStep,
    ScopeView,
    Source,
    and_terms,
    parse,
    referenced_tables,
    scope_views,
)
from verielt.static_analysis.units import (
    OPAQUE,
    SELF,
    UNIT_MISMATCH,
    Additivity,
    ColumnMeta,
    Env,
    Link,
    Needs,
    Unknown,
    Varies,
    aggregate_argument,
    build_env,
    column_meta,
    finding,
    infer,
)

CHECKER_ERROR = "SEM000_CHECKER_ERROR"
NON_ADDITIVE_AGG = "SEM001_NON_ADDITIVE_AGG"
UNSAFE_JOIN_FANOUT = "SEM003_UNSAFE_JOIN_FANOUT"
CROSS_JOIN = "SEM004_CROSS_JOIN"
OUTPUT_SCHEMA_MISMATCH = "SEM005_OUTPUT_SCHEMA_MISMATCH"
UNKNOWN_INPUT = "SEM006_UNKNOWN_INPUT"
MIXED_UNIT_AGG = "SEM007_MIXED_UNIT_AGG"


@dataclass(frozen=True)
class JoinSide:
    aliases: frozenset[str]
    keys: frozenset[str]
    grain: frozenset[str] | None
    others: tuple[frozenset[str], ...] = ()

    @property
    def covered(self) -> bool:
        return self.grain is not None and any(
            grain <= self.keys for grain in (self.grain, *self.others)
        )


@dataclass(frozen=True)
class Fanout:
    step: JoinStep
    keyed: JoinSide
    repeats: frozenset[str]


@dataclass(frozen=True)
class TableShape:
    columns: dict[str, ColumnMeta]
    grain: frozenset[str] | None
    repeated: dict[Fanout, frozenset[str]] = field(default_factory=dict)
    # Groups of columns that hold the same value on every row.
    equated: frozenset[frozenset[str]] = frozenset()
    # Each column that holds ROW_NUMBER() OVER (PARTITION BY ...), with the names of the
    # partition columns, so a scope that keeps only rows where it is 1 knows its grain.
    numbered: dict[str, frozenset[str]] = field(default_factory=dict)
    # Other column sets that also hold one row each, such as k in a scope that keeps
    # ROW_NUMBER() OVER (PARTITION BY k) = 1. Set only when names_bind holds.
    others: tuple[frozenset[str], ...] = ()
    # Whether each name in columns binds, in DuckDB, to the column verielt reads under it.
    names_bind: bool = True

    @property
    def grains(self) -> tuple[frozenset[str], ...]:
        return self.others if self.grain is None else (self.grain, *self.others)


UNSEEN = TableShape({}, None, names_bind=False)


@dataclass(frozen=True)
class CheckedScope:
    view: ScopeView
    sources: dict[str, TableShape]
    env: Env
    shape: TableShape
    repeated: dict[Fanout, set[tuple[str, str]]]

    def aggregates(self, *kinds: type[exp.Expr]) -> Iterable[exp.Expr]:
        return self.view.scope.find_all(*kinds)


class Context:
    def __init__(self, contract: DataProductContract, tree: exp.Query) -> None:
        self.contract = contract
        self.tree = tree

    @cached_property
    def inputs(self) -> dict[str, TableShape]:
        return {name.lower(): _table_shape(spec) for name, spec in self.contract.inputs.items()}

    @cached_property
    def output(self) -> TableShape:
        return _table_shape(self.contract.output)

    @cached_property
    def scopes(self) -> list[CheckedScope]:
        shapes: dict[Scope, TableShape] = {}
        checked = []
        for view in scope_views(self.tree):
            sources = {
                alias: self._shape_of(source, shapes) for alias, source in view.sources.items()
            }
            env = build_env(
                {alias: _lift(alias, shape) for alias, shape in sources.items()},
                view.where_terms,
                _join_terms(view),
                [*_using_links(view, sources), *_carried_links(sources)],
                view.group_by,
                self.contract.transformation.allow_mixed_units,
            )
            repeated = _repeated(view, sources, env)
            shape = _scope_shape(view, sources, env, repeated)
            shapes[view.scope] = shape
            checked.append(CheckedScope(view, sources, env, shape, repeated))
        return checked

    @property
    def root(self) -> CheckedScope:
        return self.scopes[-1]

    def _shape_of(self, source: Source, shapes: Mapping[Scope, TableShape]) -> TableShape:
        if isinstance(source, Scope):
            return shapes[source]
        if isinstance(source.this, exp.Identifier) and not source.db:
            return self.inputs.get(source.name, UNSEEN)
        return UNSEEN


Rule = Callable[[Context], list[SemanticViolation]]


def check_sql(contract: DataProductContract, sql: str) -> StaticCheckResult:
    try:
        tree = normalize_identifiers(parse(sql), dialect=DIALECT)
    except Exception as exc:
        violations = [finding(CHECKER_ERROR, f"cannot parse the SQL: {exc}", None)]
    else:
        context = Context(contract, tree)
        violations = _unique(item for rule in RULES for item in _guarded(rule, context))
    passed = not any(item.severity is Severity.ERROR for item in violations)
    return StaticCheckResult(passed=passed, violations=violations)


def non_additive_agg(context: Context) -> list[SemanticViolation]:
    found = []
    for scope in context.scopes:
        for aggregate in scope.aggregates(exp.Sum, exp.Avg):
            meta, _ = infer(aggregate_argument(aggregate), scope.env)
            if meta.additivity in _CANNOT_AGGREGATE[type(aggregate)]:
                kind = meta.additivity.replace("_", "-")
                message = f"{aggregate.key.upper()} over a {kind} expression"
                found.append(finding(NON_ADDITIVE_AGG, message, aggregate))
    return found


def unit_mismatch(context: Context) -> list[SemanticViolation]:
    found = [
        item
        for scope in context.scopes
        for node in scope.view.clauses
        for item in infer(node, scope.env)[1]
    ]
    for name, meta in context.root.shape.columns.items():
        expected = context.output.columns.get(name, OPAQUE).unit
        if _known(meta) and not isinstance(expected, Unknown) and meta.unit != expected:
            message = f"output column {name} is in {meta.unit}, but the contract says {expected}"
            found.append(finding(UNIT_MISMATCH, message, _projection(context.root, name)))
    return found


def unsafe_join_fanout(context: Context) -> list[SemanticViolation]:
    if context.contract.transformation.allow_fanout:
        return []
    found = []
    for scope in context.scopes:
        for fanout, columns in scope.repeated.items():
            inflated = _inflated_aggregate(scope, columns)
            if inflated is not None:
                keyed = fanout.keyed
                grain = (
                    "] or [".join(_listed(key) for key in (keyed.grain, *keyed.others))
                    if keyed.grain is not None
                    else "unknown"
                )
                message = (
                    f"joining {fanout.step.alias} on [{_listed(keyed.keys)}] of "
                    f"{_listed(keyed.aliases)} does not cover its grain [{grain}], so rows of "
                    f"{_listed(fanout.repeats)} can repeat and {inflated.sql(dialect=DIALECT)} "
                    "counts them more than once"
                )
                found.append(finding(UNSAFE_JOIN_FANOUT, message, fanout.step.join))
    return found


def cross_join(context: Context) -> list[SemanticViolation]:
    found = []
    for scope in context.scopes:
        for step in scope.view.joins:
            if _pairs_every_row(scope, step):
                before = ", ".join(sorted(step.before))
                message = f"{step.alias} is joined to {before} without an equality"
                found.append(finding(CROSS_JOIN, message, step.join))
    return found


def output_schema_mismatch(context: Context) -> list[SemanticViolation]:
    actual, expected = set(context.root.shape.columns), set(context.output.columns)
    parts = [
        f"{label} {', '.join(sorted(names))}"
        for label, names in (("missing", expected - actual), ("extra", actual - expected))
        if names
    ]
    if not parts:
        return []
    message = f"output columns differ from the contract: {'; '.join(parts)}"
    return [finding(OUTPUT_SCHEMA_MISMATCH, message, None)]


def unknown_input(context: Context) -> list[SemanticViolation]:
    unknown = referenced_tables(context.tree) - set(context.inputs)
    return [
        finding(UNKNOWN_INPUT, f"reads {name}, which is neither a contract input nor a CTE", None)
        for name in sorted(unknown)
    ]


def mixed_unit_agg(context: Context) -> list[SemanticViolation]:
    found = []
    for scope in context.scopes:
        for aggregate in scope.aggregates(exp.Sum, exp.Avg):
            meta, _ = infer(aggregate_argument(aggregate), scope.env)
            if scope.env.mixes_units(meta.unit):
                message = (
                    f"{aggregate.key.upper()} over values in {meta.unit}, which changes from row "
                    "to row; convert them, filter to one unit, or group by the unit column"
                )
                found.append(finding(MIXED_UNIT_AGG, message, aggregate))
    return found


RULES: tuple[Rule, ...] = (
    non_additive_agg,
    unit_mismatch,
    unsafe_join_fanout,
    cross_join,
    output_schema_mismatch,
    unknown_input,
    mixed_unit_agg,
)

_CANNOT_AGGREGATE: dict[type[exp.Expr], set[Additivity]] = {
    exp.Sum: {Additivity.NON_ADDITIVE, Additivity.SEMI_ADDITIVE},
    exp.Avg: {Additivity.NON_ADDITIVE},
}


def _guarded(rule: Rule, context: Context) -> list[SemanticViolation]:
    try:
        return rule(context)
    except Exception as exc:
        message = f"{rule.__name__} failed: {type(exc).__name__}: {exc}"
        return [finding(CHECKER_ERROR, message, None)]


def _unique(violations: Iterable[SemanticViolation]) -> list[SemanticViolation]:
    seen: dict[tuple[str, str, str | None], SemanticViolation] = {}
    for item in violations:
        seen.setdefault((item.rule_id, item.message, item.sql_snippet), item)
    return list(seen.values())


def _table_shape(spec: OutputSpec) -> TableShape:
    columns = {name.lower(): column_meta(SELF, column) for name, column in spec.columns.items()}
    grain = frozenset(name.lower() for name in spec.grain) if spec.grain else None
    return TableShape(columns, grain)


def _lift(alias: str, shape: TableShape) -> dict[str, ColumnMeta]:
    return {
        name: meta.map_varies(lambda unit: Varies(alias, unit.column))
        for name, meta in shape.columns.items()
    }


def _repeated(
    view: ScopeView, sources: Mapping[str, TableShape], env: Env
) -> dict[Fanout, set[tuple[str, str]]]:
    repeated: defaultdict[Fanout, set[tuple[str, str]]] = defaultdict(set)
    for alias, shape in sources.items():
        for fanout, names in shape.repeated.items():
            repeated[fanout].update((alias, name) for name in names)
    for step, left, right in _sides(view, sources, env):
        for keyed, other in ((right, left), (left, right)):
            if not keyed.covered:
                repeated[Fanout(step, keyed, other.aliases)].update(
                    (alias, name)
                    for alias in other.aliases
                    for name in sources.get(alias, UNSEEN).columns
                )
    return dict(repeated)


def _sides(
    view: ScopeView, sources: Mapping[str, TableShape], env: Env
) -> Iterator[tuple[JoinStep, JoinSide, JoinSide]]:
    if not view.joins:
        return
    # Until a join repeats the left side, each left row is one row of the first source.
    [first] = view.joins[0].before
    grains = sources.get(first, UNSEEN).grains
    for step in view.joins:
        joined = frozenset({step.alias})
        left = _join_side(step.before, _join_keys(view, env, step, first, step.before), grains)
        right = _join_side(
            joined,
            _join_keys(view, env, step, step.alias, joined),
            sources.get(step.alias, UNSEEN).grains,
        )
        yield step, left, right
        if not right.covered:
            grains = ()


def _join_side(
    aliases: frozenset[str], keys: frozenset[str], grains: tuple[frozenset[str], ...]
) -> JoinSide:
    if not grains:
        return JoinSide(aliases, keys, None)
    return JoinSide(aliases, keys, grains[0], grains[1:])


def _scope_shape(
    view: ScopeView,
    sources: Mapping[str, TableShape],
    env: Env,
    repeated: Mapping[Fanout, set[tuple[str, str]]],
) -> TableShape:
    query = view.scope.expression
    if not isinstance(query, exp.Select):
        names = query.named_selects if isinstance(query, exp.Query) else []
        return TableShape({name: OPAQUE for name in names}, None, names_bind=False)
    named = [item for projection in view.projections for item in _expand(projection, env)]
    columns = {name: infer(node, env)[0] for name, node in named}
    exposed: dict[Varies, str] = {}
    for name, node in named:
        column = node.unalias()
        if isinstance(column, exp.Column) and (found := env.resolve(column)):
            exposed.setdefault(Varies(*found), name)
    own = {
        name: meta.map_varies(lambda unit: Varies(SELF, exposed.get(unit, unit.column)))
        for name, meta in columns.items()
    }
    grain = _grain(view, named, sources, exposed)
    names_bind = _names_bind(view, named, sources)
    return TableShape(
        own,
        grain,
        _carried(view, env, named, repeated),
        _exposed_equal(env, exposed),
        _numbered(view, named, sources, env, exposed),
        _other_keys(view, sources, env, exposed, grain) if names_bind else (),
        names_bind,
    )


def _exposed_equal(env: Env, exposed: Mapping[Varies, str]) -> frozenset[frozenset[str]]:
    # Only conditions that hold on every row, whatever the row reads, carry out of the scope.
    roots = env.equated(frozenset())
    groups: defaultdict[Varies, set[str]] = defaultdict(set)
    for column, name in exposed.items():
        groups[roots.get(column, column)].add(name)
    return frozenset(frozenset(names) for names in groups.values() if len(names) > 1)


def _carried(
    view: ScopeView,
    env: Env,
    named: list[tuple[str, exp.Expr]],
    repeated: Mapping[Fanout, set[tuple[str, str]]],
) -> dict[Fanout, frozenset[str]]:
    if _collapses(view):
        return {}
    carried = {
        fanout: frozenset(
            name
            for name, node in named
            if _reads(node, columns, env) and not _priced(node, columns, repeated, env)
        )
        for fanout, columns in repeated.items()
    }
    return {fanout: names for fanout, names in carried.items() if names}


def _collapses(view: ScopeView) -> bool:
    aggregates = view.scope.find_all(exp.AggFunc)
    return (
        bool(view.group_by)
        or view.distinct
        or any(not isinstance(node.parent, exp.Window) for node in aggregates)
    )


def _expand(projection: exp.Expr, env: Env) -> list[tuple[str, exp.Expr]]:
    if isinstance(projection, exp.Star):
        sources = list(env.sources)
    elif isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
        sources = [projection.table]
    else:
        return [(projection.alias_or_name or projection.sql(dialect=DIALECT), projection)]
    return [
        (name, exp.column(name, table=alias))
        for alias in sources
        for name in env.sources.get(alias, {})
    ]


def _grain(
    view: ScopeView,
    named: list[tuple[str, exp.Expr]],
    sources: Mapping[str, TableShape],
    exposed: Mapping[Varies, str],
) -> frozenset[str] | None:
    if view.distinct:
        return frozenset(name for name, _ in named)
    if not view.group_by:
        return _source_grain(view, sources, exposed)
    by_expression = {node.unalias(): name for name, node in named}
    keys = [by_expression.get(key) for key in view.group_by]
    if None in keys:
        return None
    return frozenset(key for key in keys if key is not None)


def _source_grain(
    view: ScopeView, sources: Mapping[str, TableShape], exposed: Mapping[Varies, str]
) -> frozenset[str] | None:
    if not _filters_one_source(view, sources):
        return None
    [(alias, shape)] = sources.items()
    if shape.grain is None:
        return None
    columns = [Varies(alias, column) for column in shape.grain]
    if not all(column in exposed for column in columns):
        return None
    return frozenset(exposed[column] for column in columns)


def _filters_one_source(view: ScopeView, sources: Mapping[str, TableShape]) -> bool:
    # Filtering one source only drops rows, so its grain holds. UNNEST in the projection
    # is a UDTF that repeats rows, and PIVOT reshapes them.
    return not (
        view.joins or len(sources) != 1 or _collapses(view) or view.scope.find(exp.UDTF, exp.Pivot)
    )


def _names_bind(
    view: ScopeView, named: list[tuple[str, exp.Expr]], sources: Mapping[str, TableShape]
) -> bool:
    # DuckDB binds a name to the first column that has it, without regard to case, and renames
    # the rest: rn and rn become rn and rn_1, and a later rn_1 becomes rn_1_1. A column list or
    # a star's EXCLUDE, REPLACE or RENAME renames columns too, and an expression with no alias
    # gets a name verielt does not read. A star brings in every name of its source, so a source
    # whose names may not bind leaves this scope's in doubt too. In any of these cases a name
    # may bind to a column other than the one verielt reads under it.
    names = [name.lower() for name, _ in named]
    selected = [node for node, _ in view.scope.selected_sources.values()]
    return (
        len(set(names)) == len(names)
        and all(_plainly_named(projection) for projection in view.projections)
        and not any(_column_list(node) for node in [view.scope.expression.parent, *selected])
        and all(shape.names_bind for shape in sources.values())
    )


def _plainly_named(projection: exp.Expr) -> bool:
    star = projection.this if isinstance(projection, exp.Column) else projection
    if isinstance(star, exp.Star):
        return not any(star.args.values())
    return isinstance(projection, (exp.Alias, exp.Column)) and not projection.find(exp.Columns)


def _column_list(node: exp.Expr | None) -> bool:
    alias = node.args.get("alias") if node is not None else None
    return isinstance(alias, exp.TableAlias) and bool(alias.columns)


def _other_keys(
    view: ScopeView,
    sources: Mapping[str, TableShape],
    env: Env,
    exposed: Mapping[Varies, str],
    grain: frozenset[str] | None,
) -> tuple[frozenset[str], ...]:
    # Beside its grain, a scope that filters one source keeps each other key of the source
    # that it projects, and a ROW_NUMBER() = 1 filter adds its partition.
    if not _filters_one_source(view, sources):
        return ()
    [(alias, shape)] = sources.items()
    found = [frozenset(Varies(alias, column) for column in key) for key in shape.others]
    keys = [] if grain is None else [grain]
    for columns in [*found, *_deduplicated_partitions(view, sources, env)]:
        if columns <= exposed.keys():
            key = frozenset(exposed[column] for column in columns)
            # A key that holds another key adds nothing.
            if not any(known <= key for known in keys):
                keys.append(key)
    return tuple(keys if grain is None else keys[1:])


def _deduplicated_partitions(
    view: ScopeView, sources: Mapping[str, TableShape], env: Env
) -> list[frozenset[Varies]]:
    # ROW_NUMBER() = 1 keeps one row for each partition, so the partition columns are a key.
    # RANK, DENSE_RANK and any filter but = 1 can keep more, so they give no key.
    qualify = view.scope.expression.args.get("qualify")
    condition = qualify.this if qualify is not None else None
    partitions = [
        _first_row_partition(term, sources, env)
        for term in [*view.where_terms, *and_terms(condition)]
    ]
    return [partition for partition in partitions if partition is not None]


def _first_row_partition(
    term: exp.Expr, sources: Mapping[str, TableShape], env: Env
) -> frozenset[Varies] | None:
    if not isinstance(term, exp.EQ):
        return None
    for this, other in ((term.this, term.expression), (term.expression, term.this)):
        if not _is_one(other.unnest()):
            continue
        node = this.unnest()
        if isinstance(node, exp.Window):
            return _row_number_partition(node, env)
        if isinstance(node, exp.Column) and (found := env.resolve(node)):
            alias, name = found
            partition = sources.get(alias, UNSEEN).numbered.get(name)
            if partition is not None:
                return frozenset(Varies(alias, column) for column in partition)
    return None


def _numbered(
    view: ScopeView,
    named: list[tuple[str, exp.Expr]],
    sources: Mapping[str, TableShape],
    env: Env,
    exposed: Mapping[Varies, str],
) -> dict[str, frozenset[str]]:
    if not _filters_one_source(view, sources):
        return {}
    numbered = {}
    for name, node in named:
        window = node.unalias()
        if isinstance(window, exp.Window):
            partition = _row_number_partition(window, env)
            if partition is not None and partition <= exposed.keys():
                numbered[name] = frozenset(exposed[column] for column in partition)
    return numbered


def _row_number_partition(window: exp.Window, env: Env) -> frozenset[Varies] | None:
    # A named window (OVER w) hides its partition, so it stays unknown.
    keys = window.args.get("partition_by") or []
    if not isinstance(window.this, exp.RowNumber) or window.args.get("alias") or not keys:
        return None
    columns = set()
    for key in keys:
        found = env.resolve(key) if isinstance(key, exp.Column) else None
        if found is None:
            return None
        columns.add(Varies(*found))
    return frozenset(columns)


def _is_one(node: exp.Expr) -> bool:
    return isinstance(node, exp.Literal) and node.is_int and int(node.this) == 1


def _join_terms(view: ScopeView) -> list[tuple[exp.Expr, Needs]]:
    return [
        (term, _padded(step))
        for step in view.joins
        if step.join.kind not in ("SEMI", "ANTI")
        for term in and_terms(step.join.args.get("on"))
    ]


def _using_links(view: ScopeView, sources: Mapping[str, TableShape]) -> list[Link]:
    links = []
    for step in view.joins:
        if step.join.kind in ("SEMI", "ANTI"):
            continue
        for identifier in step.join.args.get("using") or []:
            name = identifier.name
            owners = [alias for alias in step.before if name in sources[alias].columns]
            if len(owners) == 1:
                columns = frozenset({Varies(owners[0], name), Varies(step.alias, name)})
                links.append(Link(columns, _padded(step)))
    return links


def _padded(step: JoinStep) -> Needs:
    # An outer join keeps unmatched rows of one side, so on them its ON condition need not
    # hold. Those rows have NULL in every column of the other side.
    side = step.join.side
    needs = []
    if side in ("RIGHT", "FULL"):
        needs.append(step.before)
    if side in ("LEFT", "FULL"):
        needs.append(frozenset({step.alias}))
    return tuple(needs)


def _carried_links(sources: Mapping[str, TableShape]) -> list[Link]:
    return [
        Link(frozenset(Varies(alias, name) for name in names))
        for alias, shape in sources.items()
        for names in shape.equated
    ]


def _join_keys(
    view: ScopeView, env: Env, step: JoinStep, alias: str, side: frozenset[str]
) -> frozenset[str]:
    using = step.join.args.get("using")
    if using:
        return frozenset(identifier.name for identifier in using)
    terms = view.where_terms if _is_comma_join(step.join) else and_terms(step.join.args.get("on"))
    keys = set()
    for term in terms:
        if not isinstance(term, exp.EQ):
            continue
        for this, other in ((term.this, term.expression), (term.expression, term.this)):
            column = this.unnest()
            if (
                isinstance(column, exp.Column)
                and env.aliases(column) == {alias}
                and not env.aliases(other) & side
            ):
                keys.add(column.name)
    return frozenset(keys)


def _inflated_aggregate(scope: CheckedScope, columns: set[tuple[str, str]]) -> exp.Expr | None:
    for aggregate in scope.aggregates(exp.Sum, exp.Avg, exp.Count):
        if isinstance(aggregate.this, exp.Distinct):
            continue
        argument = aggregate_argument(aggregate)
        if isinstance(argument, exp.Star):
            return aggregate
        if _reads(argument, columns, scope.env) and not (
            isinstance(aggregate, exp.Sum | exp.Avg)
            and _priced(argument, columns, scope.repeated, scope.env)
        ):
            return aggregate
    return None


def _priced(
    node: exp.Expr,
    columns: set[tuple[str, str]],
    repeated: Mapping[Fanout, set[tuple[str, str]]],
    env: Env,
) -> bool:
    # amount * lookup, where the join repeats the lookup's rows but not the amount's: each
    # amount row meets one lookup row, so a price or rate read from it counts once per amount.
    # The lookup must be non-additive, since a per-row total would be wrong to multiply by.
    product = node.unalias().unnest()
    if not isinstance(product, exp.Mul):
        return False
    everywhere = set().union(*repeated.values())
    for amount, lookup in ((product.left, product.right), (product.right, product.left)):
        rate = lookup.unnest()
        if (
            isinstance(rate, exp.Column)
            and env.resolve(rate) in columns
            and env.lookup(rate).additivity is Additivity.NON_ADDITIVE
            and infer(amount, env)[0].additivity is Additivity.ADDITIVE
            and not _reads(amount, everywhere, env)
        ):
            return True
    return False


def _reads(node: exp.Expr, columns: set[tuple[str, str]], env: Env) -> bool:
    return any(env.resolve(column) in columns for column in node.find_all(exp.Column))


def _pairs_every_row(scope: CheckedScope, step: JoinStep) -> bool:
    join = step.join
    if join.kind == "CROSS":
        return True
    if _is_comma_join(join):
        return not any(_links(term, step, scope.env) for term in scope.view.where_terms)
    return not (join.args.get("on") or join.args.get("using"))


def _links(term: exp.Expr, step: JoinStep, env: Env) -> bool:
    if not isinstance(term, exp.EQ):
        return False
    left, right = env.aliases(term.this), env.aliases(term.expression)
    return bool(
        (left == {step.alias} and right & step.before)
        or (right == {step.alias} and left & step.before)
    )


def _is_comma_join(join: exp.Join) -> bool:
    return not (
        join.kind or join.side or join.method or join.args.get("on") or join.args.get("using")
    )


def _listed(names: Iterable[str]) -> str:
    return ", ".join(sorted(names))


def _known(meta: ColumnMeta) -> bool:
    return not isinstance(meta.unit, Unknown)


def _projection(scope: CheckedScope, name: str) -> exp.Expr | None:
    return next((node for node in scope.view.projections if node.alias_or_name == name), None)
