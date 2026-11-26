from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property

from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope

from verielt.contracts.models import DataProductContract, OutputSpec
from verielt.results import SemanticViolation, Severity, StaticCheckResult
from verielt.static_analysis.lineage import (
    DIALECT,
    ScopeView,
    Source,
    parse,
    scope_views,
)
from verielt.static_analysis.units import (
    OPAQUE,
    SELF,
    UNIT_MISMATCH,
    Additivity,
    ColumnMeta,
    Env,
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
MIXED_UNIT_AGG = "SEM007_MIXED_UNIT_AGG"


@dataclass(frozen=True)
class TableShape:
    columns: dict[str, ColumnMeta]


UNSEEN = TableShape({})


@dataclass(frozen=True)
class CheckedScope:
    view: ScopeView
    env: Env
    shape: TableShape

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
                view.group_by,
                self.contract.transformation.allow_mixed_units,
            )
            shape = _scope_shape(view, env)
            shapes[view.scope] = shape
            checked.append(CheckedScope(view, env, shape))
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
    return TableShape(columns)


def _lift(alias: str, shape: TableShape) -> dict[str, ColumnMeta]:
    return {
        name: meta.map_varies(lambda unit: Varies(alias, unit.column))
        for name, meta in shape.columns.items()
    }


def _scope_shape(view: ScopeView, env: Env) -> TableShape:
    query = view.scope.expression
    if not isinstance(query, exp.Select):
        names = query.named_selects if isinstance(query, exp.Query) else []
        return TableShape({name: OPAQUE for name in names})
    named = [item for projection in view.projections for item in _expand(projection, env)]
    columns = {name: infer(node, env)[0] for name, node in named}
    exposed: dict[Varies, str] = {}
    for name, node in named:
        if isinstance(node, exp.Column) and (found := env.resolve(node)):
            exposed.setdefault(Varies(*found), name)
    own = {
        name: meta.map_varies(lambda unit: Varies(SELF, exposed.get(unit, unit.column)))
        for name, meta in columns.items()
    }
    return TableShape(own)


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


def _known(meta: ColumnMeta) -> bool:
    return not isinstance(meta.unit, Unknown)


def _projection(scope: CheckedScope, name: str) -> exp.Expr | None:
    return next((node for node in scope.view.projections if node.alias_or_name == name), None)
