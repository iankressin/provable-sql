import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import yaml
from conftest import FIXED_NOW, PRODUCT, PublishedProduct, resign_evidence

from verielt.consumer import verify_dataset
from verielt.consumer.verifier import ReasonCode, VerificationReport
from verielt.contracts import write_policy
from verielt.errors import PolicyError, VerieltError
from verielt.evidence import load_evidence
from verielt.runtime.attestation import KeyInfo
from verielt.runtime.hashing import compute_table_digest

Mutate = Callable[[dict[str, Any]], None]

FOLDER_CHECKS = [
    "current_run",
    "evidence",
    "key",
    "signature",
    "product",
    "contract",
    "data",
    "data",
    "output_digest",
    "provenance_digest",
    "static_checks",
    "input_checks",
    "invariants",
    # One for each of the contract's three invariants, which write_policy requires.
    "required_invariants",
    "required_invariants",
    "required_invariants",
    "provenance_mode",
    "freshness",
]


@pytest.fixture
def policy(tmp_path: Path, published: PublishedProduct) -> Path:
    """A policy that trusts the published run's key and contract, with the default requirements."""
    return write_policy(
        PRODUCT,
        published.contract_path,
        published.keys.public_path,
        tmp_path / "consumer" / "policy.yaml",
    )


def verify(
    product: PublishedProduct, policy: Path, now: datetime = FIXED_NOW
) -> VerificationReport:
    return verify_dataset(product.product_dir, policy, now=now)


def failed_codes(report: VerificationReport) -> set[ReasonCode]:
    return {item.reason_code for item in report.items if item.reason_code is not None}


def names(report: VerificationReport) -> list[str]:
    return [item.name for item in report.items]


def edit_policy(path: Path, **requirements: Any) -> None:
    policy = yaml.safe_load(path.read_text(encoding="utf-8"))
    policy["requirements"].update(requirements)
    path.write_text(yaml.safe_dump(policy, sort_keys=False), encoding="utf-8")


def edit_first_row(path: Path, column: str, value: Any) -> None:
    table = pq.read_table(path)
    index = table.schema.get_field_index(column)
    values = table.column(index).to_pylist()
    values[0] = value
    field = table.schema.field(index)
    pq.write_table(table.set_column(index, field, pa.array(values, field.type)), path)


def edit_evidence_file(path: Path, edit: Callable[[dict[str, Any]], None]) -> None:
    """Edits the evidence file without signing it again."""
    document = json.loads(path.read_text(encoding="utf-8"))
    edit(document)
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")


def setting(value: Any, *keys: str | int) -> Mutate:
    def mutate(payload: dict[str, Any]) -> None:
        target: Any = payload
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value

    return mutate


def fallback_provenance(payload: dict[str, Any]) -> None:
    payload["artifacts"]["provenance"]["mode"] = "table_level_fallback"
    payload["artifacts"]["provenance"]["fallback_reason"] = "the SQL uses UNION"


def test_untouched_publish_verifies_through_the_product_folder(
    published: PublishedProduct, policy: Path
) -> None:
    report = verify(published, policy)

    assert report.verified
    assert failed_codes(report) == set()
    assert names(report) == FOLDER_CHECKS
    assert (report.product, report.run_id) == (PRODUCT, published.result.run_id)
    assert report.evidence == load_evidence(published.artifacts.evidence)[0]


def test_untouched_publish_verifies_through_explicit_file_paths(
    published: PublishedProduct, policy: Path
) -> None:
    paths = published.artifacts

    report = verify_dataset(paths.data, policy, evidence_path=paths.evidence, now=FIXED_NOW)

    assert report.verified
    assert names(report) == FOLDER_CHECKS[1:]


def test_edited_data_row_gives_output_digest_mismatch(
    published_copy: PublishedProduct, policy: Path
) -> None:
    edit_first_row(published_copy.artifacts.data, "gross_revenue", 1.0)

    report = verify(published_copy, policy)

    assert not report.verified
    assert failed_codes(report) == {ReasonCode.OUTPUT_DIGEST_MISMATCH}


def test_evidence_signed_by_a_key_the_policy_does_not_list_gives_untrusted_key(
    published_copy: PublishedProduct, policy: Path, other_keys: KeyInfo
) -> None:
    resign_evidence(
        published_copy.artifacts.evidence, lambda payload: None, other_keys.private_path
    )

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.UNTRUSTED_KEY}
    assert "signature" not in names(report)


def test_payload_edited_without_signing_again_gives_signature_invalid(
    published_copy: PublishedProduct, policy: Path
) -> None:
    def edit(document: dict[str, Any]) -> None:
        document["payload"]["runtime_invariants"][0]["description"] += " Edited."

    edit_evidence_file(published_copy.artifacts.evidence, edit)

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.SIGNATURE_INVALID}


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        pytest.param(
            setting("mart_daily_cost", "product", "name"),
            ReasonCode.WRONG_PRODUCT,
            id="wrong product",
        ),
        pytest.param(
            setting("0" * 64, "artifacts", "contract_sha256"),
            ReasonCode.CONTRACT_NOT_APPROVED,
            id="unapproved contract",
        ),
        pytest.param(
            setting(False, "static_checks", "passed"),
            ReasonCode.STATIC_CHECKS_FAILED,
            id="failed static checks",
        ),
        pytest.param(
            setting(False, "input_checks", 0, "passed"),
            ReasonCode.INPUT_CHECK_FAILED,
            id="failed input check",
        ),
        pytest.param(
            setting(False, "runtime_invariants", 0, "passed"),
            ReasonCode.INVARIANT_FAILED,
            id="failed invariant",
        ),
        pytest.param(
            lambda payload: payload["runtime_invariants"].pop(0),
            ReasonCode.MISSING_REQUIRED_INVARIANT,
            id="missing required invariant",
        ),
        pytest.param(
            fallback_provenance,
            ReasonCode.PROVENANCE_NOT_TUPLE_LEVEL,
            id="fallback provenance",
        ),
    ],
)
def test_signed_evidence_that_breaks_the_policy_gives_its_reason(
    published_copy: PublishedProduct, policy: Path, mutate: Mutate, code: ReasonCode
) -> None:
    resign_evidence(published_copy.artifacts.evidence, mutate, published_copy.keys.private_path)

    report = verify(published_copy, policy)

    assert not report.verified
    assert failed_codes(report) == {code}


def test_failed_fuzz_checks_give_fuzz_checks_failed_when_required(
    published_copy: PublishedProduct, policy: Path
) -> None:
    edit_policy(policy, require_fuzz_checks_passed=True)
    resign_evidence(
        published_copy.artifacts.evidence,
        setting(False, "fuzz_checks", "passed"),
        published_copy.keys.private_path,
    )

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.FUZZ_CHECKS_FAILED}


@pytest.mark.parametrize(
    ("required", "codes"), [(True, {ReasonCode.FUZZ_CHECKS_FAILED}), (False, set())]
)
def test_evidence_without_a_fuzz_run_fails_only_when_fuzz_checks_are_required(
    published_copy: PublishedProduct, policy: Path, required: bool, codes: set[ReasonCode]
) -> None:
    edit_policy(policy, require_fuzz_checks_passed=required)
    resign_evidence(
        published_copy.artifacts.evidence,
        setting(None, "fuzz_checks"),
        published_copy.keys.private_path,
    )

    report = verify(published_copy, policy)

    assert failed_codes(report) == codes
    assert ("fuzz_checks" in names(report)) == required


def test_checks_the_policy_does_not_require_are_not_listed(
    published_copy: PublishedProduct, policy: Path
) -> None:
    edit_policy(
        policy,
        require_static_checks_passed=False,
        require_fuzz_checks_passed=False,
        require_all_invariants_passed=False,
        required_invariant_ids=[],
        require_tuple_provenance=False,
    )

    def break_unrequired_checks(payload: dict[str, Any]) -> None:
        payload["static_checks"]["passed"] = False
        payload["fuzz_checks"]["passed"] = False
        payload["runtime_invariants"][0]["passed"] = False
        fallback_provenance(payload)

    resign_evidence(
        published_copy.artifacts.evidence,
        break_unrequired_checks,
        published_copy.keys.private_path,
    )

    report = verify(published_copy, policy)

    assert report.verified
    assert names(report) == [
        "current_run",
        "evidence",
        "key",
        "signature",
        "product",
        "contract",
        "data",
        "data",
        "output_digest",
        "provenance_digest",
        "input_checks",
        "freshness",
    ]


def test_edited_sidecar_gives_provenance_digest_mismatch(
    published_copy: PublishedProduct, policy: Path
) -> None:
    edit_first_row(published_copy.artifacts.provenance, "_prov_orders", ["o0001"])

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.PROVENANCE_DIGEST_MISMATCH}


@pytest.mark.parametrize(
    ("now", "codes"),
    [
        pytest.param(FIXED_NOW + timedelta(hours=24), set(), id="24 hours old"),
        pytest.param(
            FIXED_NOW + timedelta(hours=24, seconds=1),
            {ReasonCode.EVIDENCE_TOO_OLD},
            id="too old",
        ),
        pytest.param(FIXED_NOW - timedelta(minutes=5), set(), id="5 minutes ahead"),
        pytest.param(
            FIXED_NOW - timedelta(minutes=5, seconds=1),
            {ReasonCode.EVIDENCE_FROM_FUTURE},
            id="from the future",
        ),
    ],
)
def test_freshness_allows_max_age_hours_and_5_minutes_of_clock_skew(
    published: PublishedProduct, policy: Path, now: datetime, codes: set[ReasonCode]
) -> None:
    assert failed_codes(verify(published, policy, now)) == codes


def test_a_max_age_too_large_for_a_timedelta_still_checks_freshness(
    published: PublishedProduct, policy: Path
) -> None:
    edit_policy(policy, max_age_hours=1.0e11)

    report = verify(published, policy, FIXED_NOW + timedelta(days=3650))

    assert report.verified
    assert names(report) == FOLDER_CHECKS


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param("{not json", id="not JSON"),
        pytest.param("{}", id="no fields"),
        pytest.param("[" * 100_000, id="nested too deeply"),
    ],
)
def test_malformed_evidence_gives_malformed_evidence_and_skips_every_later_check(
    published_copy: PublishedProduct, policy: Path, contents: str
) -> None:
    published_copy.artifacts.evidence.write_text(contents, encoding="utf-8")

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.MALFORMED_EVIDENCE}
    assert names(report) == ["current_run", "evidence"]
    assert (report.evidence, report.product, report.run_id) == (None, None, None)


def test_missing_evidence_file_gives_malformed_evidence(
    published_copy: PublishedProduct, policy: Path
) -> None:
    published_copy.artifacts.evidence.unlink()

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.MALFORMED_EVIDENCE}


@pytest.mark.parametrize(
    ("file", "skipped"),
    [("data", "output_digest"), ("provenance", "provenance_digest")],
)
def test_deleted_file_gives_data_unreadable_and_skips_its_digest_check(
    published_copy: PublishedProduct, policy: Path, file: str, skipped: str
) -> None:
    getattr(published_copy.artifacts, file).unlink()

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.DATA_UNREADABLE}
    assert skipped not in names(report)


@pytest.mark.parametrize(
    "current",
    [
        pytest.param(None, id="deleted"),
        pytest.param("", id="empty"),
        pytest.param("4a1f7a8e-2a1c-4b7e-9d3f-0c5b6e7d8f90\n", id="names no run"),
    ],
)
def test_current_that_names_no_run_gives_no_current_run(
    published_copy: PublishedProduct, policy: Path, current: str | None
) -> None:
    pointer = published_copy.product_dir / "CURRENT"
    if current is None:
        pointer.unlink()
    else:
        pointer.write_text(current, encoding="ascii")

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.NO_CURRENT_RUN}
    assert names(report) == ["current_run"]
    assert report.evidence is None


def tampered_data_signed_by(product: PublishedProduct, keys: KeyInfo) -> None:
    """Edits a data row, records its new fingerprint and signs the evidence with keys."""
    edit_first_row(product.artifacts.data, "gross_revenue", 1.0)
    digest = compute_table_digest(product.artifacts.data)[1]
    mutate = setting(digest, "artifacts", "output", "logical_digest_sha256")
    resign_evidence(product.artifacts.evidence, mutate, keys.private_path)


def test_attacker_key_and_signature_give_untrusted_key_alone(
    published_copy: PublishedProduct, policy: Path, other_keys: KeyInfo
) -> None:
    tampered_data_signed_by(published_copy, other_keys)

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.UNTRUSTED_KEY}
    assert "signature" not in names(report)


def test_attacker_signature_under_the_trusted_key_id_gives_signature_invalid(
    published_copy: PublishedProduct, policy: Path, other_keys: KeyInfo
) -> None:
    tampered_data_signed_by(published_copy, other_keys)

    def trusted_key_id(document: dict[str, Any]) -> None:
        document["signature"]["key_id"] = published_copy.key_id

    edit_evidence_file(published_copy.artifacts.evidence, trusted_key_id)

    report = verify(published_copy, policy)

    assert failed_codes(report) == {ReasonCode.SIGNATURE_INVALID}


def test_file_with_several_problems_reports_all_of_them(
    published_copy: PublishedProduct, policy: Path
) -> None:
    edit_first_row(published_copy.artifacts.data, "gross_revenue", 1.0)

    def edit(document: dict[str, Any]) -> None:
        document["payload"]["product"]["name"] = "mart_daily_cost"

    edit_evidence_file(published_copy.artifacts.evidence, edit)

    report = verify(published_copy, policy, FIXED_NOW + timedelta(days=2))

    assert failed_codes(report) == {
        ReasonCode.SIGNATURE_INVALID,
        ReasonCode.WRONG_PRODUCT,
        ReasonCode.OUTPUT_DIGEST_MISMATCH,
        ReasonCode.EVIDENCE_TOO_OLD,
    }


def test_now_without_a_time_zone_raises(published: PublishedProduct, policy: Path) -> None:
    with pytest.raises(VerieltError, match="time zone"):
        verify(published, policy, FIXED_NOW.replace(tzinfo=None))


def test_data_file_without_an_evidence_file_raises(
    published: PublishedProduct, policy: Path
) -> None:
    with pytest.raises(VerieltError, match="evidence file is required"):
        verify_dataset(published.artifacts.data, policy, now=FIXED_NOW)


def test_policy_that_cannot_be_read_raises(published: PublishedProduct, tmp_path: Path) -> None:
    with pytest.raises(PolicyError, match="cannot read"):
        verify_dataset(published.product_dir, tmp_path / "missing.yaml", now=FIXED_NOW)
