import os
import re
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

from verielt.errors import VerieltError

CURRENT = "CURRENT"
RUNS = "runs"
STAGING = ".staging"
# A product name becomes a folder and file names, so only plain characters are allowed.
_PRODUCT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
PRODUCT_NAME_RULE = "1 to 128 letters, digits, '.', '_' or '-', starting with a letter or digit"


def is_product_name(name: str) -> bool:
    return _PRODUCT_NAME.fullmatch(name) is not None


@dataclass(frozen=True)
class ArtifactPaths:
    data: Path
    provenance: Path
    evidence: Path


def product_dir(publish_dir: Path, product: str) -> Path:
    """The product's folder, which must sit directly under the publish folder."""
    if not is_product_name(product):
        raise VerieltError(f"product name {product!r} must be {PRODUCT_NAME_RULE}")
    publish_dir = Path(publish_dir)
    folder = publish_dir / product
    if folder.resolve().parent != publish_dir.resolve():
        raise VerieltError(f"{folder}: resolves to {folder.resolve()}, outside {publish_dir}")
    return folder


def new_staging_dir(product_dir: Path) -> tuple[str, Path]:
    run_id = str(uuid.uuid4())
    staging = Path(product_dir) / STAGING / run_id
    staging.mkdir(parents=True)
    return run_id, staging


def promote(product_dir: Path, run_id: str) -> Path:
    """Moves a staged run into runs/ and points CURRENT at it.

    Each step reaches the disk before the next starts, so after a crash CURRENT never names a
    run whose files are not there.
    """
    product_dir = Path(product_dir)
    staging = product_dir / STAGING / run_id
    run_dir = product_dir / RUNS / run_id
    for path in sorted(staging.rglob("*")):
        _fsync(path)
    _fsync(staging)
    run_dir.parent.mkdir(exist_ok=True)
    staging.rename(run_dir)
    _fsync(run_dir.parent)
    _fsync(product_dir)
    # One pointer file per run, so two runs promoting at once cannot write the same file.
    pointer = product_dir / f"{CURRENT}.{run_id}.tmp"
    try:
        fd = os.open(pointer, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o666)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(run_id + "\n")
            handle.flush()
            os.fsync(fd)
        os.replace(pointer, product_dir / CURRENT)
    except OSError:
        pointer.unlink(missing_ok=True)
        raise
    _fsync(product_dir)
    return run_dir


def _fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def resolve_current(product_dir: Path) -> Path:
    current = Path(product_dir) / CURRENT
    try:
        run_id = current.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise VerieltError(f"{current}: cannot read the live run ID: {exc}") from exc
    if not run_id:
        raise VerieltError(f"{current}: empty; no run is live")
    run_dir = Path(product_dir) / RUNS / run_id
    if not _is_run_id(run_id) or not run_dir.is_dir():
        raise VerieltError(f"{current}: names {run_id!r}, which is not a published run")
    return run_dir


def run_artifacts(run_dir: Path, product: str) -> ArtifactPaths:
    run_dir = Path(run_dir)
    data = run_dir / f"{product}.parquet"
    return ArtifactPaths(data, _sidecar(data), run_dir / f"{product}.evidence.json")


def resolve_target(target: Path, evidence_path: Path | None) -> ArtifactPaths:
    target = Path(target)
    if target.is_dir():
        paths = run_artifacts(resolve_current(target), target.resolve().name)
        return paths if evidence_path is None else replace(paths, evidence=Path(evidence_path))
    if evidence_path is None:
        raise VerieltError(f"{target}: not a product folder, so an evidence file is required")
    return ArtifactPaths(target, _sidecar(target), Path(evidence_path))


def _sidecar(data: Path) -> Path:
    return data.with_name(f"{data.stem}.provenance.parquet")


def _is_run_id(text: str) -> bool:
    try:
        parsed = uuid.UUID(text)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == text
