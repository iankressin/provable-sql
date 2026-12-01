import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import AfterValidator, Field, ValidationError, model_validator

from verielt.errors import MalformedEvidence
from verielt.results import CheckResult, FuzzSummary, Sha256Hex, StaticCheckResult, StrictModel

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _uuid4(value: str) -> str:
    parsed = uuid.UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("must be a lowercase UUIDv4")
    return value


def _utc_timestamp(value: str) -> str:
    if datetime.strptime(value, _UTC_FORMAT).strftime(_UTC_FORMAT) != value:
        raise ValueError("must look like 2026-10-31T12:00:00Z")
    return value


def _file_name(value: str) -> str:
    if value in ("", ".", "..") or Path(value).name != value:
        raise ValueError("must be a file name without a folder")
    return value


RunId = Annotated[str, AfterValidator(_uuid4)]
UtcTimestamp = Annotated[str, AfterValidator(_utc_timestamp)]
FileName = Annotated[str, AfterValidator(_file_name)]


class Product(StrictModel):
    name: str
    version: str


class InputArtifact(StrictModel):
    row_count: int
    logical_digest_sha256: Sha256Hex


class OutputArtifact(StrictModel):
    path: FileName
    row_count: int
    logical_digest_sha256: Sha256Hex


class ProvenanceArtifact(StrictModel):
    mode: Literal["tuple_level", "table_level_fallback"]
    path: FileName
    logical_digest_sha256: Sha256Hex
    fallback_reason: str | None

    @model_validator(mode="after")
    def _reason_iff_fallback(self) -> Self:
        if (self.mode == "table_level_fallback") != (self.fallback_reason is not None):
            raise ValueError("fallback_reason is set exactly when mode is table_level_fallback")
        return self


class Artifacts(StrictModel):
    contract_sha256: Sha256Hex
    sql_raw_sha256: Sha256Hex
    sql_ast_canonical_sha256: Sha256Hex
    inputs: dict[str, InputArtifact]
    output: OutputArtifact
    provenance: ProvenanceArtifact


class ExecutionEnv(StrictModel):
    verielt_version: str
    duckdb_version: str
    sqlglot_version: str
    python_version: str
    threads: int
    git_commit: str | None
    git_dirty: bool | None

    @model_validator(mode="after")
    def _git_fields_together(self) -> Self:
        if (self.git_commit is None) != (self.git_dirty is None):
            raise ValueError("git_commit and git_dirty are both null or both set")
        return self


class EvidencePayload(StrictModel):
    run_id: RunId
    timestamp_utc: UtcTimestamp
    product: Product
    artifacts: Artifacts
    static_checks: StaticCheckResult
    fuzz_checks: FuzzSummary | None
    input_checks: list[CheckResult]
    runtime_invariants: list[CheckResult]
    execution_env: ExecutionEnv
    proofs: Annotated[list[Any], Field(max_length=0)]


class SignatureBlock(StrictModel):
    algorithm: Literal["Ed25519"]
    key_id: Sha256Hex
    public_key_pem: str
    signature_b64: str


class EvidenceBundle(StrictModel):
    schema_version: Literal["verielt-evidence/v1"]
    payload: EvidencePayload
    signature: SignatureBlock


class FailedRun(StrictModel):
    schema_version: Literal["verielt-failed-run/v1"]
    run_id: RunId
    timestamp_utc: UtcTimestamp
    product: Product
    stage: Literal["input_checks", "transformation", "invariants", "provenance", "exception"]
    input_checks: list[CheckResult]
    runtime_invariants: list[CheckResult]
    error: str | None

    @model_validator(mode="after")
    def _error_iff_exception(self) -> Self:
        if (self.stage == "exception") != (self.error is not None):
            raise ValueError("error is set exactly when stage is exception")
        return self


def canonical_payload_bytes(data: Mapping[str, Any]) -> bytes:
    return json.dumps(
        data, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


def load_evidence(path: Path) -> tuple[EvidenceBundle, dict[str, Any]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"), parse_constant=_reject_constant)
        bundle = EvidenceBundle.model_validate(raw)
    except (OSError, ValueError, RecursionError, ValidationError) as exc:
        raise MalformedEvidence(f"{path}: {exc}") from exc
    payload: dict[str, Any] = raw["payload"]
    return bundle, payload
