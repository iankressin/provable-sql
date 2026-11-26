import math
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
import yaml

from verielt import load_contract
from verielt.contracts import LoadedContract
from verielt.runtime import provenance
from verielt.runtime.engine import (
    build_tables,
    connect,
    fetch_arrow,
    load_tables,
    lock_down,
    query,
    run_into,
)
from verielt.runtime.provenance import (
    Fallback,
    ProvenanceResult,
    capture_provenance,
    rewrite_for_provenance,
    source_row_id,
)
from verielt.static_analysis.lineage import DIALECT
from verielt.verification.invariants import OUTPUT_TABLE

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "ecommerce_revenue"
OCT_1 = date(2026, 10, 1)
OCT_2 = date(2026, 10, 2)
# Stored out of order, so a list kept in scan order is not sorted by accident.
ORDERS = [
    {
        "order_id": "o3",
        "order_date": OCT_1,
        "currency": "EUR",
        "gross_amount": 100.0,
        "fx_rate": 1.1,
    },
    {
        "order_id": "o1",
        "order_date": OCT_1,
        "currency": "USD",
        "gross_amount": 50.0,
        "fx_rate": 1.0,
    },
    {
        "order_id": "o2",
        "order_date": OCT_2,
        "currency": "USD",
        "gross_amount": 80.0,
        "fx_rate": 1.0,
    },
]
REFUNDS = [
    {"refund_id": "r3", "order_id": "o1", "refund_amount": 5.0},
    {"refund_id": "r1", "order_id": "o3", "refund_amount": 20.0},
    {"refund_id": "r2", "order_id": "o1", "refund_amount": 3.0},
]
ONE_REFUND_PER_ORDER = REFUNDS[:2]
ROWS = {"orders": ORDERS, "refunds": REFUNDS}
INPUTS = {
    "orders": {
        "path": "orders.parquet",
        "grain": ["order_id"],
        "columns": {
            "order_id": {"type": "VARCHAR", "nullable": False},
            "order_date": {"type": "DATE", "nullable": False},
            "currency": {"type": "VARCHAR", "nullable": False},
            "gross_amount": {"type": "DOUBLE", "nullable": False},
            "fx_rate": {"type": "DOUBLE", "nullable": False},
        },
    },
    "refunds": {
        "path": "refunds.parquet",
        "grain": ["refund_id"],
        "columns": {
            "refund_id": {"type": "VARCHAR", "nullable": False},
            "order_id": {"type": "VARCHAR", "nullable": False},
            "refund_amount": {"type": "DOUBLE", "nullable": False},
        },
    },
}
REFUND_TOTALS = """
WITH refund_totals AS (
  SELECT order_id, SUM(refund_amount) AS refund_total FROM refunds GROUP BY order_id
)
"""


def example_contract(sql_name: str = "mart_daily_revenue.sql") -> LoadedContract:
    return load_contract(EXAMPLE / "contract.yaml", sql_override=EXAMPLE / "models" / sql_name)


def contract_for(
    tmp_path: Path, sql: str, grain: Mapping[str, str], inputs: Mapping[str, Any] = INPUTS
) -> LoadedContract:
    (tmp_path / "model.sql").write_text(sql, encoding="utf-8")
    contract = {
        "apiVersion": "verielt/v1",
        "kind": "DataProductContract",
        "metadata": {"name": "test", "version": "1", "owner": "tests"},
        "inputs": dict(inputs),
        "transformation": {"dialect": "duckdb", "sql_path": "model.sql"},
        "output": {
            "grain": list(grain),
            "columns": {c: {"type": t, "nullable": False} for c, t in grain.items()},
        },
        "invariants": [],
    }
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return load_contract(path)


def capture(
    contract: LoadedContract, rows: Mapping[str, Sequence[Mapping[str, Any]]] = ROWS
) -> tuple[list[dict[str, Any]], ProvenanceResult]:
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, rows))
        lock_down(conn)
        run_into(conn, contract.sql_text, OUTPUT_TABLE)
        output = fetch_arrow(conn, OUTPUT_TABLE).to_pylist()
        return output, capture_provenance(conn, contract.sql_text, contract)


def sidecar(result: ProvenanceResult, key: str) -> dict[Any, dict[str, Any]]:
    assert result.table is not None
    return {row[key]: row for row in result.table.to_pylist()}


def traced_sum(ids: list[str], rows: list[dict[str, Any]], key: str, value: Any) -> float:
    by_id = {row[key]: row for row in rows}
    return math.fsum(value(by_id[source_id]) for source_id in ids)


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


def test_showcase_lists_every_order_and_refund_behind_each_date() -> None:
    _, result = capture(example_contract())

    assert result.mode == "tuple_level"
    assert result.fallback_reason is None
    assert result.inputs == ("orders", "refunds")
    assert result.check.passed, result.check
    assert result.table is not None
    assert result.table.column_names == ["order_date", "_prov_orders", "_prov_refunds"]
    assert sidecar(result, "order_date") == {
        OCT_1: {
            "order_date": OCT_1,
            "_prov_orders": ["o1", "o3"],
            "_prov_refunds": ["r1", "r2", "r3"],
        },
        OCT_2: {"order_date": OCT_2, "_prov_orders": ["o2"], "_prov_refunds": []},
    }


def test_traced_rows_reproduce_showcase_revenue_and_refunds() -> None:
    output, result = capture(example_contract())
    traced = sidecar(result, "order_date")

    for row in output:
        ids = traced[row["order_date"]]
        gross = traced_sum(
            ids["_prov_orders"], ORDERS, "order_id", lambda o: o["gross_amount"] * o["fx_rate"]
        )
        refunds = traced_sum(
            ids["_prov_refunds"], REFUNDS, "refund_id", lambda r: r["refund_amount"]
        )
        assert gross == pytest.approx(row["gross_revenue"], abs=1e-9)
        assert refunds == pytest.approx(row["total_refunds"], abs=1e-9)


def test_flat_join_group_by_traces_rows_that_reproduce_gross_revenue() -> None:
    rows = {"orders": ORDERS, "refunds": ONE_REFUND_PER_ORDER}
    output, result = capture(example_contract("buggy_fanout.sql"), rows)
    traced = sidecar(result, "order_date")

    assert result.mode == "tuple_level"
    assert result.check.passed, result.check
    for row in output:
        ids = traced[row["order_date"]]
        gross = traced_sum(
            ids["_prov_orders"], ORDERS, "order_id", lambda o: o["gross_amount"] * o["fx_rate"]
        )
        assert gross == pytest.approx(row["gross_revenue"], abs=1e-9)


def test_fan_out_join_lists_each_source_row_once() -> None:
    _, result = capture(example_contract("buggy_fanout.sql"))

    assert sidecar(result, "order_date")[OCT_1]["_prov_orders"] == ["o1", "o3"]
    assert sidecar(result, "order_date")[OCT_1]["_prov_refunds"] == ["r1", "r2", "r3"]


def test_unmatched_left_join_rows_hold_empty_lists(tmp_path: Path) -> None:
    sql = (
        REFUND_TOTALS
        + """
SELECT o.order_id, rt.refund_total
FROM orders o LEFT JOIN refund_totals rt ON rt.order_id = o.order_id
"""
    )
    _, result = capture(contract_for(tmp_path, sql, {"order_id": "VARCHAR"}))

    assert result.check.passed, result.check
    assert {key: row["_prov_refunds"] for key, row in sidecar(result, "order_id").items()} == {
        "o1": ["r2", "r3"],
        "o2": [],
        "o3": ["r1"],
    }


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 'all' AS scope, SUM(gross_amount) AS total FROM orders",
        # sqlglot parses fsum as an anonymous call, not an aggregate.
        "SELECT 'all' AS scope, fsum(gross_amount) AS total FROM orders",
        "SELECT 'all' AS scope FROM orders HAVING true",
    ],
)
def test_aggregate_without_group_by_is_one_group(tmp_path: Path, sql: str) -> None:
    _, result = capture(contract_for(tmp_path, sql, {"scope": "VARCHAR"}))

    assert result.check.passed, result.check
    assert sidecar(result, "scope") == {
        "all": {"scope": "all", "_prov_orders": ["o1", "o2", "o3"], "_prov_refunds": []}
    }


def test_lists_are_sorted_and_identical_across_runs() -> None:
    contract = example_contract()
    _, first = capture(contract)
    _, second = capture(contract)
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, ROWS))
        lock_down(conn)
        run_into(conn, contract.sql_text, OUTPUT_TABLE)
        third = capture_provenance(conn, contract.sql_text, contract)
        fourth = capture_provenance(conn, contract.sql_text, contract)

    assert first.table is not None
    for other in (second, third, fourth):
        assert other.table is not None
        assert other.table.equals(first.table)
    for row in first.table.to_pylist():
        for column in ("_prov_orders", "_prov_refunds"):
            assert row[column] == sorted(row[column])


def test_multi_column_grain_contract_traces_each_line(tmp_path: Path) -> None:
    lines = {
        "path": "lines.parquet",
        "grain": ["order_id", "line_no"],
        "columns": {
            "order_id": {"type": "VARCHAR", "nullable": False},
            "line_no": {"type": "INTEGER", "nullable": False},
            "amount": {"type": "DOUBLE", "nullable": False},
        },
    }
    sql = "SELECT order_id, line_no, amount FROM lines"
    contract = contract_for(
        tmp_path, sql, {"order_id": "VARCHAR", "line_no": "INTEGER"}, {"lines": lines}
    )
    rows = [
        {"order_id": "1", "line_no": 23, "amount": 1.0},
        {"order_id": "12", "line_no": 3, "amount": 2.0},
    ]
    _, result = capture(contract, {"lines": rows})

    assert result.check.passed, result.check
    assert result.table is not None
    assert sorted(result.table.to_pylist(), key=lambda row: row["order_id"]) == [
        {"order_id": "1", "line_no": 23, "_prov_lines": ['["1","23"]']},
        {"order_id": "12", "line_no": 3, "_prov_lines": ['["12","3"]']},
    ]


def capture_against(contract: LoadedContract, forced_output: str) -> ProvenanceResult:
    """Capture after replacing the output, as if the output run had given other rows."""
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, ROWS))
        lock_down(conn)
        run_into(conn, contract.sql_text, OUTPUT_TABLE)
        run_into(conn, forced_output, OUTPUT_TABLE)
        return capture_provenance(conn, contract.sql_text, contract)


@pytest.mark.parametrize(
    ("forced_output", "unmatched"),
    [
        pytest.param(
            f"SELECT * FROM {OUTPUT_TABLE} WHERE order_date = DATE '2026-10-01'",
            1,
            id="missing-key",
        ),
        pytest.param(
            f"SELECT * FROM {OUTPUT_TABLE} UNION ALL "
            f"SELECT * FROM {OUTPUT_TABLE} WHERE order_date = DATE '2026-10-01'",
            1,
            id="repeated-key",
        ),
        pytest.param(
            f"SELECT order_date, gross_revenue + 0.02 AS gross_revenue, total_refunds, "
            f"net_revenue FROM {OUTPUT_TABLE}",
            2,
            id="double-beyond-tolerance",
        ),
    ],
)
def test_output_rows_the_provenance_query_does_not_give_fail_the_check(
    forced_output: str, unmatched: int
) -> None:
    result = capture_against(example_contract(), forced_output)

    assert result.mode == "tuple_level"
    assert result.check.id == "provenance"
    assert result.check.kind == "provenance"
    assert not result.check.passed
    assert result.check.observed == unmatched
    assert result.check.expected == 0


def test_double_cells_within_the_contract_tolerance_pass() -> None:
    forced = (
        f"SELECT order_date, gross_revenue + 1e-12 AS gross_revenue, total_refunds, "
        f"net_revenue FROM {OUTPUT_TABLE}"
    )
    result = capture_against(example_contract(), forced)

    assert result.check.passed, result.check
    assert result.check.tolerance == 0.01


def test_double_cells_compare_exactly_when_the_contract_has_no_tolerance(tmp_path: Path) -> None:
    sql = "SELECT order_date, sum(gross_amount) AS g FROM orders GROUP BY order_date"
    contract = contract_for(tmp_path, sql, {"order_date": "DATE"})
    result = capture_against(contract, f"SELECT order_date, g + 1e-12 AS g FROM {OUTPUT_TABLE}")

    assert not result.check.passed
    assert result.check.observed == 2
    assert result.check.tolerance == 0.0


def test_a_changed_integer_cell_fails_the_check(tmp_path: Path) -> None:
    sql = "SELECT order_date, count(*) AS n FROM orders GROUP BY order_date"
    contract = contract_for(tmp_path, sql, {"order_date": "DATE"})
    forced = f"SELECT order_date, CASE WHEN n = 1 THEN 5 ELSE n END AS n FROM {OUTPUT_TABLE}"
    result = capture_against(contract, forced)

    assert not result.check.passed
    assert result.check.observed == 1


def test_output_columns_the_provenance_query_does_not_give_fail_the_check() -> None:
    forced = f"SELECT *, 1 AS extra FROM {OUTPUT_TABLE}"
    result = capture_against(example_contract(), forced)

    assert not result.check.passed
    assert result.check.error is not None
    assert "extra" in result.check.error


def test_rewritten_query_that_errors_fails_the_check() -> None:
    contract = example_contract()
    sql = "SELECT order_date FROM orders WHERE no_such_column = 1"
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, ROWS))
        lock_down(conn)
        result = capture_provenance(conn, sql, contract)

    assert result.mode == "tuple_level"
    assert result.table is None
    assert not result.check.passed
    assert result.check.error is not None
    assert "no_such_column" in result.check.error


NULL_ID_ORDER = {**ORDERS[1], "order_id": None}


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT order_date, count(*) AS n FROM orders GROUP BY order_date",
        "SELECT order_id, order_date FROM orders",
    ],
)
def test_null_in_a_traced_input_grain_fails_the_check(tmp_path: Path, sql: str) -> None:
    contract = contract_for(tmp_path, sql, {"order_date": "DATE"})
    _, result = capture(contract, {"orders": [*ORDERS, NULL_ID_ORDER], "refunds": REFUNDS})

    assert result.table is None
    assert not result.check.passed
    assert result.check.error == (
        "input orders has 1 row with NULL in its grain (order_id); a NULL grain gives no source ID"
    )


def test_null_in_one_part_of_a_multi_column_grain_fails_the_check(tmp_path: Path) -> None:
    lines = {
        "path": "lines.parquet",
        "grain": ["order_id", "line_no"],
        "columns": {
            "order_id": {"type": "VARCHAR", "nullable": False},
            "line_no": {"type": "INTEGER", "nullable": False},
        },
    }
    sql = "SELECT order_id, count(*) AS n FROM lines GROUP BY order_id"
    contract = contract_for(tmp_path, sql, {"order_id": "VARCHAR"}, {"lines": lines})
    rows = [
        {"order_id": "a", "line_no": 1},
        {"order_id": "a", "line_no": None},
        {"order_id": None, "line_no": 2},
    ]
    _, result = capture(contract, {"lines": rows})

    assert not result.check.passed
    assert result.check.error is not None
    assert "input lines has 2 rows with NULL in its grain (order_id, line_no)" in result.check.error


def test_null_grain_in_an_input_the_query_does_not_read_is_fine(tmp_path: Path) -> None:
    sql = "SELECT order_date, count(*) AS n FROM orders GROUP BY order_date"
    contract = contract_for(tmp_path, sql, {"order_date": "DATE"})
    refunds = [*REFUNDS, {"refund_id": None, "order_id": "o2", "refund_amount": 1.0}]
    _, result = capture(contract, {"orders": ORDERS, "refunds": refunds})

    assert result.check.passed, result.check


def test_self_join_merges_both_sides_into_one_list(tmp_path: Path) -> None:
    sql = """
SELECT a.order_id, b.order_id AS earlier_order
FROM orders a JOIN orders b ON b.order_date = a.order_date AND b.order_id < a.order_id
"""
    _, result = capture(contract_for(tmp_path, sql, {"order_id": "VARCHAR"}))

    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "order_id").items()} == {
        "o3": ["o1", "o3"]
    }


def test_input_read_twice_through_a_cte_merges_lists(tmp_path: Path) -> None:
    sql = """
WITH daily AS (SELECT order_date, SUM(gross_amount) AS gross FROM orders GROUP BY order_date)
SELECT a.order_date, a.gross - b.gross AS change
FROM daily a JOIN daily b ON b.order_date + 1 = a.order_date
"""
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.check.passed, result.check
    assert sidecar(result, "order_date")[OCT_2]["_prov_orders"] == ["o1", "o2", "o3"]


def test_select_distinct_merges_the_lists_of_rows_it_collapses(tmp_path: Path) -> None:
    sql = "SELECT DISTINCT order_date FROM orders"
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "order_date").items()} == {
        OCT_1: ["o1", "o3"],
        OCT_2: ["o2"],
    }


def test_distinct_on_keeps_the_list_of_the_row_it_keeps(tmp_path: Path) -> None:
    sql = """
SELECT DISTINCT ON (order_date) order_date, order_id FROM orders ORDER BY order_date, order_id
"""
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "order_date").items()} == {
        OCT_1: ["o1"],
        OCT_2: ["o2"],
    }


def test_staging_cte_with_a_plain_star_stays_tuple_level(tmp_path: Path) -> None:
    sql = "WITH s AS (SELECT * FROM orders) SELECT order_date, count(*) AS n FROM s GROUP BY 1"
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert sidecar(result, "order_date")[OCT_1]["_prov_orders"] == ["o1", "o3"]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM orders AS o(oid)",
        "WITH c(oid) AS (SELECT order_id, order_date FROM orders) SELECT * FROM c",
        "WITH c AS (SELECT order_id, order_date FROM orders) SELECT x.* FROM c AS x(oid)",
    ],
)
def test_star_expansion_follows_column_alias_lists(tmp_path: Path, sql: str) -> None:
    _, result = capture(contract_for(tmp_path, sql, {"oid": "VARCHAR"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "oid").items()} == {
        "o1": ["o1"],
        "o2": ["o2"],
        "o3": ["o3"],
    }


def test_star_expansion_uses_the_input_columns_duckdb_sees(tmp_path: Path) -> None:
    sql = "WITH c(day) AS (SELECT * FROM orders) SELECT day, max(note) AS note FROM c GROUP BY day"
    contract = contract_for(tmp_path, sql, {"day": "DATE"})
    tables = build_tables(contract.spec, ROWS)
    reordered = tables["orders"].select(["order_date", "order_id", "currency", "gross_amount"])
    tables["orders"] = reordered.append_column("fx_rate", tables["orders"]["fx_rate"])
    tables["orders"] = tables["orders"].append_column("note", pa.array(["a", "b", "c"]))
    with connect() as conn:
        load_tables(conn, tables)
        lock_down(conn)
        run_into(conn, sql, OUTPUT_TABLE)
        result = capture_provenance(conn, sql, contract)

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "day").items()} == {
        OCT_1: ["o1", "o3"],
        OCT_2: ["o2"],
    }


@pytest.mark.parametrize("projection", ["*", "o.*, e.earlier_id"])
def test_star_does_not_copy_provenance_lists(tmp_path: Path, projection: str) -> None:
    sql = f"""
WITH earlier AS (SELECT order_id AS earlier_id, order_date AS day FROM orders)
SELECT {projection}
FROM orders o JOIN earlier e ON e.day = o.order_date AND e.earlier_id < o.order_id
"""
    _, result = capture(contract_for(tmp_path, sql, {"order_id": "VARCHAR"}))

    assert result.check.passed, result.check
    assert sidecar(result, "order_id")["o3"]["_prov_orders"] == ["o1", "o3"]


@pytest.mark.parametrize(
    "table", ["ORDERS", '"Orders"', "main.orders", "temp.orders", "temp.main.orders"]
)
def test_names_duckdb_resolves_to_an_input_are_traced(tmp_path: Path, table: str) -> None:
    sql = f"SELECT order_id FROM {table}"
    _, result = capture(contract_for(tmp_path, sql, {"order_id": "VARCHAR"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert sidecar(result, "order_id")["o1"]["_prov_orders"] == ["o1"]


def test_natural_join_of_different_inputs_stays_tuple_level(tmp_path: Path) -> None:
    sql = "SELECT r.refund_id, o.order_date FROM orders o NATURAL JOIN refunds r"
    _, result = capture(contract_for(tmp_path, sql, {"refund_id": "VARCHAR"}))

    assert result.mode == "tuple_level"
    assert result.check.passed, result.check
    assert sidecar(result, "refund_id")["r2"]["_prov_orders"] == ["o1"]


SET_OPERANDS = "SELECT order_id FROM orders UNION ALL SELECT order_id FROM refunds"
BY_DATE = "SELECT order_date, count(*) AS n FROM c GROUP BY order_date"
COUNT_P = "SELECT count(*) AS n FROM p"
PIVOT_FORM = "SELECT * FROM orders PIVOT (sum(gross_amount) FOR currency IN ('USD', 'EUR'))"
PIVOT_STATEMENT = "PIVOT orders ON currency USING sum(gross_amount)"
UNPIVOT_FORM = "SELECT * FROM orders UNPIVOT (amount FOR measure IN (gross_amount, fx_rate))"
UNPIVOT_STATEMENT = "UNPIVOT orders ON gross_amount, fx_rate INTO NAME measure VALUE amount"
# any_value(o) keeps one order's whole row, list column included, under the date's group.
ONE_ORDER_PER_DATE = "y AS (SELECT order_date, any_value(o) AS r FROM orders o GROUP BY order_date)"
FALLBACKS = [
    pytest.param(
        "recursive CTE",
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 3) "
        "SELECT o.order_date, n.i FROM orders o, n",
        id="recursive-cte",
    ),
    pytest.param("UNION", SET_OPERANDS, id="union"),
    pytest.param(
        "UNION",
        f"WITH u AS ({SET_OPERANDS}) SELECT order_id, count(*) AS n FROM u GROUP BY order_id",
        id="union-in-cte",
    ),
    pytest.param("UNION", f"SELECT t.order_id FROM ({SET_OPERANDS}) t", id="union-in-from"),
    pytest.param(
        "UNION",
        "(SELECT order_id FROM orders) UNION (SELECT order_id FROM refunds)",
        id="union-in-parentheses",
    ),
    pytest.param(
        "INTERSECT",
        "SELECT order_id FROM orders INTERSECT SELECT order_id FROM refunds",
        id="intersect",
    ),
    pytest.param(
        "EXCEPT", "SELECT order_id FROM orders EXCEPT SELECT order_id FROM refunds", id="except"
    ),
    pytest.param(
        "PIVOT",
        "SELECT * FROM orders PIVOT (sum(gross_amount) FOR currency IN ('USD', 'EUR'))",
        id="pivot",
    ),
    pytest.param(
        "UNPIVOT",
        "SELECT * FROM orders UNPIVOT (amount FOR measure IN (gross_amount, fx_rate))",
        id="unpivot",
    ),
    pytest.param(
        "window function",
        "SELECT order_id, row_number() OVER (ORDER BY order_id) AS n FROM orders",
        id="window",
    ),
    pytest.param(
        "IN (SELECT ...)",
        "SELECT order_id FROM orders WHERE order_id IN (SELECT order_id FROM refunds)",
        id="in-subquery",
    ),
    pytest.param(
        "scalar subquery",
        "SELECT order_id, (SELECT max(refund_amount) FROM refunds) AS top FROM orders",
        id="scalar-subquery",
    ),
    pytest.param(
        "LATERAL",
        "SELECT o.order_id, l.doubled FROM orders o, "
        "LATERAL (SELECT o.gross_amount * 2 AS doubled) l",
        id="lateral",
    ),
    pytest.param(
        "subquery outside FROM",
        "SELECT order_id FROM orders o "
        "WHERE EXISTS (SELECT 1 FROM refunds r WHERE r.order_id = o.order_id)",
        id="exists-subquery",
    ),
    pytest.param("COLUMNS(...)", "SELECT COLUMNS('order_.*') FROM orders", id="columns"),
    pytest.param("query_table", "SELECT * FROM query_table('orders')", id="table-function"),
    pytest.param(
        "is not a contract input",
        "SELECT table_name FROM information_schema.tables",
        id="table-that-is-not-an-input",
    ),
    pytest.param(
        "NATURAL JOIN",
        "WITH a AS (SELECT order_id, order_date FROM orders), "
        "b AS (SELECT order_id, currency FROM orders) "
        "SELECT a.order_id, b.currency FROM a NATURAL JOIN b",
        id="natural-join-same-input",
    ),
    pytest.param(
        "a star over a USING or NATURAL join",
        "SELECT * FROM orders o JOIN refunds r USING (order_id)",
        id="star-over-using",
    ),
    pytest.param(
        "a star over a column with no name",
        "WITH c AS (SELECT order_id, upper(currency) FROM orders) SELECT * FROM c",
        id="star-over-unnamed-column",
    ),
    *(
        pytest.param(
            name,
            f"SELECT order_date, count(*) AS n FROM orders WHERE {where} GROUP BY order_date",
            id=f"{name}-filter",
        )
        for name, where in [
            ("random", "random() < 0.5 OR order_id = 'o2'"),
            ("uuid", "uuid()::VARCHAR < '8' OR order_id = 'o2'"),
            ("uuid", "gen_random_uuid()::VARCHAR < '8' OR order_id = 'o2'"),
            ("now", "now() > TIMESTAMPTZ '2000-01-01'"),
            ("current_date", "current_date > order_date"),
            ("current_timestamp", "current_timestamp > TIMESTAMPTZ '2000-01-01'"),
            ("ago", "CAST(order_date AS TIMESTAMPTZ) < ago(INTERVAL 1 DAY)"),
            ("current_query", "length(current_query()) > 0"),
        ]
    ),
    *(
        pytest.param(
            f"{kind} JOIN",
            f"SELECT o.order_id FROM orders o {kind} JOIN refunds r ON r.order_id = o.order_id",
            id=f"{kind.lower()}-join",
        )
        for kind in ("SEMI", "ANTI")
    ),
    pytest.param("PIVOT", f"WITH p AS ({PIVOT_FORM}) {COUNT_P}", id="pivot-in-cte"),
    pytest.param("PIVOT", f"SELECT count(*) AS n FROM ({PIVOT_FORM}) p", id="pivot-in-from"),
    pytest.param("UNPIVOT", f"WITH p AS ({UNPIVOT_FORM}) {COUNT_P}", id="unpivot-in-cte"),
    pytest.param("UNPIVOT", f"SELECT count(*) AS n FROM ({UNPIVOT_FORM}) p", id="unpivot-in-from"),
    pytest.param("UNPIVOT", UNPIVOT_STATEMENT, id="unpivot-statement"),
    pytest.param(
        "UNPIVOT", f"WITH p AS ({UNPIVOT_STATEMENT}) {COUNT_P}", id="unpivot-statement-in-cte"
    ),
    pytest.param(
        "UNPIVOT",
        f"SELECT count(*) AS n FROM ({UNPIVOT_STATEMENT}) p",
        id="unpivot-statement-in-from",
    ),
    pytest.param("SUMMARIZE", f"WITH p AS (SUMMARIZE orders) {COUNT_P}", id="summarize-in-cte"),
    pytest.param(
        "SUMMARIZE", "SELECT count(*) AS n FROM (SUMMARIZE orders) p", id="summarize-in-from"
    ),
    pytest.param("DESCRIBE", f"WITH p AS (DESCRIBE orders) {COUNT_P}", id="describe-in-cte"),
    pytest.param(
        "DESCRIBE", "SELECT count(*) AS n FROM (DESCRIBE orders) p", id="describe-in-from"
    ),
    pytest.param(
        "DISTINCT with GROUP BY",
        "SELECT DISTINCT order_date FROM orders GROUP BY order_date, currency",
        id="distinct-group-by",
    ),
    pytest.param(
        "COLUMNS(...)",
        "SELECT COLUMNS('order_id') AS \"_prov_orders\" FROM orders",
        id="columns-with-alias",
    ),
    pytest.param(
        "COLUMNS(...)",
        "SELECT order_date, upper(COLUMNS('currency')) FROM orders",
        id="columns-in-an-expression",
    ),
    pytest.param(
        "COLUMNS(...)",
        "SELECT COLUMNS(lambda c: c LIKE 'order%') FROM orders",
        id="columns-lambda",
    ),
    *(
        pytest.param("a star modifier", f"SELECT {star} FROM orders", id=f"star-{name}")
        for name, star in [
            ("exclude", "* EXCLUDE (currency)"),
            ("replace", "* REPLACE (upper(currency) AS currency)"),
            ("rename", "* RENAME (currency AS cur)"),
            ("like", "* LIKE 'order%'"),
            ("ilike", "* ILIKE 'ORDER%'"),
            ("not-ilike", "* NOT ILIKE 'ORDER%'"),
            ("similar-to", "* SIMILAR TO 'order.*'"),
            ("glob", "* GLOB 'order*'"),
        ]
    ),
    pytest.param(
        "a table or CTE alias used as a value",
        "SELECT order_date, o AS r FROM orders o",
        id="alias-as-value",
    ),
    pytest.param(
        "a table or CTE alias used as a value",
        "SELECT o.order_date, x.r FROM orders o, (SELECT o AS r) x",
        id="outer-alias-as-value",
    ),
    pytest.param(
        "a table or CTE alias used as a value",
        f"WITH {ONE_ORDER_PER_DATE}, c AS (SELECT order_date, r.* FROM y) {BY_DATE}",
        id="alias-as-value-then-struct-star",
    ),
    pytest.param(
        "a table or CTE alias used as a value",
        f"WITH {ONE_ORDER_PER_DATE}, c AS (SELECT order_date, s.* FROM "
        f"(SELECT order_date, struct_insert(r, extra := 1) AS s FROM y) t) {BY_DATE}",
        id="alias-as-value-then-struct-insert",
    ),
    pytest.param(
        "UNNEST",
        f"WITH {ONE_ORDER_PER_DATE}, c AS (SELECT order_date, unnest(r) FROM y) {BY_DATE}",
        id="unnest-of-a-row",
    ),
    pytest.param(
        "UNNEST",
        f"WITH {ONE_ORDER_PER_DATE}, c AS "
        f"(SELECT order_date, unnest(struct_update(r, currency := 'X')) FROM y) {BY_DATE}",
        id="unnest-of-an-updated-row",
    ),
    pytest.param("UNNEST", "SELECT order_id, unnest([1, 2]) AS n FROM orders", id="unnest-list"),
    pytest.param(
        "struct .*",
        "WITH c AS (SELECT order_date, s.* FROM "
        f"(SELECT order_date, struct_pack(a := 1) AS s FROM orders) t) {BY_DATE}",
        id="struct-star",
    ),
    pytest.param(
        "LAMBDA",
        "SELECT order_id, list_transform([1, 2], lambda x: x + 1) AS l FROM orders",
        id="expression-not-on-the-allow-list",
    ),
]


@pytest.mark.parametrize(("construct", "sql"), FALLBACKS)
def test_unsupported_construct_falls_back_to_table_level(construct: str, sql: str) -> None:
    contract = example_contract()
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, ROWS))
        lock_down(conn)
        run_into(conn, sql, OUTPUT_TABLE)
        result = capture_provenance(conn, sql, contract)

    assert result.mode == "table_level_fallback"
    assert result.fallback_reason is not None
    assert construct in result.fallback_reason
    assert result.table is not None
    assert result.table.to_pydict() == {"input": ["orders", "refunds"]}
    assert result.check.passed, result.check


@pytest.mark.parametrize(
    "sql",
    [
        PIVOT_STATEMENT,
        f"WITH p AS ({PIVOT_STATEMENT}) {COUNT_P}",
        f"SELECT count(*) AS n FROM ({PIVOT_STATEMENT}) p",
    ],
)
def test_pivot_statement_falls_back_wherever_it_sits(sql: str) -> None:
    # DuckDB runs a PIVOT statement as several statements, so it is never contract SQL; the
    # rewriter must still not trace through one.
    result = rewrite_for_provenance(sql, example_contract())

    assert isinstance(result, Fallback)
    assert "PIVOT" in result.reason


@pytest.mark.parametrize(
    "sql",
    [
        "WITH v(x) AS (VALUES (1, 2)) SELECT o.order_id, v.x, v.col1 FROM orders o, v",
        "SELECT * FROM (VALUES (1)) v, orders",
    ],
)
def test_values_read_no_input_and_keep_duckdb_column_names(tmp_path: Path, sql: str) -> None:
    _, result = capture(contract_for(tmp_path, sql, {"order_id": "VARCHAR"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert sidecar(result, "order_id")["o1"] == {
        "order_id": "o1",
        "_prov_orders": ["o1"],
        "_prov_refunds": [],
    }


@pytest.mark.parametrize(
    "key",
    [
        # Both have overloads DuckDB marks CONSISTENT_WITHIN_QUERY, for TIMESTAMPTZ.
        "year(order_date)",
        "date_trunc('month', order_date)",
        # A macro that calls error() on bad input, which DuckDB marks VOLATILE.
        "coalesce(assert_true(gross_amount >= 0), 'all')",
    ],
)
def test_functions_with_a_consistent_form_stay_tuple_level(tmp_path: Path, key: str) -> None:
    sql = f"SELECT {key} AS k, count(*) AS n FROM orders GROUP BY ALL"
    _, result = capture(contract_for(tmp_path, sql, {"k": "VARCHAR"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert result.table is not None
    assert result.table.column("_prov_orders").to_pylist() == [["o1", "o2", "o3"]]


def test_nextval_falls_back() -> None:
    # No sequence can exist on a locked connection, so only the rewriter can see this query.
    result = rewrite_for_provenance("SELECT nextval('s') AS id FROM orders", example_contract())

    assert isinstance(result, Fallback)
    assert "nextval" in result.reason


def test_rewrite_leaves_no_star_but_count_star() -> None:
    # DuckDB rejects (s).*, but sqlglot parses it, so the rewriter must not pass it on.
    sql = "SELECT order_date, (s).* FROM (SELECT order_date, {'a': 1} AS s FROM orders) t"

    assert rewrite_for_provenance(sql, example_contract()) == Fallback(
        "row-level provenance does not support struct .*"
    )


def test_exception_while_rewriting_falls_back_with_its_text() -> None:
    contract = example_contract()
    with connect() as conn:
        load_tables(conn, build_tables(contract.spec, ROWS))
        lock_down(conn)
        result = capture_provenance(conn, "SELECT 1 AS a; SELECT 2 AS a", contract)

    assert result.mode == "table_level_fallback"
    assert result.fallback_reason == "ValueError: expected one SQL statement, found 2"
    assert result.check.passed, result.check


BUILT_KEY = "'{\"' || '_pr' || 'ov_orders' || '\": \"VARCHAR[]\"}'"
BUILT_VALUE = "'{\"' || '_pr' || 'ov_orders' || '\": [\"fake\"]}'"
STRUCT_STAR = "struct .*"
FAKE_LISTS = pa.array([["fake"]] * 3)
NAME_PROBES = [
    pytest.param(
        f"WITH c AS (SELECT order_date, ['fake'] AS _PROV_ORDERS FROM orders) {BY_DATE}",
        None,
        None,
        id="upper-case-alias",
    ),
    pytest.param(
        f"WITH c AS (SELECT order_date, ['fake'] AS \"_Prov_orders\" FROM orders) {BY_DATE}",
        None,
        None,
        id="quoted-mixed-case-alias",
    ),
    pytest.param(
        f"WITH c AS (SELECT order_date, ['fake'] AS '_prov_orders' FROM orders) {BY_DATE}",
        None,
        None,
        id="string-alias",
    ),
    pytest.param(
        "WITH c AS (SELECT o.order_date, v._prov_orders FROM orders o, "
        "(VALUES (['fake'])) v(_prov_orders)) " + BY_DATE,
        None,
        None,
        id="values-column-alias",
    ),
    pytest.param(
        "SELECT order_date, ['fake'] AS _prov_orders FROM orders GROUP BY order_date",
        None,
        None,
        id="output-column",
    ),
    pytest.param(
        "SELECT order_date, count(*) AS n FROM orders GROUP BY order_date",
        ("_prov_orders", FAKE_LISTS),
        None,
        id="input-column",
    ),
    pytest.param(
        "SELECT order_date, count(*) AS n FROM orders GROUP BY order_date",
        ("_src_rid", pa.array(["fake"] * 3)),
        None,
        id="input-column-src-rid",
    ),
    pytest.param(
        f"WITH c AS (SELECT * FROM orders) {BY_DATE}",
        ("_prov_orders", FAKE_LISTS),
        None,
        id="input-column-through-a-star",
    ),
    pytest.param(
        f"WITH c AS (SELECT * RENAME (currency AS _prov_orders) FROM orders) {BY_DATE}",
        None,
        "a star modifier",
        id="rename",
    ),
    pytest.param(
        "WITH b AS (SELECT order_date, ['x'] AS _prov_orders FROM orders), "
        f"c AS (SELECT * REPLACE (['fake'] AS _prov_orders) FROM b) {BY_DATE}",
        None,
        "a star modifier",
        id="replace",
    ),
    pytest.param(
        "WITH c AS (SELECT order_date, s.* FROM "
        "(SELECT order_date, {'_prov_orders': ['fake']} AS s FROM orders) t) " + BY_DATE,
        None,
        STRUCT_STAR,
        id="struct-literal-star",
    ),
    pytest.param(
        "WITH c AS (SELECT order_date, s.* FROM "
        "(SELECT order_date, struct_pack(_prov_orders := ['fake']) AS s FROM orders) t) " + BY_DATE,
        None,
        STRUCT_STAR,
        id="struct-pack-star",
    ),
    pytest.param(
        "WITH c AS (SELECT order_date, s.* FROM (SELECT order_date, "
        "CAST(row(['fake']) AS STRUCT(_prov_orders VARCHAR[])) AS s FROM orders) t) " + BY_DATE,
        None,
        STRUCT_STAR,
        id="cast-struct-star",
    ),
    pytest.param(
        "WITH c AS (SELECT order_date, s.* FROM (SELECT order_date, "
        f"json_transform({BUILT_VALUE}, {BUILT_KEY}) AS s FROM orders) t) " + BY_DATE,
        None,
        STRUCT_STAR,
        id="struct-key-built-from-pieces",
    ),
    pytest.param(
        "WITH c AS (SELECT order_date, unnest(s) FROM (SELECT order_date, "
        f"json_transform({BUILT_VALUE}, {BUILT_KEY}) AS s FROM orders) t) " + BY_DATE,
        None,
        "UNNEST",
        id="unnest-struct-built-from-pieces",
    ),
    pytest.param(
        f"WITH c AS (SELECT order_date, meta.* FROM orders) {BY_DATE}",
        ("meta", pa.array([{"_prov_orders": ["fake"]}] * 3)),
        STRUCT_STAR,
        id="input-struct-field",
    ),
]


@pytest.mark.parametrize(("sql", "extra_column", "fallback"), NAME_PROBES)
def test_names_the_sql_or_inputs_choose_cannot_change_the_ids(
    tmp_path: Path, sql: str, extra_column: tuple[str, pa.Array] | None, fallback: str | None
) -> None:
    contract = contract_for(tmp_path, sql, {"order_date": "DATE"})
    tables = build_tables(contract.spec, ROWS)
    if extra_column is not None:
        tables["orders"] = tables["orders"].append_column(*extra_column)
    with connect() as conn:
        load_tables(conn, tables)
        lock_down(conn)
        run_into(conn, sql, OUTPUT_TABLE)
        result = capture_provenance(conn, sql, contract)

    if fallback is not None:
        assert result.mode == "table_level_fallback"
        assert result.fallback_reason is not None
        assert fallback in result.fallback_reason
        return
    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert {k: row["_prov_orders"] for k, row in sidecar(result, "order_date").items()} == {
        OCT_1: ["o1", "o3"],
        OCT_2: ["o2"],
    }


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT order_date, count(*) AS n FROM (SELECT * FROM orders) GROUP BY order_date",
        "SELECT order_date, count(*) AS n FROM (SELECT order_date FROM orders), (SELECT 1 AS one) "
        "GROUP BY order_date",
    ],
)
def test_unaliased_subqueries_in_from_are_traced(tmp_path: Path, sql: str) -> None:
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.mode == "tuple_level", result.fallback_reason
    assert result.check.passed, result.check
    assert sidecar(result, "order_date")[OCT_1]["_prov_orders"] == ["o1", "o3"]


def test_list_column_the_rewrite_did_not_make_fails_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provenance, "_run_token", lambda: "feedface")
    sql = (
        "SELECT order_date, count(*) AS n, ['fake'] AS _prov_orders_feedface "
        "FROM orders GROUP BY order_date"
    )
    _, result = capture(contract_for(tmp_path, sql, {"order_date": "DATE"}))

    assert result.table is None
    assert not result.check.passed
    assert result.check.error is not None
    assert "_prov_orders_feedface" in result.check.error


def test_grain_column_named_like_a_list_column_fails_the_check(tmp_path: Path) -> None:
    sql = "SELECT order_id AS _prov_orders FROM orders"
    _, result = capture(contract_for(tmp_path, sql, {"_prov_orders": "VARCHAR"}))

    assert result.table is None
    assert not result.check.passed
    assert result.check.error is not None
