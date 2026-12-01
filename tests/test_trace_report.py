import hashlib
import html
import importlib
import json
import math
import re
import shlex
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from conftest import FIXED_NOW, PRODUCT, PublishedProduct, resign_evidence

from verielt import render_card, run_pipeline, trace_output_row, write_policy
from verielt.consumer.verifier import ReasonCode, VerificationReport
from verielt.contracts import load_contract
from verielt.errors import TraceError, VerieltError
from verielt.evidence import load_evidence
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.hashing import compute_table_digest
from verielt.runtime.wap_runner import RunResult

tracer_module = importlib.import_module("verielt.consumer.tracer")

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


def edit_evidence(product: PublishedProduct, edit: Callable[[dict[str, Any]], None]) -> None:
    """Edits the evidence payload without signing it again, which trace does not check."""
    path = product.artifacts.evidence
    document = json.loads(path.read_text(encoding="utf-8"))
    edit(document["payload"]["artifacts"])
    path.write_text(json.dumps(document), encoding="utf-8")


def add_ghost_input(artifacts: dict[str, Any]) -> None:
    artifacts["inputs"]["ghost"] = artifacts["inputs"]["orders"]


def drop_refunds_input(artifacts: dict[str, Any]) -> None:
    del artifacts["inputs"]["refunds"]


@pytest.mark.parametrize(
    ("edit", "where", "missing"),
    [
        pytest.param(add_ghost_input, DAY, "_prov_ghost", id="sidecar lacks an input"),
        # The sidecar's _prov_refunds then looks like a grain column, which the output lacks.
        pytest.param(
            drop_refunds_input,
            {**DAY, "_prov_refunds": "x"},
            "_prov_refunds",
            id="output lacks a grain column",
        ),
    ],
)
def test_evidence_that_does_not_fit_the_published_files_raises(
    published_copy: PublishedProduct,
    edit: Callable[[dict[str, Any]], None],
    where: dict[str, str],
    missing: str,
) -> None:
    edit_evidence(published_copy, edit)

    with pytest.raises(TraceError, match="verielt verify") as raised:
        trace(published_copy, where)

    assert missing in str(raised.value)


def test_a_contract_input_the_evidence_lacks_raises(published_copy: PublishedProduct) -> None:
    sidecar = published_copy.artifacts.provenance
    edit_parquet(sidecar, lambda table: table.drop_columns(["_prov_refunds"]))
    digest = compute_table_digest(sidecar)[1]

    def drop_refunds(artifacts: dict[str, Any]) -> None:
        drop_refunds_input(artifacts)
        artifacts["provenance"]["logical_digest_sha256"] = digest

    edit_evidence(published_copy, drop_refunds)

    with pytest.raises(TraceError, match="verielt verify") as raised:
        trace(published_copy, contract_path=published_copy.contract_path)

    assert "refunds" in str(raised.value)


@pytest.mark.parametrize("run_id", ["00000000-0000-4000-8000-000000000000", "..", "a/b"])
def test_a_run_id_that_names_no_run_raises(published: PublishedProduct, run_id: str) -> None:
    with pytest.raises(TraceError, match="run"):
        trace(published, run_id=run_id)


def test_trace_loads_data_only_into_locked_down_connections(
    published: PublishedProduct, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_load_tables = tracer_module.load_tables
    settings: list[Any] = []

    def load_tables(conn: duckdb.DuckDBPyConnection, tables: dict[str, pa.Table]) -> None:
        query = (
            "SELECT current_setting('enable_external_access'), "
            "current_setting('lock_configuration')"
        )
        settings.append(conn.execute(query).fetchall())
        real_load_tables(conn, tables)

    monkeypatch.setattr(tracer_module, "load_tables", load_tables)

    trace(published, contract_path=published.contract_path)

    # One connection finds the output row, then one for each input's raw rows.
    assert settings == [[(False, True)]] * 3


def test_a_bad_product_name_raises(published: PublishedProduct) -> None:
    with pytest.raises(VerieltError, match="product name"):
        trace_output_row(published.publish_dir, "../escape", DAY)


SUMMARY_LINE = (
    "This page is a summary of signed evidence. It is not proof on its own, "
    "since anyone can edit an HTML file."
)


@pytest.fixture
def policy(tmp_path: Path, published: PublishedProduct) -> Path:
    return write_policy(
        PRODUCT,
        published.contract_path,
        published.keys.public_path,
        tmp_path / "consumer" / "policy.yaml",
    )


def card(
    product: PublishedProduct, policy: Path, out: Path, now: datetime | None = FIXED_NOW
) -> tuple[VerificationReport, str]:
    report = render_card(product.product_dir, policy, out, now=now)
    return report, out.read_text(encoding="utf-8")


def resign(product: PublishedProduct, mutate: Callable[[dict[str, Any]], None]) -> None:
    resign_evidence(product.artifacts.evidence, mutate, product.keys.private_path)


def text_of(markup: str) -> str:
    """The words a reader sees, on one line."""
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", markup)).split())


def table_rows(page: str) -> list[list[str]]:
    return [
        [text_of(cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)
    ]


def row_for(page: str, first_cell: str) -> list[str]:
    [row] = [row for row in table_rows(page) if row and row[0] == first_cell]
    return row


def verify_command(page: str) -> list[str]:
    [command] = re.findall(r"<code class=\"command\">(.*?)</code>", page, re.S)
    return shlex.split(html.unescape(command))


def test_the_card_shows_each_invariant_with_its_values(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    report, page = card(published, policy, tmp_path / "out" / "card.html")

    assert report.verified
    assert 'class="badge verified"' in page
    assert report.evidence is not None
    invariants = report.evidence.payload.runtime_invariants
    for check in invariants:
        assert check.description is not None
        row = row_for(page, check.description)
        assert row[-1] == "passed"
    money, gross, reference = (
        row_for(page, str(check.description))[1:] for check in invariants[:3]
    )
    first = invariants[0]
    assert money == [str(first.lhs), str(first.rhs), str(first.delta), "0.01", "passed"]
    # A check without two sides shows what it observed and what it expected.
    assert gross == ["observed 0", "expected 0", "\u2014", "\u2014", "passed"]
    assert reference == ["observed 0", "expected 0", "\u2014", "0.01", "passed"]


def test_the_card_says_what_was_checked_and_how_to_check_it_again(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    report, page = card(published, policy, tmp_path / "card.html")

    assert report.evidence is not None
    payload = report.evidence.payload
    text = text_of(page)
    assert SUMMARY_LINE in text
    assert verify_command(page) == [
        "verielt",
        "verify",
        str(published.product_dir),
        "--policy",
        str(policy),
    ]
    assert f"{PRODUCT} 1.1.0" in text
    assert "Checked at 2026-10-31T12:00:00Z (UTC)" in text
    assert published.key_id in text
    assert hashlib.sha256(published.artifacts.evidence.read_bytes()).hexdigest() in text
    for name, rows in (("orders", "1000"), ("refunds", "50")):
        digest = payload.artifacts.inputs[name].logical_digest_sha256
        assert row_for(page, name) == [name, rows, digest]
    assert row_for(page, "gross_non_negative") == ["gross_non_negative", "passed"]
    assert row_for(page, "orders has one row per (order_id)")[-1] == "passed"
    assert "Static checks: passed" in text
    fuzz = payload.fuzz_checks
    assert fuzz is not None
    assert (
        f"Fuzz checks: passed. {fuzz.checked} of {fuzz.num_cases} cases checked, "
        f"{fuzz.examples_run} examples run, {fuzz.discarded} discarded, "
        f"{fuzz.shrink_runs} of {fuzz.max_shrink_runs} shrink runs, seed {fuzz.seed}"
    ) in text
    assert "Git commit" not in text
    for banned in ("<script", "http://", "https://"):
        assert banned not in page


def test_the_card_gives_the_evidence_file_that_was_passed(
    published_copy: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    paths = published_copy.artifacts
    evidence = tmp_path / "signed evidence.json"
    paths.evidence.rename(evidence)
    out = tmp_path / "card.html"
    out.write_text("an earlier card", encoding="utf-8")

    report = render_card(paths.data, policy, out, evidence_path=evidence, now=FIXED_NOW)

    assert report.verified
    page = out.read_text(encoding="utf-8")
    assert verify_command(page)[2:] == [
        str(paths.data),
        "--policy",
        str(policy),
        "--evidence",
        str(evidence),
    ]
    assert hashlib.sha256(evidence.read_bytes()).hexdigest() in page


def test_a_tampered_dataset_gets_the_unverified_badge_and_its_reason_codes(
    published_copy: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    edit_parquet(published_copy.artifacts.data, add_to_first_revenue)

    report, page = card(published_copy, policy, tmp_path / "card.html")

    assert not report.verified
    assert 'class="badge unverified"' in page
    assert 'class="badge verified"' not in page
    assert row_for(page, ReasonCode.OUTPUT_DIGEST_MISMATCH)[1] == "output_digest"


def sign_with_another_key(product: PublishedProduct, other_keys: KeyInfo) -> None:
    resign_evidence(product.artifacts.evidence, lambda payload: None, other_keys.private_path)


def edit_without_signing(product: PublishedProduct, other_keys: KeyInfo) -> None:
    edit_evidence(product, lambda artifacts: artifacts["inputs"]["orders"].update(row_count=1))


@pytest.mark.parametrize(
    ("break_trust", "code"),
    [
        pytest.param(sign_with_another_key, ReasonCode.UNTRUSTED_KEY, id="untrusted key"),
        pytest.param(edit_without_signing, ReasonCode.SIGNATURE_INVALID, id="bad signature"),
    ],
)
def test_evidence_nobody_trusted_signed_shows_its_results_as_claims(
    published_copy: PublishedProduct,
    policy: Path,
    other_keys: KeyInfo,
    tmp_path: Path,
    break_trust: Callable[[PublishedProduct, KeyInfo], None],
    code: ReasonCode,
) -> None:
    break_trust(published_copy, other_keys)
    key_id = load_evidence(published_copy.artifacts.evidence)[0].signature.key_id

    report, page = card(published_copy, policy, tmp_path / "card.html")

    assert not report.verified
    assert row_for(page, code)[0] == code
    text = text_of(page)
    assert "signed evidence" not in text
    assert "Nobody the policy trusts signed the evidence below" in text
    assert f"Signing key ID: {key_id} (not trusted)" in text
    assert report.evidence is not None
    for check in report.evidence.payload.runtime_invariants:
        assert row_for(page, str(check.description))[-1] == "claimed to pass"
    assert row_for(page, "gross_non_negative") == ["gross_non_negative", "claimed to pass"]
    assert "Static checks: claimed to pass" in text
    assert "Fuzz checks: claimed to pass." in text
    assert "passed" not in text


def test_the_badge_prints_as_black_text_in_a_black_border(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    """Browsers drop background colours when printing, which would leave white text on white."""
    _, page = card(published, policy, tmp_path / "card.html")

    [rule] = re.findall(r"@media print\s*{\s*\.badge\s*{([^}]*)}\s*}", page)
    declarations = dict(
        (name.strip(), value.strip())
        for name, value in (part.split(":") for part in rule.split(";") if part.strip())
    )
    assert declarations == {"color": "#000", "background": "none", "border": "2px solid #000"}


def test_without_readable_evidence_the_card_shows_only_the_failures(
    published_copy: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    published_copy.artifacts.evidence.write_text("not json", encoding="utf-8")

    report, page = card(published_copy, policy, tmp_path / "card.html")

    assert report.evidence is None
    assert 'class="badge unverified"' in page
    assert row_for(page, ReasonCode.MALFORMED_EVIDENCE)[1] == "evidence"
    assert page.count("<table") == 1
    assert "verielt verify" not in page
    assert SUMMARY_LINE not in text_of(page)


def test_html_in_a_description_is_escaped(
    published_copy: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    hostile = '<img src=x onerror="alert(1)">'

    def describe(payload: dict[str, Any]) -> None:
        payload["runtime_invariants"][0]["description"] = hostile

    resign(published_copy, describe)

    _, page = card(published_copy, policy, tmp_path / "card.html")

    assert "<img" not in page
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;" in page


def test_the_card_shows_what_the_evidence_records_beyond_a_clean_run(
    published_copy: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    def record(payload: dict[str, Any]) -> None:
        payload["fuzz_checks"] = None
        payload["static_checks"]["violations"] = [
            {"rule_id": "SEM009", "severity": "WARNING", "message": "look", "sql_snippet": None}
        ]
        payload["execution_env"] |= {"git_commit": "abc1234", "git_dirty": True}
        payload["runtime_invariants"][0] |= {"passed": False, "error": "division by zero"}
        # A lone surrogate is valid JSON and cannot be written as UTF-8.
        payload["runtime_invariants"][1]["description"] = "broken \ud800 text"

    resign(published_copy, record)

    report, page = card(published_copy, policy, tmp_path / "card.html")

    assert not report.verified
    text = text_of(page)
    assert "Fuzz checks: not run" in text
    assert "SEM009 (WARNING): look" in text
    assert "Git commit: abc1234 Uncommitted changes: yes" in text
    [money] = [row for row in table_rows(page) if row and row[0].startswith("Net revenue")]
    assert money[-1] == "failed: division by zero"
    assert "broken ? text" in text


def test_the_card_shows_the_current_time_in_utc_by_default(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    before = datetime.now(UTC).replace(microsecond=0)

    _, page = card(published, policy, tmp_path / "card.html", now=None)

    [shown] = re.findall(r"Checked at (\S+Z) \(UTC\)", text_of(page))
    assert before <= datetime.fromisoformat(shown) <= datetime.now(UTC)


def test_a_time_in_another_zone_is_shown_in_utc(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    later = FIXED_NOW.astimezone(timezone(timedelta(hours=-3)))

    _, page = card(published, policy, tmp_path / "card.html", now=later)

    assert "Checked at 2026-10-31T12:00:00Z (UTC)" in text_of(page)


def test_a_naive_time_raises_and_writes_no_card(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    out = tmp_path / "card.html"

    with pytest.raises(VerieltError, match="time zone"):
        render_card(published.product_dir, policy, out, now=datetime(2026, 10, 31, 12))

    assert not out.exists()


def test_an_output_path_that_cannot_be_written_raises(
    published: PublishedProduct, policy: Path, tmp_path: Path
) -> None:
    with pytest.raises(VerieltError, match="cannot write"):
        render_card(published.product_dir, policy, tmp_path, now=FIXED_NOW)
