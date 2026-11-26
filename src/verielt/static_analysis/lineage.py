import hashlib
from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import Scope, traverse_scope

DIALECT = "duckdb"

Source = exp.Table | Scope


@dataclass(frozen=True)
class JoinStep:
    before: frozenset[str]
    alias: str
    join: exp.Join


@dataclass(frozen=True)
class ScopeView:
    scope: Scope
    sources: dict[str, Source]
    projections: list[exp.Expr]
    joins: list[JoinStep]
    group_by: list[exp.Expr]
    where_terms: list[exp.Expr]
    distinct: bool

    @property
    def clauses(self) -> list[exp.Expr]:
        select = self.scope.expression
        conditions = [step.join.args.get("on") for step in self.joins]
        conditions += [select.args.get(name) for name in ("where", "having", "qualify")]
        return [*self.projections, *(node for node in conditions if node is not None)]


def parse(sql: str) -> exp.Query:
    statements = [statement for statement in sqlglot.parse(sql, read=DIALECT) if statement]
    if len(statements) != 1:
        raise ValueError(f"expected one SQL statement, found {len(statements)}")
    statement = statements[0]
    if not isinstance(statement, exp.Query):
        raise ValueError(f"expected a SELECT statement, found {statement.key.upper()}")
    return statement


def sql_fingerprints(sql_bytes: bytes) -> tuple[str, str]:
    tree = normalize_identifiers(parse(sql_bytes.decode("utf-8")), dialect=DIALECT)
    canonical = tree.sql(dialect=DIALECT, comments=False)
    return _sha256(sql_bytes), _sha256(canonical.encode("utf-8"))


def referenced_tables(tree: exp.Expr) -> set[str]:
    ctes = {cte.alias_or_name for cte in tree.find_all(exp.CTE)}
    return {_table_name(table) for table in tree.find_all(exp.Table)} - ctes


def scope_views(tree: exp.Query) -> list[ScopeView]:
    return [_view(scope) for scope in traverse_scope(tree)]


def and_terms(condition: exp.Expr | None) -> list[exp.Expr]:
    if condition is None:
        return []
    node = condition.unnest()
    if isinstance(node, exp.Where):
        return and_terms(node.this)
    if isinstance(node, exp.And):
        return and_terms(node.left) + and_terms(node.right)
    return [node]


def _view(scope: Scope) -> ScopeView:
    select = scope.expression
    if not isinstance(select, exp.Select):
        return ScopeView(scope, {}, [], [], [], [], distinct=False)
    sources = {name: source for name, (_, source) in scope.selected_sources.items()}
    return ScopeView(
        scope=scope,
        sources=sources,
        projections=list(select.expressions),
        joins=_join_steps(select),
        group_by=_group_by(select),
        where_terms=and_terms(select.args.get("where")),
        distinct=select.args.get("distinct") is not None,
    )


def _join_steps(select: exp.Select) -> list[JoinStep]:
    from_ = select.args.get("from_")
    seen = [from_.this.alias_or_name] if from_ is not None else []
    steps = []
    for join in select.args.get("joins") or []:
        steps.append(JoinStep(frozenset(seen), join.this.alias_or_name, join))
        seen.append(join.this.alias_or_name)
    return steps


def _group_by(select: exp.Select) -> list[exp.Expr]:
    group = select.args.get("group")
    if group is None:
        return []
    projections = [projection.unalias() for projection in select.expressions]
    if group.args.get("all"):
        return [node for node in projections if not node.find(exp.AggFunc)]
    return [_by_position(key, projections) for key in group.iter_expressions()]


def _by_position(key: exp.Expr, projections: list[exp.Expr]) -> exp.Expr:
    if isinstance(key, exp.Literal) and key.is_int and 1 <= int(key.this) <= len(projections):
        return projections[int(key.this) - 1]
    return key


def _table_name(table: exp.Table) -> str:
    node: exp.Expr = table.this
    if isinstance(node, exp.Identifier):
        return ".".join(part.name for part in table.parts)
    return node.sql(dialect=DIALECT)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
