from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import pyarrow as pa

from verielt.contracts import LoadedContract, load_contract
from verielt.evidence import OutputArtifact, ProvenanceArtifact
from verielt.results import CheckResult, FuzzResult, StaticCheckResult
from verielt.runtime.attestation import load_private_key
from verielt.runtime.provenance import ProvenanceMode, ProvenanceResult
from verielt.static_analysis import check_sql
from verielt.verification import fuzz

RunStatus = Literal["published", "blocked_static", "blocked_fuzz", "audit_failed"]
AuditStage = Literal["input_checks", "transformation", "invariants", "provenance"]
FailedStage = AuditStage | Literal["exception"]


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
    invariants: list[CheckResult] = field(default_factory=list)
    output: OutputArtifact | None = None
    provenance: ProvenanceResult | None = None
    sidecar: ProvenanceArtifact | None = None

    @property
    def passed(self) -> bool:
        return self.stage is None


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
    load_private_key(private_key_path)
    static = check_sql(loaded.spec, loaded.sql_text)
    if not static.passed:
        return RunResult("blocked_static", static)
    fuzz_result = fuzz(loaded, loaded.sql_text, fuzz_cases, seed) if run_fuzzer else None
    if fuzz_result is not None and not fuzz_result.passed:
        return RunResult("blocked_fuzz", static, fuzz_result)
    raise NotImplementedError


def audit(
    loaded: LoadedContract, input_tables: Mapping[str, pa.Table], out_dir: Path
) -> AuditOutcome:
    raise NotImplementedError
