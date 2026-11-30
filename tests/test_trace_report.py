import math
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from conftest import PRODUCT, PublishedProduct

from verielt import run_pipeline, trace_output_row
from verielt.contracts import load_contract
from verielt.errors import TraceError, VerieltError
from verielt.evidence import load_evidence
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.wap_runner import RunResult

DAY = {"order_date": "2026-10-01"}
# make_data spreads 1,000 orders over 30 days in turn, so the first day holds every 30th one.
ORDER_IDS = [f"o{index + 1:04d}" for index in range(0, 1000, 30)]
REFUND_IDS = ["r001", "r002", "r021", "r027", "r028"]


def edit_parquet(path: Path, edit: Callable[[pa.Table], pa.Table]) -> None:
    pq.write_table(edit(pq.read_table(path)), path)


def raise_first_amount(table: pa.Table) -> pa.Table:
    amounts = table.column("gross_amount").to_pylist()
    amounts[0] += 1.0
    index = table.schema.get_field_index("gross_amount")
    return table.set_column(index, "gross_amount", pa.array(amounts, pa.float64()))


def one_day(table: pa.Table) -> pa.Table:
    index = table.schema.get_field_index("order_date")
    dates = pa.array([date(2026, 10, 1)] * table.num_rows, pa.date32())
    return table.set_column(index, "order_date", dates)


def publish(example_dir: Path, publish_dir: Path, keys: KeyInfo, **options: Any) -> RunResult:
    result = run_pipeline(
        example_dir / "contract.yaml", publish_dir, keys.private_path, run_fuzzer=False, **options
    )
    assert result.status == "published", result
    return result


def trace(product: PublishedProduct, where: dict[str, str] = DAY, **options: Any) -> Any:
    return trace_output_row(product.publish_dir, PRODUCT, where, **options)


def test_trace_lists_the_source_ids_behind_a_date(published: PublishedProduct) -> None:
    result = trace(published)

    # A string grain value matches the DATE column.
    assert result.output_row["order_date"] == date(2026, 10, 1)
    assert result.source_ids == {"orders": ORDER_IDS, "refunds": REFUND_IDS}
    assert (result.raw_rows, result.raw_totals, result.changed_inputs) == ({}, {}, [])


def test_the_contract_gives_raw_rows_that_sum_to_the_published_values(
    published: PublishedProduct,
) -> None:
    result = trace(published, contract_path=published.contract_path)

    orders, refunds = result.raw_rows["orders"], result.raw_rows["refunds"]
    assert [row["order_id"] for row in orders] == ORDER_IDS
    assert [row["refund_id"] for row in refunds] == REFUND_IDS
    gross = math.fsum(row["gross_amount"] * row["fx_rate"] for row in orders)
    refunded = math.fsum(row["refund_amount"] for row in refunds)
    assert gross == pytest.approx(result.output_row["gross_revenue"], abs=1e-9, rel=0)
    assert refunded == pytest.approx(result.output_row["total_refunds"], abs=1e-9, rel=0)
    assert result.raw_totals == {"orders": len(ORDER_IDS), "refunds": len(REFUND_IDS)}
    assert result.changed_inputs == []


def test_raw_rows_stop_at_100_and_the_total_counts_them_all(
    example_dir: Path, tmp_path: Path, keys: KeyInfo
) -> None:
    edit_parquet(example_dir / "data" / "raw" / "orders.parquet", one_day)
    publish(example_dir, tmp_path / "publish", keys)

    result = trace_output_row(
        tmp_path / "publish", PRODUCT, DAY, contract_path=example_dir / "contract.yaml"
    )

    assert [row["order_id"] for row in result.raw_rows["orders"]] == [
        f"o{number:04d}" for number in range(1, 101)
    ]
    assert result.raw_totals["orders"] == 1000
    assert len(result.source_ids["orders"]) == 1000


def test_max_raw_rows_sets_the_cap(published: PublishedProduct) -> None:
    result = trace(published, contract_path=published.contract_path, max_raw_rows=2)

    assert [row["order_id"] for row in result.raw_rows["orders"]] == ORDER_IDS[:2]
    assert result.raw_totals["orders"] == len(ORDER_IDS)


def test_a_raw_file_changed_after_the_run_is_flagged_and_still_shown(
    published_copy: PublishedProduct,
) -> None:
    edit_parquet(published_copy.example_dir / "data" / "raw" / "orders.parquet", raise_first_amount)

    result = trace(published_copy, contract_path=published_copy.contract_path)

    assert result.changed_inputs == ["orders"]
    assert [row["order_id"] for row in result.raw_rows["orders"]] == ORDER_IDS


def test_raw_input_paths_override_the_contract_path_of_one_input(
    published: PublishedProduct, tmp_path: Path
) -> None:
    orders = pq.read_table(published.example_dir / "data" / "raw" / "orders.parquet")
    other = tmp_path / "other_orders.parquet"
    pq.write_table(orders.filter(pc.not_equal(orders["order_id"], "o0001")), other)

    result = trace(
        published, contract_path=published.contract_path, raw_input_paths={"orders": other}
    )

    assert result.changed_inputs == ["orders"]
    assert result.raw_totals == {"orders": len(ORDER_IDS) - 1, "refunds": len(REFUND_IDS)}


def test_run_id_selects_an_earlier_run(example_dir: Path, tmp_path: Path, keys: KeyInfo) -> None:
    publish_dir = tmp_path / "publish"
    first = publish(example_dir, publish_dir, keys)
    edit_parquet(example_dir / "data" / "raw" / "orders.parquet", raise_first_amount)
    publish(example_dir, publish_dir, keys)

    live = trace_output_row(publish_dir, PRODUCT, DAY)
    earlier = trace_output_row(publish_dir, PRODUCT, DAY, run_id=first.run_id)

    # o0001 is a USD, EUR or BRL order, so one more unit of it adds its rate.
    added = live.output_row["gross_revenue"] - earlier.output_row["gross_revenue"]
    assert added > 0.1


@pytest.mark.parametrize(
    ("where", "message"),
    [
        pytest.param({}, "order_date", id="missing grain column"),
        pytest.param(DAY | {"gross_revenue": "1"}, "gross_revenue", id="not a grain column"),
        pytest.param({"order_date": "yesterday-ish"}, "yesterday-ish", id="value cannot be cast"),
        pytest.param({"order_date": "2027-01-01"}, "no output row", id="no matching row"),
    ],
)
def test_a_bad_grain_filter_raises(
    published: PublishedProduct, where: dict[str, str], message: str
) -> None:
    with pytest.raises(TraceError, match=message):
        trace(published, where)


NUMBERS_CONTRACT = """
apiVersion: "verielt/v1"
kind: "DataProductContract"
metadata: { name: totals, version: "1.0.0", owner: tests, description: Totals by number. }
inputs:
  items:
    path: ./items.parquet
    grain: [item_id]
    columns:
      item_id: { type: BIGINT, nullable: false }
      number: { type: BIGINT, nullable: false }
transformation: { dialect: duckdb, sql_path: ./totals.sql }
output:
  grain: [number]
  columns:
    number: { type: BIGINT, nullable: false }
    items: { type: BIGINT, nullable: false }
invariants: []
"""


def test_a_whole_number_grain_takes_only_the_exact_value(tmp_path: Path, keys: KeyInfo) -> None:
    (tmp_path / "contract.yaml").write_text(NUMBERS_CONTRACT, encoding="utf-8")
    (tmp_path / "totals.sql").write_text(
        "SELECT number, COUNT(*) AS items FROM items GROUP BY number", encoding="utf-8"
    )
    pq.write_table(
        pa.table({"item_id": [1, 2, 3], "number": [1, 2, 2]}), tmp_path / "items.parquet"
    )
    publish(tmp_path, tmp_path / "publish", keys)

    exact = trace_output_row(tmp_path / "publish", "totals", {"number": "2"})
    assert exact.source_ids == {"items": ["2", "3"]}

    # DuckDB casts '1.5' to 2, which would answer for a row nobody asked about.
    with pytest.raises(TraceError, match=r"number \(BIGINT\): '1\.5' becomes '2'"):
        trace_output_row(tmp_path / "publish", "totals", {"number": "1.5"})


def publish_numbers(
    root: Path, keys: KeyInfo, sql: str, seen: pa.Array, contract: str = NUMBERS_CONTRACT
) -> Path:
    """Publishes the numbers product with one more input column, which the contract omits."""
    (root / "contract.yaml").write_text(contract, encoding="utf-8")
    (root / "totals.sql").write_text(sql, encoding="utf-8")
    items = pa.table({"item_id": [1, 2], "number": [1, 1], "seen": seen})
    pq.write_table(items, root / "items.parquet")
    publish(root, root / "publish", keys)
    return root / "publish"


def test_nanosecond_timestamps_come_back_as_text(tmp_path: Path, keys: KeyInfo) -> None:
    publish_dir = publish_numbers(
        tmp_path,
        keys,
        "SELECT number, COUNT(*) AS items, MIN(seen) AS first_seen FROM items GROUP BY number",
        pa.array([1, 1000], pa.timestamp("ns")),
        NUMBERS_CONTRACT.replace(
            "invariants:", "    first_seen: { type: TIMESTAMP_NS, nullable: false }\ninvariants:"
        ),
    )

    result = trace_output_row(
        publish_dir, "totals", {"number": "1"}, contract_path=tmp_path / "contract.yaml"
    )

    assert result.output_row["first_seen"] == "1970-01-01 00:00:00.000000001"
    assert [row["seen"] for row in result.raw_rows["items"]] == [
        "1970-01-01 00:00:00.000000001",
        "1970-01-01 00:00:00.000001000",
    ]


def test_a_raw_value_python_cannot_hold_raises(tmp_path: Path, keys: KeyInfo) -> None:
    publish_dir = publish_numbers(
        tmp_path,
        keys,
        "SELECT number, COUNT(*) AS items FROM items GROUP BY number",
        pa.array([[1], [1]], pa.list_(pa.timestamp("ns"))),
    )

    with pytest.raises(TraceError, match="items.parquet"):
        trace_output_row(
            publish_dir, "totals", {"number": "1"}, contract_path=tmp_path / "contract.yaml"
        )


def test_a_date_grain_refuses_a_value_with_a_time(published: PublishedProduct) -> None:
    message = r"order_date \(DATE\): '2026-10-01 13:00:00' becomes '2026-10-01'"

    with pytest.raises(TraceError, match=message):
        trace(published, {"order_date": "2026-10-01 13:00:00"})


def test_a_run_with_table_level_provenance_raises(
    example_dir: Path, tmp_path: Path, keys: KeyInfo
) -> None:
    model = example_dir / "models" / "mart_daily_revenue.sql"
    sql = tmp_path / "fallback.sql"
    sql.write_text(
        model.read_text(encoding="utf-8").replace(
            "GROUP BY o.order_date",
            "WHERE o.order_id IN (SELECT order_id FROM orders)\nGROUP BY o.order_date",
        ),
        encoding="utf-8",
    )
    result = publish(example_dir, tmp_path / "publish", keys, sql_path=sql)
    assert result.provenance_mode == "table_level_fallback"

    with pytest.raises(TraceError, match=r"IN \(SELECT \.\.\.\)"):
        trace_output_row(tmp_path / "publish", PRODUCT, DAY)


def test_a_contract_other_than_the_runs_raises(published_copy: PublishedProduct) -> None:
    contract = published_copy.contract_path
    text = contract.read_text(encoding="utf-8")
    contract.write_text(text.replace('"1.1.0"', '"1.2.0"'), encoding="utf-8")

    with pytest.raises(TraceError) as raised:
        trace(published_copy, contract_path=contract)

    signed, _ = load_evidence(published_copy.artifacts.evidence)
    assert load_contract(contract).fingerprint in str(raised.value)
    assert signed.payload.artifacts.contract_sha256 in str(raised.value)


def test_raw_input_paths_without_the_contract_raise(published: PublishedProduct) -> None:
    orders = published.example_dir / "data" / "raw" / "orders.parquet"

    with pytest.raises(TraceError, match="contract"):
        trace(published, raw_input_paths={"orders": orders})


def test_a_raw_input_the_contract_lacks_raises(published: PublishedProduct) -> None:
    orders = published.example_dir / "data" / "raw" / "orders.parquet"

    with pytest.raises(TraceError, match="payments"):
        trace(
            published, contract_path=published.contract_path, raw_input_paths={"payments": orders}
        )


@pytest.mark.parametrize("content", [None, b"not parquet"], ids=["missing", "unreadable"])
def test_a_raw_file_that_cannot_be_read_raises(
    published_copy: PublishedProduct, content: bytes | None
) -> None:
    refunds = published_copy.example_dir / "data" / "raw" / "refunds.parquet"
    refunds.unlink() if content is None else refunds.write_bytes(content)

    with pytest.raises(TraceError, match="refunds.parquet"):
        trace(published_copy, contract_path=published_copy.contract_path)


def test_a_raw_file_without_a_grain_column_raises(published_copy: PublishedProduct) -> None:
    edit_parquet(
        published_copy.example_dir / "data" / "raw" / "refunds.parquet",
        lambda table: table.drop_columns(["refund_id"]),
    )

    with pytest.raises(TraceError, match="refund_id"):
        trace(published_copy, contract_path=published_copy.contract_path)


@pytest.mark.parametrize("artifact", ["evidence", "provenance", "data"])
def test_a_run_folder_without_one_of_its_files_raises(
    published_copy: PublishedProduct, artifact: str
) -> None:
    path: Path = getattr(published_copy.artifacts, artifact)
    path.unlink()

    with pytest.raises(TraceError, match=path.name):
        trace(published_copy)


def drop_first_order_id(table: pa.Table) -> pa.Table:
    index = table.schema.get_field_index("_prov_orders")
    ids = table.column(index).to_pylist()
    ids[0] = ids[0][1:]
    return table.set_column(
        index, table.schema.field(index), pa.array(ids, table.schema.types[index])
    )


def add_to_first_revenue(table: pa.Table) -> pa.Table:
    index = table.schema.get_field_index("gross_revenue")
    values = table.column(index).to_pylist()
    values[0] += 1.0
    return table.set_column(index, "gross_revenue", pa.array(values, pa.float64()))


@pytest.mark.parametrize(
    ("artifact", "edit"),
    [("provenance", drop_first_order_id), ("data", add_to_first_revenue)],
    ids=["sidecar", "output"],
)
def test_a_published_file_edited_after_the_run_raises(
    published_copy: PublishedProduct, artifact: str, edit: Callable[[pa.Table], pa.Table]
) -> None:
    path: Path = getattr(published_copy.artifacts, artifact)
    edit_parquet(path, edit)

    with pytest.raises(TraceError, match="verielt verify") as raised:
        trace(published_copy)

    assert path.name in str(raised.value)


@pytest.mark.parametrize("run_id", ["00000000-0000-4000-8000-000000000000", "..", "a/b"])
def test_a_run_id_that_names_no_run_raises(published: PublishedProduct, run_id: str) -> None:
    with pytest.raises(TraceError, match="run"):
        trace(published, run_id=run_id)


def test_a_bad_product_name_raises(published: PublishedProduct) -> None:
    with pytest.raises(VerieltError, match="product name"):
        trace_output_row(published.publish_dir, "../escape", DAY)
