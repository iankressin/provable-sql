import hashlib
import re
import struct
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from verielt.errors import VerieltError
from verielt.runtime import compute_table_digest
from verielt.runtime.hashing import read_parquet, table_digest

OLD_NULL_MARKER = "\x00NULL\x00"
NOON_UTC_US = 1_793_448_000_000_000
BASE = pa.table(
    {
        "id": pa.array([1, 2, 3], pa.int64()),
        "name": pa.array(["ab", "c", None], pa.string()),
        "amount": pa.array([1.5, 0.25, 2.0], pa.float64()),
    }
)


def golden_table() -> pa.Table:
    return pa.table(
        {
            "id": pa.array([1, 2, 3], pa.int64()),
            "name": pa.array(["ab", "c", None], pa.string()),
            "amount": pa.array([Decimal("10.500"), Decimal("-0.250"), None], pa.decimal128(18, 3)),
            "rate": pa.array([1.5, -0.0, float("nan")], pa.float64()),
            "day": pa.array([date(2026, 10, 31), None, date(1969, 12, 31)], pa.date32()),
            "at": pa.array([NOON_UTC_US, -1, None], pa.timestamp("us", tz="UTC")),
            "tags": pa.array([["x", None], [], None], pa.list_(pa.string())),
            "ok": pa.array([True, False, None], pa.bool_()),
        }
    )


GOLDEN_DIGEST = "f5c2bf82541de9a40e40715b72e83a86875b87b734a29f30657da4d3273d029f"


def ipc_bytes(table: pa.Table) -> bytes:
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema) as writer:
        writer.write_table(table)
    data: bytes = sink.getvalue().to_pybytes()
    return data


def one_column(array: pa.Array) -> pa.Table:
    return pa.table({"x": array})


def floats(bits: Sequence[int], arrow_type: pa.DataType) -> pa.Array:
    pack = "<" + ("I" if arrow_type == pa.float32() else "Q") * len(bits)
    return pa.Array.from_buffers(
        arrow_type, len(bits), [None, pa.py_buffer(struct.pack(pack, *bits))]
    )


def with_name(index: int, value: str | None) -> pa.Table:
    names = BASE.column("name").to_pylist()
    names[index] = value
    return BASE.set_column(1, "name", pa.array(names, pa.string()))


SAME = [
    pytest.param(BASE, BASE.take([2, 0, 1]), id="shuffled rows"),
    pytest.param(BASE, BASE.select(["amount", "name", "id"]), id="reordered columns"),
    pytest.param(
        one_column(pa.array([0.0], pa.float64())),
        one_column(pa.array([-0.0], pa.float64())),
        id="-0.0 versus 0.0, double",
    ),
    pytest.param(
        one_column(pa.array([0.0], pa.float32())),
        one_column(pa.array([-0.0], pa.float32())),
        id="-0.0 versus 0.0, float",
    ),
    pytest.param(
        one_column(floats([0x7FF8000000000000], pa.float64())),
        one_column(floats([0xFFF0000000000001], pa.float64())),
        id="NaN bit patterns, double",
    ),
    pytest.param(
        one_column(floats([0x7FC00000], pa.float32())),
        one_column(floats([0xFF800001], pa.float32())),
        id="NaN bit patterns, float",
    ),
    pytest.param(
        one_column(pa.array(["ab", None], pa.string())),
        one_column(pa.array(["ab", None], pa.large_string())),
        id="string versus large_string",
    ),
    pytest.param(
        one_column(pa.array(["ab", None], pa.string())),
        one_column(pa.array(["ab", None], pa.string()).dictionary_encode()),
        id="string versus dictionary",
    ),
    pytest.param(
        one_column(pa.array([[1, None]], pa.list_(pa.int32()))),
        one_column(pa.array([[1, None]], pa.large_list(pa.field("element", pa.int32())))),
        id="list versus large_list with another field name",
    ),
]

DIFFERENT = [
    pytest.param(
        BASE, BASE.set_column(2, "amount", pa.array([1.5001, 0.25, 2.0])), id="change of 0.0001"
    ),
    pytest.param(BASE, with_name(2, ""), id="NULL becomes an empty string"),
    pytest.param(BASE, with_name(0, None), id="value becomes NULL"),
    pytest.param(
        pa.table({"x": ["ab"], "y": ["c"]}),
        pa.table({"x": ["a"], "y": ["bc"]}),
        id="('ab', 'c') versus ('a', 'bc')",
    ),
    pytest.param(
        pa.table({"x": ["a\x01"], "y": ["b"]}),
        pa.table({"x": ["a"], "y": ["\x01b"]}),
        id="values holding the tag byte",
    ),
    pytest.param(
        one_column(pa.array([OLD_NULL_MARKER], pa.string())),
        one_column(pa.array([None], pa.string())),
        id="old NULL marker versus NULL",
    ),
    pytest.param(pa.concat_tables([BASE, BASE.slice(0, 1)]), BASE, id="removed duplicate row"),
]


@pytest.mark.parametrize(("left", "right"), SAME)
def test_same_fingerprint(left: pa.Table, right: pa.Table) -> None:
    assert ipc_bytes(left) != ipc_bytes(right)
    assert table_digest(left) == table_digest(right)


@pytest.mark.parametrize(("left", "right"), DIFFERENT)
def test_different_fingerprint(left: pa.Table, right: pa.Table) -> None:
    assert table_digest(left)[1] != table_digest(right)[1]


def test_same_fingerprint_for_files_written_by_duckdb_and_pyarrow(tmp_path: Path) -> None:
    duck_path = tmp_path / "duckdb.parquet"
    arrow_path = tmp_path / "pyarrow.parquet"
    with duckdb.connect() as conn:
        conn.execute("SET TimeZone = 'UTC'")
        conn.execute(
            f"""
            COPY (
                SELECT * FROM (VALUES
                    (1, 10.500::DECIMAL(18, 3), 0.1::DOUBLE, 'ab', DATE '2026-10-31',
                     TIMESTAMP '2026-10-31 12:00:00.123456',
                     TIMESTAMPTZ '2026-10-31 12:00:00+00', true, ['x', NULL]),
                    (2, NULL, -0.0::DOUBLE, NULL, NULL, NULL, NULL, false, []),
                    (2, NULL, -0.0::DOUBLE, NULL, NULL, NULL, NULL, false, []),
                    (3, -0.250, 'NaN'::DOUBLE, chr(0) || 'NULL' || chr(0), DATE '1969-12-31',
                     TIMESTAMP '1969-12-31 23:59:59.999999',
                     TIMESTAMPTZ '1969-12-31 23:59:59.999999+00', NULL, NULL)
                ) AS t(id, amount, rate, name, day, seen_at, paid_at, ok, tags)
            ) TO '{duck_path}' (FORMAT parquet)
            """
        )
    names = pa.array(["ab", None, None, OLD_NULL_MARKER]).dictionary_encode()
    pq.write_table(
        pa.table(
            {
                "tags": pa.array([["x", None], [], [], None], pa.list_(pa.large_string())),
                "id": pa.array([1, 2, 2, 3], pa.int32()),
                "amount": pa.array(
                    [Decimal("10.500"), None, None, Decimal("-0.250")], pa.decimal128(18, 3)
                ),
                "rate": pa.array([0.1, 0.0, 0.0, float("nan")], pa.float64()),
                "name": names,
                "day": pa.array([date(2026, 10, 31), None, None, date(1969, 12, 31)]),
                "seen_at": pa.array([NOON_UTC_US + 123_456, None, None, -1], pa.timestamp("us")),
                "paid_at": pa.array([NOON_UTC_US, None, None, -1], pa.timestamp("us", tz="UTC")),
                "ok": pa.array([True, False, False, None]),
            }
        ),
        arrow_path,
    )

    assert read_parquet(duck_path).schema != read_parquet(arrow_path).schema
    assert compute_table_digest(duck_path) == compute_table_digest(arrow_path)


def count(n: int) -> bytes:
    return n.to_bytes(8, "big")


def length(data: bytes) -> bytes:
    return count(len(data)) + data


def expected_digest(columns: list[tuple[str, str]], rows: list[list[bytes | None]]) -> str:
    """Layer 3b and #26 written out by hand; columns and rows must already be in order."""
    header = count(len(columns)) + b"".join(
        length(name.encode()) + length(type_text.encode()) for name, type_text in columns
    )
    row_hashes = sorted(
        hashlib.sha256(
            b"".join(b"\x00" if c is None else b"\x01" + length(c) for c in row)
        ).digest()
        for row in rows
    )
    return hashlib.sha256(header + b"".join(row_hashes)).hexdigest()


CELLS = [
    (pa.array([-7], pa.int32()), "int32", b"-7"),
    (pa.array([2**64 - 1], pa.uint64()), "uint64", b"18446744073709551615"),
    (pa.array([Decimal("1E-7")], pa.decimal128(18, 7)), "decimal128(18, 7)", b"0.0000001"),
    (pa.array([1.5], pa.float32()), "float", bytes.fromhex("3fc00000")),
    (pa.array([1.5], pa.float64()), "double", bytes.fromhex("3ff8000000000000")),
    (pa.array([float("nan")], pa.float32()), "float", bytes.fromhex("7fc00000")),
    (pa.array([float("nan")], pa.float64()), "double", bytes.fromhex("7ff8000000000000")),
    (pa.array([-0.0], pa.float64()), "double", bytes(8)),
    (pa.array([False]), "bool", b"false"),
    (pa.array(["é"], pa.string_view()), "string", "é".encode()),
    (pa.array([b"\x00\x01"], pa.large_binary()), "binary", b"\x00\x01"),
    (pa.array([b"\x00\x01"], pa.binary(2)), "binary", b"\x00\x01"),
    (pa.array([None], pa.int64()), "int64", None),
    (pa.array([date(2026, 10, 31)], pa.date32()), "date32[day]", b"2026-10-31"),
    (pa.array([0], pa.date64()), "date64[ms]", b"1970-01-01"),
    (pa.array([NOON_UTC_US // 10**6], pa.timestamp("s")), "timestamp[s]", b"2026-10-31T12:00:00"),
    (
        pa.array([NOON_UTC_US // 1000 + 7], pa.timestamp("ms", tz="UTC")),
        "timestamp[ms, tz=UTC]",
        b"2026-10-31T12:00:00.007Z",
    ),
    (
        pa.array([NOON_UTC_US], pa.timestamp("us", tz="America/New_York")),
        "timestamp[us, tz=America/New_York]",
        b"2026-10-31T12:00:00.000000Z",
    ),
    (pa.array([-1], pa.timestamp("ns")), "timestamp[ns]", b"1969-12-31T23:59:59.999999999"),
    (
        pa.array([[1, None]], pa.list_(pa.int64())),
        "list<int64>",
        count(2) + b"\x01" + length(b"1") + b"\x00",
    ),
    (
        pa.array([[["a"]]], pa.large_list(pa.list_(pa.large_string()))),
        "list<list<string>>",
        count(1) + b"\x01" + length(count(1) + b"\x01" + length(b"a")),
    ),
    (pa.array([[]], pa.list_(pa.int64())), "list<int64>", count(0)),
]


@pytest.mark.parametrize(
    ("array", "type_text", "cell"),
    CELLS,
    ids=[f"{array.type} as {cell!r}" for array, _, cell in CELLS],
)
def test_cell_encoding_matches_the_design(
    array: pa.Array, type_text: str, cell: bytes | None
) -> None:
    assert table_digest(one_column(array)) == (1, expected_digest([("x", type_text)], [[cell]]))


def test_header_and_rows_follow_the_design_order() -> None:
    table = pa.table({"b": pa.array(["z", "y", "y"]), "a": pa.array([1, None, None], pa.int8())})

    expected = expected_digest(
        [("a", "int8"), ("b", "string")],
        [[b"1", b"z"], [None, b"y"], [None, b"y"]],
    )

    assert table_digest(table) == (3, expected)


def test_fingerprint_format_is_stable(tmp_path: Path) -> None:
    path = tmp_path / "golden.parquet"
    pq.write_table(golden_table(), path)

    assert compute_table_digest(path) == (3, GOLDEN_DIGEST)


@pytest.mark.parametrize(
    ("array", "message"),
    [
        (pa.array([1], pa.time64("us")), "unsupported type time64[us]"),
        (pa.array([[1]], pa.list_(pa.duration("s"))), "unsupported type duration"),
        (pa.array([2_932_897], pa.date32()), "out of range"),
    ],
    ids=["time", "duration", "date past 9999"],
)
def test_unfingerprintable_column_raises(array: pa.Array, message: str) -> None:
    with pytest.raises(
        VerieltError, match=f"column 'x': cannot fingerprint: .*{re.escape(message)}"
    ):
        table_digest(one_column(array))


def test_unreadable_file_raises(tmp_path: Path) -> None:
    not_parquet = tmp_path / "x.parquet"
    not_parquet.write_text("not parquet", encoding="utf-8")
    for path in (not_parquet, tmp_path / "missing.parquet"):
        with pytest.raises(VerieltError, match="cannot read Parquet file"):
            compute_table_digest(path)
