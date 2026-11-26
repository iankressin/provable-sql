from collections.abc import Sequence

from sqlglot import exp


def source_row_id(alias: str, grain: Sequence[str]) -> exp.Expr:
    values = [_as_text(exp.column(column, table=alias, quoted=True)) for column in grain]
    if len(values) == 1:
        return values[0]
    # A DuckDB list needs one element type, and JSON keeps ("a|b", "c") apart from ("a", "b|c").
    return _as_text(exp.Anonymous(this="to_json", expressions=[exp.Array(expressions=values)]))


def _as_text(node: exp.Expr) -> exp.Expr:
    return exp.cast(node, exp.DataType.Type.VARCHAR)
