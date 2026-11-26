import platform
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Literal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from verielt.contracts import LoadedContract, load_contract
from verielt.errors import ContractError, VerieltError
from verielt.evidence import (
    Artifacts,
    EvidencePayload,
    ExecutionEnv,
    FailedRun,
    InputArtifact,
    OutputArtifact,
    Product,
    ProvenanceArtifact,
)
from verielt.results import CheckResult, FuzzResult, FuzzSummary, StaticCheckResult
from verielt.runtime.attestation import load_private_key, sign_payload
from verielt.runtime.engine import connect, fetch_arrow, load_tables, lock_down, run_into
from verielt.runtime.hashing import compute_table_digest, read_parquet, table_digest
from verielt.runtime.layout import new_staging_dir, product_dir, promote, run_artifacts
from verielt.runtime.provenance import ProvenanceMode, ProvenanceResult, capture_provenance
from verielt.static_analysis import check_sql
from verielt.static_analysis.lineage import sql_fingerprints
from verielt.verification import check_inputs, evaluate_invariants, fuzz
from verielt.verification.invariants import OUTPUT_TABLE, invariant_checks

RunStatus = Literal["published", "blocked_static", "blocked_fuzz", "audit_failed"]
AuditStage = Literal["input_checks", "transformation", "invariants", "provenance"]
FailedStage = AuditStage | Literal["exception"]

FAILED_EVIDENCE = "failed_evidence.json"
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass(frozen=True)
class RunResult:
    status: RunStatus
    static: StaticCheckResult
    fuzz: FuzzResult | None = None
    run_id: str | None = None
    run_dir: Path | None = None
    staging_dir: Path | None = None
    input_checks: list[CheckResult] = field(default_factory=list)
    invariants: list[CheckResult] = field(default_factory=list)
    provenance_mode: ProvenanceMode | None = None
    evidence_path: Path | None = None
    stage: FailedStage | None = None
    error: str | None = None


@dataclass(frozen=True)
class AuditOutcome:
    stage: AuditStage | None
    input_checks: list[CheckResult]
    # The contract's invariants, the three output checks, then the provenance check.
    invariants: list[CheckResult] = field(default_factory=list)
    output: OutputArtifact | None = None
    provenance: ProvenanceResult | None = None
    sidecar: ProvenanceArtifact | None = None


def run_pipeline(
    contract_path: Path,
    publish_dir: Path,
    private_key_path: Path,
    *,
    sql_path: Path | None = None,
    run_fuzzer: bool = True,
    fuzz_cases: int = 50,
    seed: int = 42,
    now: datetime | None = None,
) -> RunResult:
    loaded = load_contract(contract_path, sql_override=sql_path)
    private_key = load_private_key(private_key_path)
    timestamp = _utc_timestamp(now)
    static = check_sql(loaded.spec, loaded.sql_text)
    if not static.passed:
        return RunResult("blocked_static", static)
    fuzz_result = fuzz(loaded, loaded.sql_text, fuzz_cases, seed) if run_fuzzer else None
    if fuzz_result is not None and not fuzz_result.passed:
        return RunResult("blocked_fuzz", static, fuzz_result)

    product = loaded.spec.metadata.name
    target = product_dir(Path(publish_dir), product)
    run_id, staging = new_staging_dir(target)
    tables, inputs = read_inputs(loaded)
    outcome = audit(loaded, tables, staging)
    if outcome.stage is not None:
        failed = FailedRun(
            schema_version="verielt-failed-run/v1",
            run_id=run_id,
            timestamp_utc=timestamp,
            product=_product(loaded),
            stage=outcome.stage,
            input_checks=outcome.input_checks,
            runtime_invariants=outcome.invariants,
            error=None,
        )
        return _audit_failed(static, fuzz_result, staging, failed, outcome.provenance)
    if outcome.output is None or outcome.provenance is None or outcome.sidecar is None:
        raise RuntimeError("a passed audit has fingerprinted the output and the sidecar")
    payload = EvidencePayload(
        run_id=run_id,
        timestamp_utc=timestamp,
        product=_product(loaded),
        artifacts=_artifacts(loaded, inputs, outcome.output, outcome.sidecar),
        static_checks=static,
        fuzz_checks=_fuzz_summary(fuzz_result),
        input_checks=outcome.input_checks,
        runtime_invariants=outcome.invariants,
        execution_env=_execution_env(),
        proofs=[],
    )
    evidence_path = run_artifacts(staging, product).evidence
    evidence_path.write_text(
        sign_payload(payload, private_key).model_dump_json(indent=2), encoding="utf-8"
    )
    run_dir = promote(target, run_id)
    return RunResult(
        "published",
        static,
        fuzz_result,
        run_id=run_id,
        run_dir=run_dir,
        input_checks=outcome.input_checks,
        invariants=outcome.invariants,
        provenance_mode=outcome.provenance.mode,
        evidence_path=run_artifacts(run_dir, product).evidence,
    )


def _audit_failed(
    static: StaticCheckResult,
    fuzz_result: FuzzResult | None,
    staging: Path,
    failed: FailedRun,
    provenance: ProvenanceResult | None,
) -> RunResult:
    path = staging / FAILED_EVIDENCE
    path.write_text(failed.model_dump_json(indent=2), encoding="utf-8")
    return RunResult(
        "audit_failed",
        static,
        fuzz_result,
        run_id=failed.run_id,
        staging_dir=staging,
        input_checks=failed.input_checks,
        invariants=failed.runtime_invariants,
        provenance_mode=None if provenance is None else provenance.mode,
        evidence_path=path,
        stage=failed.stage,
        error=failed.error,
    )


def read_inputs(loaded: LoadedContract) -> tuple[dict[str, pa.Table], dict[str, InputArtifact]]:
    """Reads each input once, so the table fingerprinted is the table the SQL queries."""
    tables = {name: read_parquet(loaded.input_path(name)) for name in loaded.spec.inputs}
    inputs = {}
    for name, table in tables.items():
        row_count, digest = table_digest(table)
        inputs[name] = InputArtifact(row_count=row_count, logical_digest_sha256=digest)
    return tables, inputs


def audit(
    loaded: LoadedContract, input_tables: Mapping[str, pa.Table], out_dir: Path
) -> AuditOutcome:
    paths = run_artifacts(out_dir, loaded.spec.metadata.name)
    with connect() as conn:
        lock_down(conn)
        load_tables(conn, input_tables)
        input_checks = check_inputs(conn, loaded)
        if not _all_passed(input_checks):
            return AuditOutcome("input_checks", input_checks)
        try:
            run_into(conn, loaded.sql_text, OUTPUT_TABLE)
        except (duckdb.Error, ContractError) as exc:
            error = f"transformation SQL failed: {exc}"
            failed = [check.fail(error) for check in invariant_checks(loaded)]
            return AuditOutcome("transformation", input_checks, failed)
        row_count, digest = _write(fetch_arrow(conn, OUTPUT_TABLE), paths.data)
        output = OutputArtifact(
            path=paths.data.name, row_count=row_count, logical_digest_sha256=digest
        )
        invariants = evaluate_invariants(conn, loaded)
        provenance = capture_provenance(conn, loaded.sql_text, loaded)
    if provenance.table is None:
        raise NotImplementedError("recording a failed provenance check")
    sidecar = ProvenanceArtifact(
        mode=provenance.mode,
        path=paths.provenance.name,
        logical_digest_sha256=_write(provenance.table, paths.provenance)[1],
        fallback_reason=provenance.fallback_reason,
    )
    stage: AuditStage | None = None if _all_passed(invariants) else "invariants"
    if stage is None and not provenance.check.passed:
        raise NotImplementedError("recording a failed provenance check")
    return AuditOutcome(
        stage, input_checks, [*invariants, provenance.check], output, provenance, sidecar
    )


def _all_passed(checks: list[CheckResult]) -> bool:
    return all(check.passed for check in checks)


def _write(table: pa.Table, path: Path) -> tuple[int, str]:
    pq.write_table(table, path)
    # The fingerprint describes the file a consumer reads, not the table in memory.
    return compute_table_digest(path)


def _artifacts(
    loaded: LoadedContract,
    inputs: dict[str, InputArtifact],
    output: OutputArtifact,
    sidecar: ProvenanceArtifact,
) -> Artifacts:
    sql_raw, sql_canonical = sql_fingerprints(loaded.sql_bytes)
    return Artifacts(
        contract_sha256=loaded.fingerprint,
        sql_raw_sha256=sql_raw,
        sql_ast_canonical_sha256=sql_canonical,
        inputs=inputs,
        output=output,
        provenance=sidecar,
    )


def _product(loaded: LoadedContract) -> Product:
    return Product(name=loaded.spec.metadata.name, version=loaded.spec.metadata.version)


def _fuzz_summary(result: FuzzResult | None) -> FuzzSummary | None:
    if result is None:
        return None
    return FuzzSummary.model_validate(result.model_dump(exclude={"witness"}))


def _execution_env() -> ExecutionEnv:
    return ExecutionEnv(
        verielt_version=version("verielt"),
        duckdb_version=duckdb.__version__,
        sqlglot_version=version("sqlglot"),
        python_version=platform.python_version(),
        threads=1,
        git_commit=None,
        git_dirty=None,
    )


def _utc_timestamp(now: datetime | None) -> str:
    moment = datetime.now(UTC) if now is None else now
    if moment.utcoffset() is None:
        raise VerieltError(f"now must carry a time zone, got {moment.isoformat()}")
    return moment.astimezone(UTC).strftime(_UTC_FORMAT)
