from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property, partial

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
    _combined,
    _is_literal,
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

    @property
    def covered(self) -> bool:
        return self.grain is not None and self.grain <= self.keys


@dataclass(frozen=True)
class Fanout:
    step: JoinStep
    keyed: JoinSide
    repeats: frozenset[str]


@dataclass(frozen=True)
class Slot:
    name: str
    meta: ColumnMeta
    # The fan-outs that can repeat this column's values.
    repeats: frozenset[Fanout] = frozenset()
    # A literal or NULL on every row, such as a 0.0 that fills a column for the other branches
    # of a set operation. It has no unit.
    constant: bool = False


@dataclass(frozen=True)
class TableShape:
    # The columns by position. A set operation matches its branches by position, and a name
    # can repeat, as in SELECT 0.0, 0.0, so a mapping by name would lose columns.
    slots: tuple[Slot, ...]
    # The grain and the equal groups name columns as a query that reads the table does.
    grain: frozenset[str] | None
    # Groups of columns that hold the same value on every row.
    equated: frozenset[frozenset[str]] = frozenset()
    # False when slots may miss some of the table's columns, as for a star over a source the
    # checker cannot list.
    exact: bool = True

    @cached_property
    def names(self) -> list[str]:
        """The names a query that reads this table sees, one for each slot."""
        return _read_names(slot.name for slot in self.slots)

    @cached_property
    def columns(self) -> dict[str, ColumnMeta]:
        return {name: slot.meta for name, slot in zip(self.names, self.slots, strict=True)}

    @cached_property
    def repeated(self) -> dict[Fanout, frozenset[str]]:
        found: defaultdict[Fanout, set[str]] = defaultdict(set)
        for name, slot in zip(self.names, self.slots, strict=True):
            for fanout in slot.repeats:
                found[fanout].add(name)
        return {fanout: frozenset(names) for fanout, names in found.items()}


def _read_names(names: Iterable[str]) -> list[str]:
    # DuckDB renames a repeated name x to x_1, x_2 and so on, skipping a name already taken.
    seen: set[str] = set()
    found = []
    for name in names:
        read, count = name, 0
        while read in seen:
            count += 1
            read = f"{name}_{count}"
        seen.add(read)
        found.append(read)
    return found


UNSEEN = TableShape((), None, exact=False)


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
            if isinstance(view.scope.expression, exp.SetOperation):
                shape = _set_operation_shape(view.scope, shapes)
            else:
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
    for slot in context.root.shape.slots:
        name, meta = slot.name, slot.meta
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
                grain = _listed(keyed.grain) if keyed.grain is not None else "unknown"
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
    # The output keeps a repeated name as it is. Only a query that reads a table renames it.
    actual = {slot.name for slot in context.root.shape.slots}
    expected = set(context.output.columns)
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
    slots = tuple(
        Slot(name.lower(), column_meta(SELF, column)) for name, column in spec.columns.items()
    )
    grain = frozenset(name.lower() for name in spec.grain) if spec.grain else None
    return TableShape(slots, grain)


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
    grain = sources.get(first, UNSEEN).grain
    for step in view.joins:
        joined = frozenset({step.alias})
        left = JoinSide(step.before, _join_keys(view, env, step, first, step.before), grain)
        right = JoinSide(
            joined,
            _join_keys(view, env, step, step.alias, joined),
            sources.get(step.alias, UNSEEN).grain,
        )
        yield step, left, right
        if not right.covered:
            grain = None


def _scope_shape(
    view: ScopeView,
    sources: Mapping[str, TableShape],
    env: Env,
    repeated: Mapping[Fanout, set[tuple[str, str]]],
) -> TableShape:
    query = view.scope.expression
    if (listed := _udtf_slots(query)) is not None:
        return TableShape(listed, None)
    if not isinstance(query, exp.Select):
        names = query.named_selects if isinstance(query, exp.Query) else []
        return TableShape(tuple(Slot(name, OPAQUE) for name in names), None, exact=False)
    named = [item for projection in view.projections for item in _expand(projection, env)]
    exact = all(
        sources.get(alias, UNSEEN).exact
        for projection in view.projections
        for alias in _starred(projection, env) or []
    )
    # Named as a query that reads this scope sees them, for the grain, the equal groups and units.
    read = [
        (name, node)
        for name, (_, node) in zip(_read_names(name for name, _ in named), named, strict=True)
    ]
    exposed: dict[Varies, str] = {}
    for name, node in read:
        column = node.unalias()
        if isinstance(column, exp.Column) and (found := env.resolve(column)):
            exposed.setdefault(Varies(*found), name)
    slots = tuple(
        Slot(
            name,
            infer(node, env)[0].map_varies(
                lambda unit: Varies(SELF, exposed.get(unit, unit.column))
            ),
            repeats,
            _constant(node, env, sources),
        )
        for (name, node), repeats in zip(named, _carried(view, env, named, repeated), strict=True)
    )
    grain = _grain(view, read, sources, exposed)
    return TableShape(slots, grain, _exposed_equal(env, exposed), exact)


def _udtf_slots(query: exp.Expr) -> tuple[Slot, ...] | None:
    # The columns of VALUES and of UNNEST, named as DuckDB names those an alias does not list.
    if isinstance(query, exp.Values):
        rows = [
            row.expressions if isinstance(row, exp.Tuple) else [row] for row in query.expressions
        ]
        listed = query.named_selects
        names = [*listed, *(f"col{index}" for index in range(len(listed), len(rows[0])))]
        return tuple(
            Slot(name, OPAQUE, constant=all(_is_filler(row[index]) for row in rows))
            for index, name in enumerate(names)
        )
    if isinstance(query, exp.Unnest) and len(query.expressions) == 1:
        return tuple(Slot(name, OPAQUE) for name in _unnest_names(query))
    return None


def _unnest_names(unnest: exp.Unnest) -> list[str]:
    # UNNEST of one list gives one column, even for a list of structs, and WITH ORDINALITY adds
    # one that counts the elements. An alias list names them in order and DuckDB drops extra
    # names. sqlglot keeps the list's last name in offset when WITH ORDINALITY is there.
    alias = unnest.args.get("alias")
    offset = unnest.args.get("offset")
    listed = [column.name for column in alias.columns] if alias else []
    if isinstance(offset, exp.Identifier):
        listed.append(offset.name)
    element = (listed or [unnest.alias or "unnest"])[0]
    if not offset:
        return [element]
    # DuckDB names the count ordinality0 when the element already holds the name ordinality.
    count = "ordinality0" if element.lower() == "ordinality" else "ordinality"
    return [element, listed[1] if len(listed) > 1 else count]


def _exposed_equal(env: Env, exposed: Mapping[Varies, str]) -> frozenset[frozenset[str]]:
    # Only conditions that hold on every row, whatever the row reads, carry out of the scope.
    roots = env.equated(frozenset())
    groups: defaultdict[Varies, set[str]] = defaultdict(set)
    for column, name in exposed.items():
        groups[roots.get(column, column)].add(name)
    return frozenset(frozenset(names) for names in groups.values() if len(names) > 1)


def _set_operation_shape(scope: Scope, shapes: Mapping[Scope, TableShape]) -> TableShape:
    query = scope.expression
    assert isinstance(query, exp.SetOperation)
    # EXCEPT and INTERSECT return only rows of the left branch, so only its values flow out.
    branches = scope.set_operation_scopes
    if not isinstance(query, exp.Union):
        branches = branches[:1]
    found = [shapes.get(branch, UNSEEN) for branch in branches]
    by_name = bool(query.args.get("by_name"))
    # Without ALL, duplicate rows are removed, as SELECT DISTINCT does, so no row repeats.
    dedup = query.args.get("distinct") is True
    if by_name:
        names = list(dict.fromkeys(slot.name for shape in found for slot in shape.slots))
        exact = all(shape.exact for shape in found)
    elif found[0].exact and found[0].slots:
        # The result takes the first branch's names, and the other branches match by position.
        names = [slot.name for slot in found[0].slots]
        exact = True
    elif any(_marked(shape, dedup) for shape in found):
        # The result takes the first branch's names, and the checker cannot list them. Another
        # branch's names say nothing, so passing would lose a fan-out or a unit.
        raise ValueError(
            "cannot name the columns of a set operation that carries a fan-out or a unit"
        )
    else:
        return TableShape(
            tuple(Slot(name, OPAQUE) for name in query.named_selects), None, exact=False
        )
    read = _read_names(names)
    metas: list[list[ColumnMeta]] = [[] for _ in names]
    repeats: list[set[Fanout]] = [set() for _ in names]
    constant = [True for _ in names]
    vouched = exact
    for shape in found:
        marks = {} if dedup else shape.repeated
        positions = _positions(shape, names, by_name)
        if positions is None:
            # This branch's columns cannot be matched, so each of its marks may sit on any column.
            vouched = False
            for spread in repeats:
                spread.update(marks)
            continue
        # A unit named by a column of this branch is named by the result's column at its place.
        target = {name: read[at] for name, at in zip(shape.names, positions, strict=True)}
        for slot, at in zip(shape.slots, positions, strict=True):
            # A constant such as 0.0 fills a column for the other branches and has no unit.
            if not slot.constant:
                constant[at] = False
                metas[at].append(slot.meta.map_varies(partial(_renamed, target)))
            if not dedup:
                repeats[at].update(slot.repeats)
    # When a branch cannot be matched, no unit is vouched for.
    slots = tuple(
        Slot(name, _merged(merged) if vouched else OPAQUE, frozenset(marked), vouched and flag)
        for name, merged, marked, flag in zip(names, metas, repeats, constant, strict=True)
    )
    return TableShape(slots, None, exact=exact)


def _positions(shape: TableShape, names: list[str], by_name: bool) -> list[int] | None:
    if by_name:
        return [names.index(slot.name) for slot in shape.slots]
    if shape.exact and len(shape.slots) == len(names):
        return list(range(len(names)))
    return None


def _marked(shape: TableShape, dedup: bool) -> bool:
    return any(
        (slot.repeats and not dedup) or isinstance(slot.meta.unit, Varies) for slot in shape.slots
    )


def _renamed(target: Mapping[str, str], unit: Varies) -> Varies:
    return Varies(SELF, target.get(unit.column, unit.column))


def _merged(metas: list[ColumnMeta]) -> ColumnMeta:
    if not metas:
        return OPAQUE
    units = list(dict.fromkeys(meta.unit for meta in metas))
    varies = [unit for unit in units if isinstance(unit, Varies)]
    # A unit that varies in any branch still varies after the union, so SEM007 can fire.
    unit = varies[0] if varies else units[0] if len(units) == 1 else OPAQUE.unit
    converts = metas[0].converts if all(m.converts == metas[0].converts for m in metas) else None
    return ColumnMeta(unit, _combined([meta.additivity for meta in metas]), converts)


def _constant(node: exp.Expr, env: Env, sources: Mapping[str, TableShape]) -> bool:
    if _is_filler(node):
        return True
    column = node.unalias()
    if isinstance(column, exp.Column) and (found := env.resolve(column)):
        shape = sources.get(found[0], UNSEEN)
        return any(
            name == found[1] and slot.constant
            for name, slot in zip(shape.names, shape.slots, strict=True)
        )
    return False


def _is_filler(node: exp.Expr) -> bool:
    node = node.unalias()
    while isinstance(node, exp.Cast):
        node = node.this
    return isinstance(node.unnest(), exp.Null) or _is_literal(node)


def _carried(
    view: ScopeView,
    env: Env,
    named: list[tuple[str, exp.Expr]],
    repeated: Mapping[Fanout, set[tuple[str, str]]],
) -> list[frozenset[Fanout]]:
    if _collapses(view):
        return [frozenset()] * len(named)
    return [
        frozenset(
            fanout
            for fanout, columns in repeated.items()
            if _reads(node, columns, env) and not _priced(node, columns, repeated, env)
        )
        for _, node in named
    ]


def _collapses(view: ScopeView) -> bool:
    aggregates = view.scope.find_all(exp.AggFunc)
    return (
        bool(view.group_by)
        or view.distinct
        or any(not isinstance(node.parent, exp.Window) for node in aggregates)
    )


def _expand(projection: exp.Expr, env: Env) -> list[tuple[str, exp.Expr]]:
    sources = _starred(projection, env)
    if sources is None:
        return [(projection.alias_or_name or projection.sql(dialect=DIALECT), projection)]
    star = projection if isinstance(projection, exp.Star) else projection.this
    excluded = {(column.table, column.name) for column in star.args.get("except_") or []}
    return [
        (name, exp.column(name, table=alias))
        for alias in sources
        for name in env.sources.get(alias, {})
        if not {(alias, name), ("", name)} & excluded
    ]


def _starred(projection: exp.Expr, env: Env) -> list[str] | None:
    if isinstance(projection, exp.Star):
        return list(env.sources)
    if isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star):
        return [projection.table]
    return None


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
    # Filtering one source only drops rows, so its grain holds. UNNEST in the projection
    # is a UDTF that repeats rows, and PIVOT reshapes them.
    if view.joins or len(sources) != 1 or _collapses(view) or view.scope.find(exp.UDTF, exp.Pivot):
        return None
    [(alias, shape)] = sources.items()
    if shape.grain is None:
        return None
    columns = [Varies(alias, column) for column in shape.grain]
    if not all(column in exposed for column in columns):
        return None
    return frozenset(exposed[column] for column in columns)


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
