import hashlib
import math
import struct
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from verielt.errors import VerieltError

CellEncoder = Callable[[pa.Array], list[bytes | None]]

_NULL = b"\x00"
_VALUE = b"\x01"
_EPOCH = datetime(1970, 1, 1)
_FRACTION_DIGITS = {"s": 0, "ms": 3, "us": 6, "ns": 9}


def read_parquet(path: Path) -> pa.Table:
    try:
        return pq.read_table(path, use_threads=False, use_pandas_metadata=False)
    except (OSError, pa.ArrowException) as exc:
        raise VerieltError(f"{path}: cannot read Parquet file: {exc}") from exc


def compute_table_digest(path: Path) -> tuple[int, str]:
    return table_digest(read_parquet(path))


def table_digest(table: pa.Table) -> tuple[int, str]:
    columns = sorted(zip(table.column_names, table.columns, strict=True), key=lambda c: c[0])
    header = _count(len(columns))
    cells = []
    for name, column in columns:
        folded = fold_type(column.type)
        header += _text(name) + _text(type_name(folded))
        try:
            cells.append(_cells(column.cast(folded).combine_chunks()))
        except (VerieltError, ValueError, OverflowError) as exc:
            raise VerieltError(f"column {name!r}: cannot fingerprint: {exc}") from exc
    rows = zip(*cells, strict=True)
    row_hashes = sorted(hashlib.sha256(b"".join(map(_frame, row))).digest() for row in rows)
    return table.num_rows, hashlib.sha256(header + b"".join(row_hashes)).hexdigest()


def fold_type(arrow_type: pa.DataType) -> pa.DataType:
    if pa.types.is_dictionary(arrow_type):
        return fold_type(arrow_type.value_type)
    if arrow_type.id in _LIST_IDS:
        return pa.list_(fold_type(arrow_type.value_type))
    # Parquet stores a decimal's precision and scale, not its Arrow width.
    if pa.types.is_decimal(arrow_type) and arrow_type.precision <= _DECIMAL128_PRECISION:
        return pa.decimal128(arrow_type.precision, arrow_type.scale)
    return _FOLDED.get(arrow_type.id, arrow_type)


def type_name(folded: pa.DataType) -> str:
    if pa.types.is_list(folded):
        return f"list<{type_name(folded.value_type)}>"
    return str(folded)


def _count(n: int) -> bytes:
    return n.to_bytes(8, "big")


def _text(text: str) -> bytes:
    data = text.encode("utf-8")
    return _count(len(data)) + data


def _frame(value: bytes | None) -> bytes:
    if value is None:
        return _NULL
    return _VALUE + _count(len(value)) + value


def _cells(array: pa.Array) -> list[bytes | None]:
    encoder = _ENCODERS.get(array.type.id)
    if encoder is None:
        raise VerieltError(f"unsupported type {array.type}")
    return encoder(array)


def _each(encode: Callable[[Any], bytes]) -> CellEncoder:
    def cells(array: pa.Array) -> list[bytes | None]:
        return [None if value is None else encode(value) for value in array.to_pylist()]

    return cells


def _integer_text(value: int) -> bytes:
    return str(value).encode("ascii")


def _decimal_text(value: Decimal) -> bytes:
    return format(value, "f").encode("ascii")


def _float(pack_format: str, nan: str) -> CellEncoder:
    nan_bytes = bytes.fromhex(nan)

    def encode(value: float) -> bytes:
        if math.isnan(value):
            return nan_bytes
        return struct.pack(pack_format, abs(value) if value == 0.0 else value)

    return _each(encode)


def _date_text(value: date) -> bytes:
    return value.isoformat().encode("ascii")


def _timestamp_cells(array: pa.Array) -> list[bytes | None]:
    digits = _FRACTION_DIGITS[array.type.unit]
    suffix = "Z" if array.type.tz else ""

    def encode(ticks: int) -> bytes:
        seconds, fraction = divmod(ticks, 10**digits)
        text = (_EPOCH + timedelta(seconds=seconds)).isoformat()
        if digits:
            text += f".{fraction:0{digits}d}"
        return (text + suffix).encode("ascii")

    return _each(encode)(array.cast(pa.int64()))


def _list_cells(array: pa.Array) -> list[bytes | None]:
    elements = iter(_cells(array.flatten()))
    return [
        None
        if length is None
        else _count(length) + b"".join(_frame(next(elements)) for _ in range(length))
        for length in array.value_lengths().to_pylist()
    ]


# Both tables are keyed by Arrow type id, which every decimal, timestamp or
# list type shares whatever its parameters.
_FOLDED = {
    **{t.id: pa.string() for t in (pa.large_string(), pa.string_view())},
    **{t.id: pa.binary() for t in (pa.large_binary(), pa.binary_view(), pa.binary(1))},
}
_LIST_IDS = {t.id for t in (pa.list_(pa.null()), pa.large_list(pa.null()), pa.list_(pa.null(), 1))}

_INTEGERS = (
    *(pa.int8(), pa.int16(), pa.int32(), pa.int64()),
    *(pa.uint8(), pa.uint16(), pa.uint32(), pa.uint64()),
)
_DECIMALS = (pa.decimal32(1), pa.decimal64(1), pa.decimal128(1), pa.decimal256(1))
_DECIMAL128_PRECISION = 38

_ENCODERS: dict[int, CellEncoder] = {
    **{t.id: _each(_integer_text) for t in _INTEGERS},
    **{t.id: _each(_decimal_text) for t in _DECIMALS},
    pa.float32().id: _float(">f", "7fc00000"),
    pa.float64().id: _float(">d", "7ff8000000000000"),
    pa.string().id: _each(lambda value: value.encode("utf-8")),
    pa.binary().id: _each(bytes),
    pa.bool_().id: _each(lambda value: b"true" if value else b"false"),
    pa.date32().id: _each(_date_text),
    pa.date64().id: _each(_date_text),
    pa.timestamp("s").id: _timestamp_cells,
    pa.list_(pa.null()).id: _list_cells,
}
