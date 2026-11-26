from datetime import date
from typing import Any

import pyarrow as pa

from verielt.runtime.engine import connect, load_tables, lock_down, query
from verielt.runtime.provenance import source_row_id
from verielt.static_analysis.lineage import DIALECT


def row_ids(table: pa.Table, grain: list[str]) -> list[Any]:
    with connect() as conn:
        load_tables(conn, {"t": table})
        lock_down(conn)
        expression = source_row_id("t", grain).sql(dialect=DIALECT)
        return [row[0] for row in query(conn, f"SELECT {expression} FROM t")]


def test_one_column_grain_id_is_the_value_as_text() -> None:
    table = pa.table({"day": pa.array([date(2026, 10, 1)]), "n": pa.array([7], pa.int32())})

    assert row_ids(table, ["day"]) == ["2026-10-01"]
    assert row_ids(table, ["n"]) == ["7"]


def test_multi_column_grain_ids_bind_over_mixed_types_and_do_not_collide() -> None:
    table = pa.table(
        {
            "order_id": pa.array(["1", "12", "a|b", "a"]),
            "line_no": pa.array([23, 3, 1, 1], pa.int32()),
            "tag": pa.array(["c", "c", "c", "b|c"]),
        }
    )

    assert row_ids(table, ["order_id", "line_no"]) == [
        '["1","23"]',
        '["12","3"]',
        '["a|b","1"]',
        '["a","1"]',
    ]
    assert row_ids(table, ["order_id", "tag"])[2:] == ['["a|b","c"]', '["a","b|c"]']
