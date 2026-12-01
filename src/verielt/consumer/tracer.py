from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from verielt.consumer.rows import python_rows
from verielt.contracts import LoadedContract, load_contract
from verielt.errors import MalformedEvidence, TraceError, VerieltError
from verielt.evidence import EvidenceBundle, load_evidence
from verielt.runtime.engine import (
    column_types,
    connect,
    load_tables,
    lock_down,
    quote_identifier,
)
from verielt.runtime.hashing import read_parquet, table_digest
from verielt.runtime.layout import RUNS, is_run_id, product_dir, resolve_current, run_artifacts
from verielt.runtime.provenance import SOURCE_ALIAS, prov_column, source_row_id
from verielt.static_analysis.lineage import DIALECT


@dataclass(frozen=True)
class TraceResult:
    output_row: dict[str, Any]
    source_ids: dict[str, list[str]]
    # The next three are empty when no contract is given.
    raw_rows: dict[str, list[dict[str, Any]]]
    # How many raw rows match, which can be more than raw_rows holds.
    raw_totals: dict[str, int]
    changed_inputs: list[str]


def trace_output_row(
    published_dir: Path,
    product_name: str,
    grain_filter: Mapping[str, str],
    raw_input_paths: Mapping[str, Path] | None = None,
    run_id: str | None = None,
    max_raw_rows: int = 100,
    contract_path: Path | None = None,
) -> TraceResult:
    """Finds the source rows behind one published output row.

    Raw rows need the contract, which declares each input's grain. Each raw file defaults to
    the contract's path for that input.

    The trace is not authenticated: it checks that the output and the sidecar match the
    evidence, but checks no signature. Run verify_dataset first on data you do not trust.
    """
    if raw_input_paths and contract_path is None:
        raise TraceError(
            "raw rows need the contract, which declares each input's grain; pass contract_path "
            "(--contract on the command line)"
        )
    folder = product_dir(Path(published_dir), product_name)
    paths = run_artifacts(_run_dir(folder, run_id), product_name)
    try:
        bundle, _ = load_evidence(paths.evidence)
    except MalformedEvidence as exc:
        raise TraceError(str(exc)) from exc
    contract = None if contract_path is None else _run_contract(Path(contract_path), bundle)
    provenance = bundle.payload.artifacts.provenance
    if provenance.mode == "table_level_fallback":
        raise TraceError(f"the run has no row-level provenance: {provenance.fallback_reason}")
    inputs = bundle.payload.artifacts.inputs
    if contract is not None:
        _require(inputs, contract.spec.inputs, "the evidence has no input", "the contract declares")
    output = _read_published(paths.data, bundle.payload.artifacts.output.logical_digest_sha256)
    sidecar = _read_published(paths.provenance, provenance.logical_digest_sha256)
    row, source_ids = _find_row(output, sidecar, list(inputs), grain_filter)
    output_row = _python_rows(row, paths.data)[0]
    if contract is None:
        return TraceResult(output_row, source_ids, {}, {}, [])
    raw_paths = _raw_paths(contract, raw_input_paths or {})
    raw_rows: dict[str, list[dict[str, Any]]] = {}
    raw_totals: dict[str, int] = {}
    changed: list[str] = []
    for name, path in raw_paths.items():
        table = _read(path)
        if _changed(path, table, inputs[name].logical_digest_sha256):
            changed.append(name)
        grain = contract.spec.inputs[name].grain or []
        try:
            rows, raw_totals[name] = _raw_rows(table, grain, source_ids[name], max_raw_rows)
        except duckdb.Error as exc:
            raise TraceError(f"{path}: cannot find the rows of input {name}: {exc}") from exc
        raw_rows[name] = _python_rows(rows, path)
    return TraceResult(output_row, source_ids, raw_rows, raw_totals, changed)


def _run_dir(folder: Path, run_id: str | None) -> Path:
    if run_id is None:
        return resolve_current(folder)
    run_dir = folder / RUNS / run_id
    if not is_run_id(run_id) or not run_dir.is_dir():
        raise TraceError(f"{folder}: {run_id!r} is not a published run")
    return run_dir


def _run_contract(path: Path, bundle: EvidenceBundle) -> LoadedContract:
    contract = load_contract(path)
    signed = bundle.payload.artifacts.contract_sha256
    if contract.fingerprint != signed:
        raise TraceError(
            f"{path}: not the run's contract; its fingerprint is {contract.fingerprint}; "
            f"the evidence names {signed}"
        )
    return contract


def _read(path: Path) -> pa.Table:
    try:
        return read_parquet(path)
    except VerieltError as exc:
        raise TraceError(str(exc)) from exc


def _find_row(
    output: pa.Table,
    sidecar: pa.Table,
    inputs: Sequence[str],
    grain_filter: Mapping[str, str],
) -> tuple[pa.Table, dict[str, list[str]]]:
    """The output row, as a one-row table, and the source IDs the sidecar lists for it."""
    lists = {name: prov_column(name) for name in inputs}
    _require(
        sidecar.column_names,
        lists.values(),
        "the provenance sidecar has no column",
        "the evidence names",
    )
    grain = [column for column in sidecar.column_names if column not in lists.values()]
    _require(output.column_names, grain, "the output has no column", "the sidecar gives as grain")
    if set(grain_filter) != set(grain):
        raise TraceError(
            f"the filter must name each output grain column ({', '.join(grain)}) and no other; "
            f"it names {', '.join(grain_filter) or 'none'}"
        )
    with connect() as conn:
        lock_down(conn)
        load_tables(conn, {"output": output, "sidecar": sidecar})
        types = column_types(conn, "output")
        for column in grain:
            _require_exact_value(conn, column, types[column], grain_filter[column])
        where = " AND ".join(
            f"{quote_identifier(column)} = CAST(? AS {types[column]})" for column in grain
        )
        values = [grain_filter[column] for column in grain]
        rows = [
            conn.sql(f"SELECT * FROM {table} WHERE {where}", params=values).to_arrow_table()
            for table in ("output", "sidecar")
        ]
    row, traced = rows
    wanted = ", ".join(f"{column}={grain_filter[column]}" for column in grain)
    if not row.num_rows:
        raise TraceError(f"no output row has {wanted}")
    if not traced.num_rows:
        raise TraceError(f"the provenance sidecar has no row with {wanted}")
    return row, {name: traced.column(column)[0].as_py() for name, column in lists.items()}


def _require(present: Collection[str], wanted: Iterable[str], lacks: str, why: str) -> None:
    """Raises when the evidence and the files do not fit together, which verify would reject."""
    missing = [name for name in wanted if name not in present]
    if missing:
        raise TraceError(f"{lacks} {', '.join(missing)}, which {why}; run `verielt verify`")


def _python_rows(table: pa.Table, source: Path) -> list[dict[str, Any]]:
    try:
        return python_rows(table)
    except VerieltError as exc:
        raise TraceError(f"{source}: {exc}") from exc


def _require_exact_value(
    conn: duckdb.DuckDBPyConnection, column: str, kind: str, value: str
) -> None:
    # DuckDB rounds '1.5' to a whole number and drops the time from a date, so a loose cast
    # would find a row the user did not ask for.
    try:
        rows = conn.execute(f"SELECT CAST(CAST(? AS {kind}) AS VARCHAR)", [value]).fetchall()
    except duckdb.Error as exc:
        raise TraceError(f"{column} ({kind}): {value!r} cannot be cast to {kind}") from exc
    if rows[0][0] != value:
        raise TraceError(
            f"{column} ({kind}): {value!r} becomes {rows[0][0]!r}; give the value exactly"
        )


def _raw_paths(contract: LoadedContract, overrides: Mapping[str, Path]) -> dict[str, Path]:
    unknown = sorted(set(overrides) - set(contract.spec.inputs))
    if unknown:
        raise TraceError(
            f"no input named {', '.join(map(repr, unknown))}; "
            f"the contract's inputs are {', '.join(map(repr, contract.spec.inputs))}"
        )
    return {
        name: Path(overrides[name]) if name in overrides else contract.input_path(name)
        for name in contract.spec.inputs
    }


def _read_published(path: Path, signed: str) -> pa.Table:
    table = _read(path)
    if _changed(path, table, signed):
        raise TraceError(
            f"{path}: its fingerprint differs from the run's evidence; run `verielt verify`"
        )
    return table


def _changed(path: Path, table: pa.Table, signed: str) -> bool:
    try:
        _, digest = table_digest(table)
    except VerieltError as exc:
        raise TraceError(f"{path}: {exc}") from exc
    return digest != signed


def _raw_rows(
    table: pa.Table, grain: Sequence[str], ids: Sequence[str], limit: int
) -> tuple[pa.Table, int]:
    """The raw rows with these source IDs, in ID order, at most limit of them, and the count."""
    row_id = source_row_id(SOURCE_ALIAS, grain).sql(dialect=DIALECT)
    matched = f"FROM raw AS {SOURCE_ALIAS} WHERE {row_id} IN (SELECT id FROM wanted)"
    with connect() as conn:
        lock_down(conn)
        load_tables(conn, {"raw": table, "wanted": pa.table({"id": pa.array(ids, pa.string())})})
        total = conn.execute(f"SELECT COUNT(*) {matched}").fetchall()[0][0]
        rows = conn.sql(
            f"SELECT {SOURCE_ALIAS}.* {matched} ORDER BY {row_id} LIMIT ?", params=[limit]
        ).to_arrow_table()
    return rows, total
