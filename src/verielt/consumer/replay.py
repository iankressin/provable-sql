import hashlib
import math
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Literal

import duckdb
import hypothesis
import pyarrow as pa
from pydantic import BaseModel

from verielt.consumer.rows import python_rows
from verielt.consumer.verifier import check_product_and_contract, check_signature
from verielt.contracts import LoadedPolicy, load_contract, load_policy
from verielt.errors import VerieltError
from verielt.evidence import (
    EvidenceBundle,
    InputArtifact,
    OutputArtifact,
    ProvenanceArtifact,
    load_evidence,
)
from verielt.results import CheckResult, FuzzResult, StaticCheckResult
from verielt.runtime.hashing import fold_type, read_parquet, table_digest, type_name
from verielt.runtime.wap_runner import AuditOutcome, AuditStage, audit, read_inputs
from verielt.static_analysis import check_sql
from verielt.verification import fuzz

ReplayOutcome = Literal[
    "rejected", "reproduced", "reproduced_within_tolerance", "not_reproduced", "inconclusive"
]

_CHECK_FIELDS = ("passed", "lhs", "rhs", "observed")
_FUZZ_FIELDS = ("passed", "examples_run", "discarded", "shrink_runs")


@dataclass(frozen=True)
class Difference:
    name: str
    detail: str
    # Set when two finite floats are all that differ, so a tolerance can accept the difference.
    float_rel_diff: float | None = None


@dataclass(frozen=True)
class VersionPair:
    recorded: str
    local: str


@dataclass(frozen=True)
class ReplayReport:
    outcome: ReplayOutcome
    differences: list[Difference]
    max_float_rel_diff: float | None = None
    versions: dict[str, VersionPair] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    git_commit: str | None = None
    git_dirty: bool | None = None

    @property
    def exit_code(self) -> int:
        return 0 if self.outcome in ("reproduced", "reproduced_within_tolerance") else 1


def replay(
    contract_path: Path,
    evidence_path: Path,
    policy_path: Path,
    input_overrides: Mapping[str, Path] | None = None,
    sql_path: Path | None = None,
    run_fuzzer: bool = False,
    accept_tolerance: float | None = None,
) -> ReplayReport:
    """Re-runs a signed run on the consumer's machine and compares the result with the evidence.

    It also checks the published output and sidecar in the evidence file's folder against their
    signed fingerprints, but not the policy's requirements or the evidence's age.

    Raises for a problem in the arguments, the policy, the evidence file, the contract or the
    inputs. Writes nothing outside a temporary folder.
    """
    _check_tolerance(accept_tolerance)
    policy = load_policy(policy_path)
    bundle, raw_payload = load_evidence(evidence_path)
    failed = _failed_trust_checks(bundle, raw_payload, policy)
    if failed:
        return ReplayReport("rejected", failed)

    payload = bundle.payload
    env = payload.execution_env
    report = partial(ReplayReport, git_commit=env.git_commit, git_dirty=env.git_dirty)
    versions = {"duckdb": VersionPair(env.duckdb_version, duckdb.__version__)}
    loaded = load_contract(contract_path, sql_override=sql_path)
    artifacts = payload.artifacts
    # Before reading any input: a changed contract may name inputs that no longer exist.
    changed = _fingerprint_differences(
        {
            "contract_sha256": loaded.fingerprint,
            "sql_raw_sha256": hashlib.sha256(loaded.sql_bytes).hexdigest(),
        },
        {"contract_sha256": artifacts.contract_sha256, "sql_raw_sha256": artifacts.sql_raw_sha256},
    )
    if changed:
        return report("not_reproduced", changed, versions=versions)
    tables, inputs = read_inputs(loaded, input_overrides)
    changed = _fingerprint_differences(_input_digests(inputs), _input_digests(artifacts.inputs))
    if changed:
        return report("not_reproduced", changed, versions=versions)

    static = check_sql(loaded.spec, loaded.sql_text)
    rerun: FuzzResult | None = None
    fuzz_differences: list[Difference] = []
    notes: list[str] = []
    recorded = payload.fuzz_checks
    if run_fuzzer and recorded is None:
        notes.append("the evidence records no fuzz run, so replay skipped the fuzz comparison")
    elif run_fuzzer and recorded is not None:
        versions["hypothesis"] = VersionPair(recorded.engine_version, hypothesis.__version__)
        rerun = fuzz(
            loaded, loaded.sql_text, recorded.num_cases, recorded.seed, recorded.max_shrink_runs
        )
        fuzz_differences = _field_differences("fuzz_checks", rerun, recorded, _FUZZ_FIELDS)
    evidence_dir = Path(evidence_path).parent
    grain = loaded.spec.output.grain or []
    with tempfile.TemporaryDirectory(prefix="verielt-replay-") as folder:
        outcome = audit(loaded, tables, Path(folder))
        output = _output_differences(outcome, Path(folder), artifacts.output, evidence_dir, grain)
    differences = [
        *_failed_here(static, rerun, outcome.stage),
        *output,
        *_sidecar_differences(outcome.sidecar, artifacts.provenance, evidence_dir),
        *_static_differences(static, payload.static_checks),
        *fuzz_differences,
        *_check_differences("input_checks", outcome.input_checks, payload.input_checks),
        *_check_differences("runtime_invariants", outcome.invariants, payload.runtime_invariants),
    ]
    result, largest = _decide(differences, accept_tolerance)
    stale = _version_notes(versions)
    if stale:
        result = "inconclusive"
    notes += stale
    return report(result, differences, largest, versions, notes)


def _check_tolerance(tolerance: float | None) -> None:
    if tolerance is not None and not (math.isfinite(tolerance) and tolerance >= 0):
        raise VerieltError(f"accept_tolerance must be finite and at least 0, got {tolerance}")


def _failed_trust_checks(
    bundle: EvidenceBundle, raw_payload: Mapping[str, Any], policy: LoadedPolicy
) -> list[Difference]:
    """The signature, product and contract-approval checks that failed, as verify runs them."""
    checks = [
        *check_signature(bundle, raw_payload, policy),
        *check_product_and_contract(bundle.payload, policy),
    ]
    return [
        Difference(check.name, f"{check.reason_code}: {check.detail}")
        for check in checks
        if not check.passed
    ]


def _failed_here(
    static: StaticCheckResult, rerun: FuzzResult | None, stage: AuditStage | None
) -> list[Difference]:
    """The replay's own checks that failed; no tolerance accepts one, whatever the evidence says."""
    failed: list[Difference] = []
    if not static.passed:
        detail = f"the replay's static checks failed; {_static_summary(static)}"
        failed.append(Difference("static_checks", detail))
    if rerun is not None and not rerun.passed:
        detail = f"the replay's fuzzer found a counterexample with seed {rerun.seed}"
        failed.append(Difference("fuzz_checks", detail))
    if stage is not None:
        failed.append(Difference("audit", f"the replay's audit failed at the {stage} stage"))
    return failed


def _version_notes(versions: Mapping[str, VersionPair]) -> list[str]:
    return [
        f"{name} is {pair.local} here and {pair.recorded} in the evidence, "
        "so the outcome is inconclusive"
        for name, pair in versions.items()
        if pair.local != pair.recorded
    ]


def _fingerprint_differences(
    replayed: Mapping[str, str], signed: Mapping[str, str]
) -> list[Difference]:
    return [
        Difference(
            f"artifacts.{key}",
            f"replay: {replayed.get(key, 'absent')}; signed: {signed.get(key, 'absent')}",
        )
        for key in dict.fromkeys([*signed, *replayed])
        if replayed.get(key) != signed.get(key)
    ]


def _input_digests(inputs: Mapping[str, InputArtifact]) -> dict[str, str]:
    return {f"inputs.{name}": input.logical_digest_sha256 for name, input in inputs.items()}


def _output_differences(
    outcome: AuditOutcome,
    out_dir: Path,
    signed: OutputArtifact,
    evidence_dir: Path,
    grain: Sequence[str],
) -> list[Difference]:
    """Checks the replay's output and the published one against the signed fingerprint.

    When only the replay's differs, compares the two outputs cell by cell.
    """
    name = "artifacts.output"
    theirs = signed.logical_digest_sha256
    published_table, problem = _published_file(evidence_dir / signed.path, theirs)
    output = outcome.output
    if (
        output is not None
        and output.logical_digest_sha256 != theirs
        and published_table is not None
    ):
        replayed_table = read_parquet(out_dir / output.path)
        return [_join_on_grain(name, replayed_table, published_table, grain)]
    ours = None if output is None else output.logical_digest_sha256
    return _file_differences(name, "output", ours, theirs, problem)


def _published_file(path: Path, signed: str) -> tuple[pa.Table | None, str | None]:
    """The published file when it matches its signed fingerprint, else the problem with it."""
    try:
        table = read_parquet(path)
        _, digest = table_digest(table)
    except VerieltError as exc:
        return None, f"cannot read the published file: {exc}"
    if digest != signed:
        return None, f"the published {path.name} has {digest}, not the signed fingerprint"
    return table, None


def _file_differences(
    name: str, what: str, replayed: str | None, signed: str, problem: str | None
) -> list[Difference]:
    """One difference that names whatever does not match the signed fingerprint, or none."""
    details = []
    if replayed is None:
        details.append(f"the replay wrote no {what}")
    elif replayed != signed:
        details.append(f"replay: {replayed}; signed: {signed}")
    if problem is not None:
        details.append(problem)
    return [Difference(name, "; ".join(details))] if details else []


def _join_on_grain(
    name: str, replayed: pa.Table, published: pa.Table, grain: Sequence[str]
) -> Difference:
    """Matches the rows of two outputs on the grain and compares them cell by cell."""
    columns = _column_types(replayed), _column_types(published)
    if columns[0] != columns[1]:
        return Difference(name, f"columns differ; replay: {columns[0]}; signed: {columns[1]}")
    try:
        ours, theirs = _rows_by_grain(replayed, grain), _rows_by_grain(published, grain)
    except VerieltError as exc:
        return Difference(name, f"cannot compare cells: {exc}")
    for side, rows, table in (("replayed", ours, replayed), ("published", theirs, published)):
        if len(rows) != table.num_rows:
            return Difference(name, f"the grain does not identify each row of the {side} output")
    cells: list[Difference] = []
    for key in dict.fromkeys([*theirs, *ours]):
        where = ", ".join(f"{column}={value}" for column, value in zip(grain, key, strict=True))
        if key not in ours or key not in theirs:
            side = "replayed" if key in ours else "published"
            cells.append(Difference(name, f"the row with {where} is only in the {side} output"))
            continue
        for column, signed in theirs[key].items():
            value = ours[key][column]
            if not _same(value, signed):
                detail = f"{column} at {where}: replay {value!r}; signed {signed!r}"
                cells.append(Difference(name, detail, _rel_diff(value, signed)))
    if not cells:
        return Difference(name, "the fingerprints differ, but no cell does")
    largest = _largest_float_rel_diff(cells)
    if largest is None:
        first = next(cell for cell in cells if cell.float_rel_diff is None)
        return Difference(
            name, f"{len(cells)} differences; the first not in a float: {first.detail}"
        )
    return Difference(
        name, f"{len(cells)} float cells differ; the first: {cells[0].detail}", largest
    )


def _column_types(table: pa.Table) -> dict[str, str]:
    return {field.name: type_name(fold_type(field.type)) for field in table.schema}


def _rows_by_grain(
    table: pa.Table, grain: Sequence[str]
) -> dict[tuple[object, ...], dict[str, object]]:
    return {tuple(row[column] for column in grain): row for row in python_rows(table)}


def _sidecar_differences(
    sidecar: ProvenanceArtifact | None, signed: ProvenanceArtifact, evidence_dir: Path
) -> list[Difference]:
    theirs = signed.logical_digest_sha256
    _, problem = _published_file(evidence_dir / signed.path, theirs)
    ours = None if sidecar is None else sidecar.logical_digest_sha256
    return _file_differences("artifacts.provenance", "provenance sidecar", ours, theirs, problem)


def _static_differences(replayed: StaticCheckResult, signed: StaticCheckResult) -> list[Difference]:
    ours, theirs = _static_summary(replayed), _static_summary(signed)
    if ours == theirs:
        return []
    detail = f"replay: {ours}; signed: {theirs}"
    return [Difference("static_checks", detail)]


def _static_summary(result: StaticCheckResult) -> str:
    rules = sorted({violation.rule_id for violation in result.violations})
    return f"passed {result.passed}, rules violated: {', '.join(rules) or 'none'}"


def _check_differences(
    section: str, replayed: Sequence[CheckResult], signed: Sequence[CheckResult]
) -> list[Difference]:
    ours = {check.id: check for check in replayed}
    theirs = {check.id: check for check in signed}
    differences: list[Difference] = []
    for check_id in dict.fromkeys([*theirs, *ours]):
        name = f"{section}.{check_id}"
        if check_id not in ours:
            differences.append(Difference(name, "signed, but the replay did not run it"))
        elif check_id not in theirs:
            differences.append(Difference(name, "the replay ran it, but the evidence lacks it"))
        else:
            differences += _field_differences(name, ours[check_id], theirs[check_id], _CHECK_FIELDS)
    return differences


def _field_differences(
    name: str, replayed: BaseModel, signed: BaseModel, fields: Sequence[str]
) -> list[Difference]:
    differences = []
    for field_name in fields:
        ours, theirs = getattr(replayed, field_name), getattr(signed, field_name)
        if not _same(ours, theirs):
            detail = f"replay: {ours!r}; signed: {theirs!r}"
            differences.append(Difference(f"{name}.{field_name}", detail, _rel_diff(ours, theirs)))
    return differences


def _same(replayed: object, signed: object) -> bool:
    if isinstance(replayed, float) and isinstance(signed, float):
        if math.isnan(replayed) and math.isnan(signed):
            return True
    return type(replayed) is type(signed) and replayed == signed


def _rel_diff(replayed: object, signed: object) -> float | None:
    """The relative difference of two finite floats; None for any other pair of values."""
    if not (isinstance(replayed, float) and isinstance(signed, float)):
        return None
    if not (math.isfinite(replayed) and math.isfinite(signed)):
        return None
    if replayed == signed:
        return 0.0
    return abs(replayed - signed) / max(abs(replayed), abs(signed))


def _decide(
    differences: Sequence[Difference], tolerance: float | None
) -> tuple[ReplayOutcome, float | None]:
    """The outcome, and the largest relative difference when floats are all that differ."""
    if not differences:
        return "reproduced", None
    largest = _largest_float_rel_diff(differences)
    if largest is not None and tolerance is not None and largest <= tolerance:
        return "reproduced_within_tolerance", largest
    return "not_reproduced", largest


def _largest_float_rel_diff(differences: Sequence[Difference]) -> float | None:
    """None when there is no difference or one that is not between two floats."""
    rel_diffs = [diff.float_rel_diff for diff in differences if diff.float_rel_diff is not None]
    if not rel_diffs or len(rel_diffs) < len(differences):
        return None
    return max(rel_diffs)
