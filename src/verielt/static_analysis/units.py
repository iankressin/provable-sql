from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from dataclasses import dataclass
from enum import StrEnum

from sqlglot import exp

from verielt.contracts.models import ColumnSpec
from verielt.results import SemanticViolation, Severity
from verielt.static_analysis.lineage import DIALECT

UNIT_MISMATCH = "SEM002_UNIT_MISMATCH"
SELF = ""


@dataclass(frozen=True)
class Fixed:
    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class Varies:
    alias: str
    column: str

    def __str__(self) -> str:
        column = f"{self.alias}.{self.column}" if self.alias else self.column
        return f"the unit named by {column}"


@dataclass(frozen=True)
class Unknown:
    def __str__(self) -> str:
        return "an unknown unit"


Unit = Fixed | Varies | Unknown
UNKNOWN = Unknown()


class Additivity(StrEnum):
    ADDITIVE = "additive"
    SEMI_ADDITIVE = "semi_additive"
    NON_ADDITIVE = "non_additive"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Conversion:
    source: Varies | Fixed
    to: Fixed


@dataclass(frozen=True)
class ColumnMeta:
    unit: Unit = UNKNOWN
    additivity: Additivity = Additivity.UNKNOWN
    converts: Conversion | None = None

    def map_varies(self, change: Callable[[Varies], Varies | Fixed]) -> "ColumnMeta":
        unit = change(self.unit) if isinstance(self.unit, Varies) else self.unit
        converts = self.converts
        if converts is not None and isinstance(converts.source, Varies):
            converts = Conversion(change(converts.source), converts.to)
        return ColumnMeta(unit, self.additivity, converts)


OPAQUE = ColumnMeta()

# Groups of sources. An outer join pads the rows it does not match with NULL, so its ON
# condition holds on a row only when the row reads a source from each group.
Needs = tuple[frozenset[str], ...]


@dataclass(frozen=True)
class Link:
    """The columns one join or filter condition reads, and whether it makes them equal."""

    columns: frozenset[Varies]
    equal: bool
    needs: Needs = ()

    def holds(self, reads: Set[str]) -> bool:
        return all(group & reads for group in self.needs)


@dataclass(frozen=True)
class Env:
    sources: Mapping[str, Mapping[str, ColumnMeta]]
    grouped: frozenset[Varies] = frozenset()
    mixed_units_allowed: bool = False
    links: tuple[Link, ...] = ()
    # Aliases that read a contract input, not a CTE or subquery.
    inputs: frozenset[str] = frozenset()

    def resolve(self, column: exp.Column) -> tuple[str, str] | None:
        name, table = column.name, column.table
        if table:
            return (table, name) if name in self.sources.get(table, {}) else None
        owners = [alias for alias, columns in self.sources.items() if name in columns]
        return (owners[0], name) if len(owners) == 1 else None

    def lookup(self, column: exp.Column) -> ColumnMeta:
        found = self.resolve(column)
        return OPAQUE if found is None else self.sources[found[0]][found[1]]

    def aliases(self, node: exp.Expr) -> set[str]:
        return {found[0] for column in node.find_all(exp.Column) if (found := self.resolve(column))}

    def candidates(self, column: exp.Column) -> list[Varies]:
        if found := self.resolve(column):
            return [Varies(*found)]
        if column.table:
            return []
        return [
            Varies(alias, column.name)
            for alias, names in self.sources.items()
            if column.name in names
        ]

    def equated(self, reads: Set[str]) -> dict[Varies, Varies]:
        """Maps each column that a condition holding on the read sources equates to one root."""
        parent: dict[Varies, Varies] = {}

        def root(unit: Varies) -> Varies:
            while parent.get(unit, unit) != unit:
                unit = parent[unit]
            return unit

        for link in self.links:
            if link.equal and link.holds(reads):
                first, *rest = link.columns
                for unit in rest:
                    parent[root(unit)] = root(first)
        return {unit: root(unit) for unit in parent}

    def same_unit(self, one: Unit, other: Unit, reads: Set[str]) -> bool:
        if isinstance(one, Varies) and isinstance(other, Varies):
            equated = self.equated(reads)
            return equated.get(one, one) == equated.get(other, other)
        return one == other

    def unrelated(self, amount: Unit, rate: Unit, reads: Set[str]) -> bool:
        """Whether no condition ties the rate's unit column to the amount's source at all."""
        if not (isinstance(amount, Varies) and isinstance(rate, Varies)):
            return False
        # A CTE or subquery may have tied its columns in a way that does not carry out of it,
        # and a condition may tie the rate's unit through another source, as a join back on
        # the amount's key does. Either may make the two equal, so only their absence counts.
        visible = all(unit.column in self.sources.get(unit.alias, {}) for unit in (amount, rate))
        return (
            visible
            and amount.alias != rate.alias
            and {amount.alias, rate.alias} <= self.inputs
            and not any(
                link.holds(reads)
                and rate in link.columns
                and any(unit.alias != rate.alias for unit in link.columns)
                for link in self.links
            )
        )

    def mixes_units(self, unit: Unit) -> bool:
        return (
            isinstance(unit, Varies) and unit not in self.grouped and not self.mixed_units_allowed
        )


def column_meta(alias: str, spec: ColumnSpec) -> ColumnMeta:
    unit: Unit = UNKNOWN
    if spec.unit is not None:
        unit = Fixed(spec.unit)
    elif spec.unit_column is not None:
        unit = Varies(alias, spec.unit_column.lower())
    converts = None
    if spec.converts is not None:
        source = Varies(alias, spec.converts.unit_column.lower())
        converts = Conversion(source, Fixed(spec.converts.to))
    additivity = Additivity(spec.additivity) if spec.additivity else Additivity.UNKNOWN
    return ColumnMeta(unit, additivity, converts)


def build_env(
    sources: Mapping[str, Mapping[str, ColumnMeta]],
    where_terms: Iterable[exp.Expr],
    join_terms: Iterable[tuple[exp.Expr, Needs]],
    links: Iterable[Link],
    group_by: Iterable[exp.Expr],
    mixed_units_allowed: bool,
    inputs: frozenset[str],
) -> Env:
    where_terms = list(where_terms)
    visible = Env(sources)
    fixed = dict(_narrowings(visible, where_terms))
    narrowed = {
        alias: {
            name: meta.map_varies(lambda unit: fixed.get(unit, unit))
            for name, meta in columns.items()
        }
        for alias, columns in sources.items()
    }
    grouped = frozenset(
        Varies(*found)
        for key in group_by
        if isinstance(key, exp.Column) and (found := visible.resolve(key))
    )
    conditions = [(term, ()) for term in where_terms] + list(join_terms)
    every = [*links, *(_link(visible, term, needs) for term, needs in conditions)]
    return Env(narrowed, grouped, mixed_units_allowed, tuple(every), inputs)


def aggregate_argument(aggregate: exp.Expr) -> exp.Expr:
    argument: exp.Expr | None = aggregate.this
    if isinstance(argument, exp.Distinct):
        argument = argument.expressions[0]
    # COUNT() with no argument counts rows, as COUNT(*) does.
    return exp.Star() if argument is None else argument


def finding(rule_id: str, message: str, node: exp.Expr | None) -> SemanticViolation:
    snippet = None if node is None else node.sql(dialect=DIALECT)
    return SemanticViolation(
        rule_id=rule_id, severity=Severity.ERROR, message=message, sql_snippet=snippet
    )


def infer(expression: exp.Expr, env: Env) -> tuple[ColumnMeta, list[SemanticViolation]]:
    match expression:
        case exp.Paren() | exp.Alias() | exp.Cast():
            return infer(expression.this, env)
        case exp.Column():
            return env.lookup(expression), []
        case exp.Query():
            return OPAQUE, []
        case exp.Add() | exp.Sub():
            return _shared(expression, [expression.left, expression.right], [], env)
        case exp.Coalesce():
            return _shared(expression, [expression.this, *expression.expressions], [], env)
        case exp.Case():
            ifs = expression.args.get("ifs") or []
            values = [branch.args["true"] for branch in ifs]
            conditions = [branch.this for branch in ifs]
            return _shared(
                expression,
                values + _present(expression.args.get("default")),
                conditions + _present(expression.this),
                env,
            )
        case exp.If():
            values = [expression.args["true"], *_present(expression.args.get("false"))]
            return _shared(expression, values, [expression.this], env)
        case exp.Mul():
            return _multiply(expression, env)
        case exp.Div():
            return _divide(expression, env)
        case exp.Sum() | exp.Avg():
            meta, found = infer(aggregate_argument(expression), env)
            unit = UNKNOWN if env.mixes_units(meta.unit) else meta.unit
            additivity = _AGGREGATE_ADDITIVITY[type(expression)]
            return ColumnMeta(unit, additivity), found
        case exp.Min() | exp.Max():
            meta, found = infer(aggregate_argument(expression), env)
            return ColumnMeta(meta.unit, Additivity.UNKNOWN), found
        case exp.Count():
            _, found = infer(aggregate_argument(expression), env)
            return ColumnMeta(UNKNOWN, Additivity.ADDITIVE), found
        case _:
            return OPAQUE, _findings(expression.iter_expressions(), env)


_AGGREGATE_ADDITIVITY = {exp.Sum: Additivity.ADDITIVE, exp.Avg: Additivity.NON_ADDITIVE}


def _shared(
    node: exp.Expr,
    values: list[exp.Expr],
    conditions: list[exp.Expr],
    env: Env,
) -> tuple[ColumnMeta, list[SemanticViolation]]:
    inferred = [infer(value, env) for value in values]
    found = [item for _, items in inferred for item in items] + _findings(conditions, env)
    metas = [meta for meta, _ in inferred]
    units = list(dict.fromkeys(meta.unit for meta in metas if not isinstance(meta.unit, Unknown)))
    unit: Unit = units[0] if len(units) == 1 else UNKNOWN
    if len(units) > 1:
        mixed = " with ".join(str(item) for item in units)
        found.append(finding(UNIT_MISMATCH, f"mixes {mixed}", node))
    return ColumnMeta(unit, _combined([meta.additivity for meta in metas])), found


def _multiply(node: exp.Mul, env: Env) -> tuple[ColumnMeta, list[SemanticViolation]]:
    (left, left_found), (right, right_found) = infer(node.left, env), infer(node.right, env)
    found = left_found + right_found
    if _is_literal(node.right):
        return ColumnMeta(UNKNOWN, left.additivity), found
    if _is_literal(node.left):
        return ColumnMeta(UNKNOWN, right.additivity), found
    pairs = ((left, right), (right, left))
    # An outer join's condition holds on the product's rows only when a NULL in the padded
    # source makes the product NULL. That is sure only for a source of the amount or rate
    # column itself, not for a column read in a CASE condition or a COALESCE.
    reads = _source(node.left, env) | _source(node.right, env)
    for amount, rate in pairs:
        if rate.converts is not None and env.same_unit(amount.unit, rate.converts.source, reads):
            return ColumnMeta(rate.converts.to, amount.additivity), found
    for amount, rate in pairs:
        source = rate.converts.source if rate.converts is not None else UNKNOWN
        # Both unit columns are in scope, so the query could have tied them and did not:
        # each amount may meet the rate of another unit.
        if env.unrelated(amount.unit, source, reads):
            message = (
                f"multiplies a value in {amount.unit} by a rate that converts from {source}, "
                "but no join or filter makes the two equal"
            )
            found.append(finding(UNIT_MISMATCH, message, node))
            break
    return OPAQUE, found


def _source(node: exp.Expr, env: Env) -> set[str]:
    while isinstance(node, exp.Paren | exp.Alias | exp.Cast):
        node = node.this
    if isinstance(node, exp.Column) and (found := env.resolve(node)):
        return {found[0]}
    return set()


def _divide(node: exp.Div, env: Env) -> tuple[ColumnMeta, list[SemanticViolation]]:
    (left, left_found), (_, right_found) = infer(node.left, env), infer(node.right, env)
    found = left_found + right_found
    if _is_literal(node.right):
        return ColumnMeta(UNKNOWN, left.additivity), found
    if isinstance(node.right.unnest(), exp.Column):
        return ColumnMeta(UNKNOWN, Additivity.NON_ADDITIVE), found
    return OPAQUE, found


def _combined(additivities: list[Additivity]) -> Additivity:
    if all(item is Additivity.ADDITIVE for item in additivities):
        return Additivity.ADDITIVE
    for weakest in (Additivity.NON_ADDITIVE, Additivity.SEMI_ADDITIVE):
        if weakest in additivities:
            return weakest
    return Additivity.UNKNOWN


def _findings(nodes: Iterable[exp.Expr], env: Env) -> list[SemanticViolation]:
    return [item for node in nodes for item in infer(node, env)[1]]


def _narrowings(env: Env, terms: Iterable[exp.Expr]) -> Iterator[tuple[Varies, Fixed]]:
    for term in terms:
        if not isinstance(term, exp.EQ):
            continue
        for column, value in ((term.this, term.expression), (term.expression, term.this)):
            if (
                isinstance(column, exp.Column)
                and isinstance(value, exp.Literal)
                and value.is_string
                and (found := env.resolve(column))
            ):
                yield Varies(*found), Fixed(value.this)


def _link(env: Env, term: exp.Expr, needs: Needs) -> Link:
    if isinstance(term, exp.EQ):
        this, other = term.this.unnest(), term.expression.unnest()
        if isinstance(this, exp.Column) and isinstance(other, exp.Column):
            if (one := env.resolve(this)) and (two := env.resolve(other)):
                return Link(frozenset({Varies(*one), Varies(*two)}), True, needs)
    columns = frozenset(
        unit for column in term.find_all(exp.Column) for unit in env.candidates(column)
    )
    return Link(columns, False, needs)


def _is_literal(node: exp.Expr) -> bool:
    node = node.unnest()
    if isinstance(node, exp.Neg):
        node = node.this.unnest()
    return isinstance(node, exp.Literal)


def _present(node: exp.Expr | None) -> list[exp.Expr]:
    return [] if node is None else [node]
