from typing import Any

import pyarrow as pa

from verielt.errors import VerieltError


def python_rows(table: pa.Table) -> list[dict[str, Any]]:
    """The table's rows as Python values, with each nanosecond timestamp as text.

    Raises VerieltError for any other value that Python cannot hold.
    """
    # Without pandas, pyarrow cannot turn a nanosecond timestamp into a datetime.
    for index, field in enumerate(table.schema):
        if pa.types.is_timestamp(field.type) and field.type.unit == "ns":
            table = table.set_column(index, field.name, table.column(index).cast(pa.string()))
    try:
        rows: list[dict[str, Any]] = table.to_pylist()
    except (ValueError, OverflowError) as exc:
        raise VerieltError(f"cannot read a value as Python data: {exc}") from exc
    return rows
