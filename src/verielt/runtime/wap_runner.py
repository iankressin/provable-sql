import os
import platform
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Literal

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from verielt.contracts import LoadedContract, ReferenceEquivalenceSpec, load_contract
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
from verielt.runtime.hashing import read_parquet, table_digest
from verielt.runtime.layout import (
    ArtifactPaths,
    new_staging_dir,
    product_dir,
    promote,
    run_artifacts,
)
from verielt.runtime.provenance import ProvenanceMode, ProvenanceResult, capture_provenance
from verielt.static_analysis import check_sql
from verielt.static_analysis.lineage import sql_fingerprints
from verielt.verification import check_inputs, evaluate_invariants, fuzz
from verielt.verification.invariants import OUTPUT_TABLE, invariant_checks

RunStatus = Literal["published", "blocked_static", "blocked_fuzz", "audit_failed"]
AuditStage = Literal["input_checks", "transformation", "invariants", "provenance"]
FailedStage = AuditStage | Literal["exception"]

FAILED_EVIDENCE = "failed_evidence.json"
GIT_TIMEOUT_SECONDS = 5.0
# The SQL's folder may hold a .git that someone else made, such as one in an extracted archive,
# and its config can name commands. So git_state runs only commands that read objects, never
# status, and every call turns off the fsmonitor and any transport a lazy fetch could start.
_SAFE_GIT = ("--no-lazy-fetch", "-c", "core.fsmonitor=false")
_SAFE_GIT_ENV = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "none",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}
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

    name = loaded.spec.metadata.name
    try:
        target = product_dir(Path(publish_dir), name)
        run_id, staging = new_staging_dir(target)
    except OSError as exc:
        folder = Path(publish_dir) / name
        raise VerieltError(f"{folder}: cannot create the staging folder: {exc}") from exc
    run = _StagedRun(loaded, Path(contract_path), static, fuzz_result, run_id, staging, timestamp)
    try:
        tables, inputs = read_inputs(loaded)
        outcome = audit(loaded, tables, staging)
        if outcome.stage is None:
            run.sign(outcome, inputs, private_key)
    except Exception as exc:  # fail closed: a crash after staging starts is a failed audit
        return run.failed("exception", error=f"{type(exc).__name__}: {exc}")
    if outcome.stage is not None:
        return run.failed(outcome.stage, outcome=outcome)
    return run.published(promote(target, run_id), outcome)


@dataclass(frozen=True)
class _StagedRun:
    loaded: LoadedContract
    contract_path: Path
    static: StaticCheckResult
    fuzz: FuzzResult | None
    run_id: str
    staging: Path
    timestamp: str

    @property
    def product(self) -> Product:
        metadata = self.loaded.spec.metadata
        return Product(name=metadata.name, version=metadata.version)

    def sign(
        self,
        outcome: AuditOutcome,
        inputs: dict[str, InputArtifact],
        private_key: Ed25519PrivateKey,
    ) -> None:
        if outcome.output is None or outcome.sidecar is None:
            raise RuntimeError("a passed audit has fingerprinted the output and the sidecar")
        sql_raw, sql_canonical = sql_fingerprints(self.loaded.sql_bytes)
        payload = EvidencePayload(
            run_id=self.run_id,
            timestamp_utc=self.timestamp,
            product=self.product,
            artifacts=Artifacts(
                contract_sha256=self.loaded.fingerprint,
                sql_raw_sha256=sql_raw,
                sql_ast_canonical_sha256=sql_canonical,
                inputs=inputs,
                output=outcome.output,
                provenance=outcome.sidecar,
            ),
            static_checks=self.static,
            fuzz_checks=_fuzz_summary(self.fuzz),
            input_checks=outcome.input_checks,
            runtime_invariants=outcome.invariants,
            execution_env=_execution_env(*git_state(self.loaded, self.contract_path)),
            proofs=[],
        )
        bundle = sign_payload(payload, private_key)
        self._paths(self.staging).evidence.write_text(
            bundle.model_dump_json(indent=2), encoding="utf-8"
        )

    def failed(
        self, stage: FailedStage, *, outcome: AuditOutcome | None = None, error: str | None = None
    ) -> RunResult:
        record = FailedRun(
            schema_version="verielt-failed-run/v1",
            run_id=self.run_id,
            timestamp_utc=self.timestamp,
            product=self.product,
            stage=stage,
            input_checks=[] if outcome is None else outcome.input_checks,
            runtime_invariants=[] if outcome is None else outcome.invariants,
            error=error,
        )
        path = self.staging / FAILED_EVIDENCE
        path.write_text(record.model_dump_json(indent=2), encoding="utf-8")
        provenance = None if outcome is None else outcome.provenance
        return RunResult(
            "audit_failed",
            self.static,
            self.fuzz,
            run_id=self.run_id,
            staging_dir=self.staging,
            input_checks=record.input_checks,
            invariants=record.runtime_invariants,
            provenance_mode=None if provenance is None else provenance.mode,
            evidence_path=path,
            stage=stage,
            error=error,
        )

    def published(self, run_dir: Path, outcome: AuditOutcome) -> RunResult:
        return RunResult(
            "published",
            self.static,
            self.fuzz,
            run_id=self.run_id,
            run_dir=run_dir,
            input_checks=outcome.input_checks,
            invariants=outcome.invariants,
            provenance_mode=None if outcome.provenance is None else outcome.provenance.mode,
            evidence_path=self._paths(run_dir).evidence,
        )

    def _paths(self, folder: Path) -> ArtifactPaths:
        return run_artifacts(folder, self.loaded.spec.metadata.name)


def read_inputs(
    loaded: LoadedContract, paths: Mapping[str, Path] | None = None
) -> tuple[dict[str, pa.Table], dict[str, InputArtifact]]:
    """Reads each input once, so the table fingerprinted is the table the SQL queries.

    paths names a file to read in place of the contract's path, by input name.
    """
    paths = paths or {}
    unknown = sorted(set(paths) - set(loaded.spec.inputs))
    if unknown:
        raise VerieltError(
            f"no input named {', '.join(map(repr, unknown))}; "
            f"the contract's inputs are {', '.join(map(repr, loaded.spec.inputs))}"
        )
    tables = {
        name: read_parquet(Path(paths[name]) if name in paths else loaded.input_path(name))
        for name in loaded.spec.inputs
    }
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
        published = _write_and_read_back(fetch_arrow(conn, OUTPUT_TABLE), paths.data)
        # The checks, the provenance comparison and the fingerprint all see the file itself.
        conn.register(OUTPUT_TABLE, published)
        row_count, digest = table_digest(published)
        output = OutputArtifact(
            path=paths.data.name, row_count=row_count, logical_digest_sha256=digest
        )
        invariants = evaluate_invariants(conn, loaded)
        provenance = capture_provenance(conn, loaded.sql_text, loaded)
    sidecar = None
    if provenance.table is not None:
        sidecar_table = _write_and_read_back(provenance.table, paths.provenance)
        sidecar = ProvenanceArtifact(
            mode=provenance.mode,
            path=paths.provenance.name,
            logical_digest_sha256=table_digest(sidecar_table)[1],
            fallback_reason=provenance.fallback_reason,
        )
    stage: AuditStage | None = None
    if not _all_passed(invariants):
        stage = "invariants"
    elif not provenance.check.passed:
        stage = "provenance"
    return AuditOutcome(
        stage, input_checks, [*invariants, provenance.check], output, provenance, sidecar
    )


def _all_passed(checks: list[CheckResult]) -> bool:
    return all(check.passed for check in checks)


def _write_and_read_back(table: pa.Table, path: Path) -> pa.Table:
    """Writes the table, then returns what a consumer reading the file gets, which can differ."""
    pq.write_table(table, path)
    return read_parquet(path)


def _fuzz_summary(result: FuzzResult | None) -> FuzzSummary | None:
    if result is None:
        return None
    return FuzzSummary.model_validate(result.model_dump(exclude={"witness"}))


def _execution_env(git_commit: str | None, git_dirty: bool | None) -> ExecutionEnv:
    return ExecutionEnv(
        verielt_version=version("verielt"),
        duckdb_version=duckdb.__version__,
        sqlglot_version=version("sqlglot"),
        python_version=platform.python_version(),
        threads=1,
        git_commit=git_commit,
        git_dirty=git_dirty,
    )


def git_state(loaded: LoadedContract, contract_path: Path) -> tuple[str | None, bool | None]:
    """HEAD of the SQL file's work tree, and whether a watched file differs from HEAD.

    The watched files are the SQL, the contract and the files the contract names. One is dirty
    when HEAD lacks it or holds other bytes. The bytes are hashed with no filter, so a file that
    only line-ending conversion changes counts as dirty where git status would not: this errs
    toward dirty. Information only, so any git problem gives (None, None) and never fails a run.
    """
    spec = loaded.spec
    tables = [*spec.inputs.values(), spec.output]
    referenced = [
        *(table.odcs.path for table in tables if table.odcs is not None),
        *(
            invariant.reference_sql_path
            for invariant in spec.invariants
            if isinstance(invariant, ReferenceEquivalenceSpec)
        ),
    ]
    files = [
        loaded.sql_path,
        Path(contract_path).resolve(),
        *((loaded.base_dir / path).resolve() for path in referenced),
    ]
    folder = loaded.sql_path.parent
    try:
        commit = _git(folder, "rev-parse", "--verify", "HEAD")
        # Every file is checked, so a failing call anywhere gives null, not a partial answer.
        differs = [_head_blob(folder, path) != _working_blob(folder, path) for path in files]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None, None
    return commit, any(differs)


def _head_blob(folder: Path, path: Path) -> str:
    """The object ID HEAD holds at path, or an empty string when HEAD has nothing there."""
    return _git(folder, "ls-tree", "--format=%(objectname)", "HEAD", "--", str(path))


def _working_blob(folder: Path, path: Path) -> str:
    return _git(folder, "hash-object", "--no-filters", "--", str(path))


def _git(folder: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *_SAFE_GIT, *args],
        cwd=folder,
        env={**os.environ, **_SAFE_GIT_ENV},
        capture_output=True,
        check=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return completed.stdout.decode("ascii").strip()


def _utc_timestamp(now: datetime | None) -> str:
    moment = datetime.now(UTC) if now is None else now
    if moment.utcoffset() is None:
        raise VerieltError(f"now must carry a time zone, got {moment.isoformat()}")
    return moment.astimezone(UTC).strftime(_UTC_FORMAT)
