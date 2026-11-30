from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from verielt.contracts import LoadedPolicy, Requirements, load_policy
from verielt.errors import MalformedEvidence, VerieltError
from verielt.evidence import Artifacts, EvidenceBundle, EvidencePayload, load_evidence
from verielt.results import CheckResult
from verielt.runtime.attestation import verify_bundle_signature
from verielt.runtime.hashing import compute_table_digest
from verielt.runtime.layout import ArtifactPaths, resolve_target

# How far ahead of the consumer's clock a producer's clock may run.
CLOCK_SKEW = timedelta(minutes=5)

CheckName = Literal[
    "current_run",
    "evidence",
    "key",
    "signature",
    "product",
    "contract",
    "data",
    "output_digest",
    "provenance_digest",
    "static_checks",
    "fuzz_checks",
    "input_checks",
    "invariants",
    "required_invariants",
    "provenance_mode",
    "freshness",
]


class ReasonCode(StrEnum):
    NO_CURRENT_RUN = "NO_CURRENT_RUN"
    MALFORMED_EVIDENCE = "MALFORMED_EVIDENCE"
    UNTRUSTED_KEY = "UNTRUSTED_KEY"
    SIGNATURE_INVALID = "SIGNATURE_INVALID"
    WRONG_PRODUCT = "WRONG_PRODUCT"
    CONTRACT_NOT_APPROVED = "CONTRACT_NOT_APPROVED"
    DATA_UNREADABLE = "DATA_UNREADABLE"
    OUTPUT_DIGEST_MISMATCH = "OUTPUT_DIGEST_MISMATCH"
    PROVENANCE_DIGEST_MISMATCH = "PROVENANCE_DIGEST_MISMATCH"
    STATIC_CHECKS_FAILED = "STATIC_CHECKS_FAILED"
    FUZZ_CHECKS_FAILED = "FUZZ_CHECKS_FAILED"
    INPUT_CHECK_FAILED = "INPUT_CHECK_FAILED"
    INVARIANT_FAILED = "INVARIANT_FAILED"
    MISSING_REQUIRED_INVARIANT = "MISSING_REQUIRED_INVARIANT"
    PROVENANCE_NOT_TUPLE_LEVEL = "PROVENANCE_NOT_TUPLE_LEVEL"
    EVIDENCE_TOO_OLD = "EVIDENCE_TOO_OLD"
    EVIDENCE_FROM_FUTURE = "EVIDENCE_FROM_FUTURE"


@dataclass(frozen=True)
class CheckItem:
    name: CheckName
    # None exactly when the check passed.
    reason_code: ReasonCode | None
    detail: str

    @property
    def passed(self) -> bool:
        return self.reason_code is None


@dataclass(frozen=True)
class VerificationReport:
    product: str | None
    run_id: str | None
    evidence: EvidenceBundle | None
    items: list[CheckItem]

    @property
    def verified(self) -> bool:
        return bool(self.items) and all(item.passed for item in self.items)


def _check(name: CheckName, passed: bool, code: ReasonCode, detail: str) -> CheckItem:
    return CheckItem(name, None if passed else code, detail)


def verify_dataset(
    target: Path,
    policy_path: Path,
    evidence_path: Path | None = None,
    now: datetime | None = None,
) -> VerificationReport:
    """Checks a published dataset against the consumer's trust policy.

    Raises only for a problem in the arguments or the policy. A problem in the target's files
    is a failed item in the report.
    """
    moment = _utc(now)
    policy = load_policy(policy_path)
    target = Path(target)
    items: list[CheckItem] = []
    if target.is_dir():
        try:
            paths = resolve_target(target, evidence_path)
        except VerieltError as exc:
            failed = CheckItem("current_run", ReasonCode.NO_CURRENT_RUN, str(exc))
            return VerificationReport(None, None, None, [failed])
        items.append(CheckItem("current_run", None, f"CURRENT names run {paths.data.parent.name}"))
    else:
        paths = resolve_target(target, evidence_path)
    try:
        bundle, raw_payload = load_evidence(paths.evidence)
    except MalformedEvidence as exc:
        failed = CheckItem("evidence", ReasonCode.MALFORMED_EVIDENCE, str(exc))
        return VerificationReport(None, None, None, [*items, failed])
    payload = bundle.payload
    items += [
        CheckItem("evidence", None, str(paths.evidence)),
        *check_signature(bundle, raw_payload, policy),
        *check_product_and_contract(payload, policy),
        *_check_files(paths, payload.artifacts),
        *_check_recorded_results(payload, policy.spec.requirements),
        _check_freshness(payload.timestamp_utc, policy.spec.requirements.max_age_hours, moment),
    ]
    return VerificationReport(payload.product.name, payload.run_id, bundle, items)


def check_signature(
    bundle: EvidenceBundle, raw_payload: Mapping[str, Any], policy: LoadedPolicy
) -> list[CheckItem]:
    """Checks the signature with the policy's key, never the key embedded in the evidence."""
    key_id = bundle.signature.key_id
    public_key = policy.keys.get(key_id)
    if public_key is None:
        return [CheckItem("key", ReasonCode.UNTRUSTED_KEY, f"key {key_id} is not in the policy")]
    valid = verify_bundle_signature(bundle, public_key, raw_payload)
    return [
        CheckItem("key", None, f"key {key_id} is in the policy"),
        _check(
            "signature",
            valid,
            ReasonCode.SIGNATURE_INVALID,
            f"{'valid' if valid else 'not valid'} under the policy's key {key_id}",
        ),
    ]


def check_product_and_contract(payload: EvidencePayload, policy: LoadedPolicy) -> list[CheckItem]:
    expected = policy.spec.product_name
    product = payload.product.name
    contract = payload.artifacts.contract_sha256
    approved = contract in policy.spec.approved_contract_sha256
    return [
        _check(
            "product",
            product == expected,
            ReasonCode.WRONG_PRODUCT,
            f"evidence is for {product!r}; the policy is for {expected!r}",
        ),
        _check(
            "contract",
            approved,
            ReasonCode.CONTRACT_NOT_APPROVED,
            f"contract {contract} is {'' if approved else 'not '}approved by the policy",
        ),
    ]


def _check_files(paths: ArtifactPaths, artifacts: Artifacts) -> list[CheckItem]:
    """Fingerprints the data file and the sidecar; a file that cannot be read skips its digest."""
    files: list[tuple[Path, CheckName, ReasonCode, str]] = [
        (
            paths.data,
            "output_digest",
            ReasonCode.OUTPUT_DIGEST_MISMATCH,
            artifacts.output.logical_digest_sha256,
        ),
        (
            paths.provenance,
            "provenance_digest",
            ReasonCode.PROVENANCE_DIGEST_MISMATCH,
            artifacts.provenance.logical_digest_sha256,
        ),
    ]
    reads: list[CheckItem] = []
    digests: list[CheckItem] = []
    for path, name, code, signed in files:
        try:
            _, actual = compute_table_digest(path)
        except VerieltError as exc:
            reads.append(CheckItem("data", ReasonCode.DATA_UNREADABLE, str(exc)))
            continue
        reads.append(CheckItem("data", None, str(path)))
        digests.append(
            _check(name, actual == signed, code, f"{path.name}: {actual}; signed: {signed}")
        )
    return reads + digests


def _check_recorded_results(
    payload: EvidencePayload, requirements: Requirements
) -> list[CheckItem]:
    """Checks the results the producer signed; a check the policy does not require is left out."""
    items: list[CheckItem] = []
    if requirements.require_static_checks_passed:
        static = payload.static_checks
        rules = sorted({violation.rule_id for violation in static.violations})
        detail = f"passed: {static.passed}; rules violated: {', '.join(rules) or 'none'}"
        items.append(
            _check("static_checks", static.passed, ReasonCode.STATIC_CHECKS_FAILED, detail)
        )
    if requirements.require_fuzz_checks_passed:
        fuzz = payload.fuzz_checks
        detail = "no fuzz run recorded" if fuzz is None else f"passed: {fuzz.passed}"
        passed = fuzz is not None and fuzz.passed
        items.append(_check("fuzz_checks", passed, ReasonCode.FUZZ_CHECKS_FAILED, detail))
    items.append(_all_passed("input_checks", payload.input_checks, ReasonCode.INPUT_CHECK_FAILED))
    if requirements.require_all_invariants_passed:
        invariants = payload.runtime_invariants
        items.append(_all_passed("invariants", invariants, ReasonCode.INVARIANT_FAILED))
    for check_id in requirements.required_invariant_ids:
        items.append(_required_invariant(check_id, payload.runtime_invariants))
    if requirements.require_tuple_provenance:
        mode = payload.artifacts.provenance.mode
        passed = mode == "tuple_level"
        detail = f"provenance mode: {mode}"
        items.append(
            _check("provenance_mode", passed, ReasonCode.PROVENANCE_NOT_TUPLE_LEVEL, detail)
        )
    return items


def _all_passed(name: CheckName, checks: Sequence[CheckResult], code: ReasonCode) -> CheckItem:
    failed = [check.id for check in checks if not check.passed]
    detail = f"failed: {', '.join(failed)}" if failed else f"all {len(checks)} passed"
    return _check(name, not failed, code, detail)


def _required_invariant(check_id: str, invariants: Sequence[CheckResult]) -> CheckItem:
    found = [check for check in invariants if check.id == check_id]
    if not found:
        code = ReasonCode.MISSING_REQUIRED_INVARIANT
        return CheckItem("required_invariants", code, f"{check_id} is not in the evidence")
    passed = all(check.passed for check in found)
    detail = f"{check_id} {'passed' if passed else 'failed'}"
    return _check("required_invariants", passed, ReasonCode.INVARIANT_FAILED, detail)


def _check_freshness(timestamp_utc: str, max_age_hours: float, now: datetime) -> CheckItem:
    age = now - datetime.fromisoformat(timestamp_utc)
    detail = f"signed at {timestamp_utc}, checked at {now:%Y-%m-%dT%H:%M:%SZ}"
    # timedelta(hours=max_age_hours) overflows for a large limit; a float division does not.
    if age / timedelta(hours=1) > max_age_hours:
        detail += f"; the policy allows {max_age_hours:g} hours"
        return CheckItem("freshness", ReasonCode.EVIDENCE_TOO_OLD, detail)
    return _check("freshness", -age <= CLOCK_SKEW, ReasonCode.EVIDENCE_FROM_FUTURE, detail)


def _utc(now: datetime | None) -> datetime:
    moment = datetime.now(UTC) if now is None else now
    if moment.utcoffset() is None:
        raise VerieltError(f"now must carry a time zone, got {moment.isoformat()}")
    return moment.astimezone(UTC)
