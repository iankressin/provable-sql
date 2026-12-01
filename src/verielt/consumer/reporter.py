import hashlib
import shlex
from datetime import UTC, datetime
from pathlib import Path

from jinja2 import Environment, PackageLoader

from verielt.consumer.verifier import VerificationReport, verify_dataset
from verielt.errors import VerieltError
from verielt.runtime.layout import resolve_target


def render_card(
    target: Path,
    policy_path: Path,
    out_path: Path,
    evidence_path: Path | None = None,
    now: datetime | None = None,
) -> VerificationReport:
    """Verifies a published dataset and writes a one-page HTML summary, replacing out_path."""
    moment = datetime.now(UTC) if now is None else now
    report = verify_dataset(target, policy_path, evidence_path, moment)
    # select_autoescape() would not escape a .html.j2 file, and descriptions are untrusted text.
    environment = Environment(loader=PackageLoader("verielt", "templates"), autoescape=True)
    signed = report.evidence is not None
    # A failed key or signature check means nobody the policy trusts signed the evidence.
    trusted = all(item.passed for item in report.items if item.name in ("key", "signature"))
    page = environment.get_template("verification_card.html.j2").render(
        report=report,
        trusted=trusted,
        checked_at=f"{moment.astimezone(UTC):%Y-%m-%dT%H:%M:%SZ}",
        command=_verify_command(target, policy_path, evidence_path),
        evidence_sha256=_evidence_sha256(target, evidence_path) if signed else None,
    )
    out_path = Path(out_path)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # The evidence can hold a lone surrogate, which UTF-8 cannot encode.
        out_path.write_text(page, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise VerieltError(f"{out_path}: cannot write the card: {exc}") from exc
    return report


def _verify_command(target: Path, policy_path: Path, evidence_path: Path | None) -> str:
    command = ["verielt", "verify", str(target), "--policy", str(policy_path)]
    if evidence_path is not None:
        command += ["--evidence", str(evidence_path)]
    return shlex.join(command)


def _evidence_sha256(target: Path, evidence_path: Path | None) -> str:
    try:
        path = resolve_target(target, evidence_path).evidence
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, VerieltError) as exc:
        return f"cannot read the evidence file: {exc}"
