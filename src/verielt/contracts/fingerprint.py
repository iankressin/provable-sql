import hashlib
from pathlib import Path

from verielt.contracts.models import DataProductContract, ReferenceEquivalenceSpec
from verielt.errors import ContractError
from verielt.evidence import canonical_payload_bytes


def contract_fingerprint(spec: DataProductContract, base_dir: Path) -> str:
    data = spec.model_dump(
        mode="json",
        by_alias=True,
        exclude={"inputs": {"__all__": {"path"}}, "transformation": {"sql_path"}},
    )
    for name, table in spec.inputs.items():
        if table.odcs is not None:
            data["inputs"][name]["odcs"]["path"] = _file_ref(base_dir, table.odcs.path)
    if spec.output.odcs is not None:
        data["output"]["odcs"]["path"] = _file_ref(base_dir, spec.output.odcs.path)
    for index, invariant in enumerate(spec.invariants):
        if isinstance(invariant, ReferenceEquivalenceSpec):
            data["invariants"][index]["reference_sql_path"] = _file_ref(
                base_dir, invariant.reference_sql_path
            )
    return hashlib.sha256(canonical_payload_bytes(data)).hexdigest()


def _file_ref(base_dir: Path, path: str) -> dict[str, str]:
    try:
        content = (base_dir / path).read_bytes()
    except OSError as exc:
        raise ContractError(f"{base_dir / path}: cannot read: {exc.strerror}") from exc
    return {"path": path, "sha256": hashlib.sha256(content).hexdigest()}
