import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ValidationError

from verielt.contracts.fingerprint import contract_fingerprint
from verielt.contracts.models import (
    ColumnSpec,
    ConsumerTrustPolicy,
    DataProductContract,
    OutputSpec,
    ReferenceEquivalenceSpec,
    Requirements,
    RowPreservationSpec,
    TrustedKey,
)
from verielt.contracts.odcs import load_odcs_table
from verielt.errors import ContractError, KeyFileError, PolicyError, VerieltError
from verielt.runtime.attestation import key_id_for, load_public_key
from verielt.runtime.engine import normalize_type


@dataclass(frozen=True)
class LoadedContract:
    spec: DataProductContract
    base_dir: Path
    sql_path: Path
    sql_bytes: bytes
    sql_text: str
    reference_sql: dict[str, str]
    fingerprint: str

    def input_path(self, name: str) -> Path:
        return (self.base_dir / self.spec.inputs[name].path).resolve()


@dataclass(frozen=True)
class LoadedPolicy:
    spec: ConsumerTrustPolicy
    keys: dict[str, Ed25519PublicKey]


def load_contract(path: Path, sql_override: Path | None = None) -> LoadedContract:
    source = Path(path).resolve()
    base_dir = source.parent
    spec = _parse(DataProductContract, _read_yaml(source, ContractError), source, ContractError)
    spec = _grain_not_null(_merge_odcs(spec, base_dir, source), source)
    for rule in CONTRACT_RULES:
        rule(spec, source)
    if sql_override is None:
        sql_path = (base_dir / spec.transformation.sql_path).resolve()
        sql_bytes, sql_text = _read_file(sql_path, source, "transformation.sql_path")
    else:
        sql_path = Path(sql_override).resolve()
        sql_bytes, sql_text = _read_file(sql_path, source, "sql_override")
    reference_sql = {
        invariant.id: _read_file(
            base_dir / invariant.reference_sql_path,
            source,
            f"invariants[{index}].reference_sql_path",
        )[1]
        for index, invariant in enumerate(spec.invariants)
        if isinstance(invariant, ReferenceEquivalenceSpec)
    }
    return LoadedContract(
        spec=spec,
        base_dir=base_dir,
        sql_path=sql_path,
        sql_bytes=sql_bytes,
        sql_text=sql_text,
        reference_sql=reference_sql,
        fingerprint=contract_fingerprint(spec, base_dir),
    )


def load_policy(path: Path) -> LoadedPolicy:
    source = Path(path).resolve()
    spec = _parse(ConsumerTrustPolicy, _read_yaml(source, PolicyError), source, PolicyError)
    keys: dict[str, Ed25519PublicKey] = {}
    for index, trusted in enumerate(spec.trusted_keys):
        field = f"trusted_keys[{index}]"
        try:
            key = load_public_key(source.parent / trusted.public_key_path)
        except KeyFileError as exc:
            raise KeyFileError.at(source, f"{field}.public_key_path", str(exc)) from exc
        actual = key_id_for(key)
        if actual != trusted.key_id:
            raise PolicyError.at(
                source,
                f"{field}.key_id",
                f"does not match {trusted.public_key_path}, whose key ID is {actual}",
            )
        keys[trusted.key_id] = key
    return LoadedPolicy(spec=spec, keys=keys)


def write_policy(product: str, contract_path: Path, public_key_path: Path, out_path: Path) -> Path:
    out_path = Path(out_path).resolve()
    contract = load_contract(contract_path)
    if product != contract.spec.metadata.name:
        raise PolicyError.at(
            Path(contract_path).resolve(),
            "metadata.name",
            f"is {contract.spec.metadata.name!r}, but the policy names product {product!r}",
        )
    public_key_path = Path(public_key_path).resolve()
    policy = ConsumerTrustPolicy(
        apiVersion="verielt/v1",
        kind="ConsumerTrustPolicy",
        product_name=product,
        approved_contract_sha256=[contract.fingerprint],
        trusted_keys=[
            TrustedKey(
                key_id=key_id_for(load_public_key(public_key_path)),
                public_key_path=os.path.relpath(public_key_path, out_path.parent),
            )
        ],
        requirements=Requirements(
            required_invariant_ids=[invariant.id for invariant in contract.spec.invariants]
        ),
    )
    try:
        # Outside the inner try: mkdir raises FileExistsError too, when a parent is a file.
        out_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with out_path.open("x", encoding="utf-8") as handle:
                yaml.safe_dump(policy.model_dump(mode="json"), handle, sort_keys=False)
        except FileExistsError as exc:
            raise PolicyError(f"{out_path}: already exists; refusing to overwrite") from exc
    except OSError as exc:
        raise PolicyError(f"{out_path}: cannot write the policy: {exc}") from exc
    return out_path


def _read_yaml(path: Path, error: type[VerieltError]) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise error(f"{path}: cannot read: {exc.strerror}") from exc
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise error(f"{path}: not valid YAML: {exc}") from exc


def _parse[M: BaseModel](model: type[M], data: Any, source: Path, error: type[VerieltError]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise error.from_validation(source, exc) from exc


def _read_file(path: Path, source: Path, field: str) -> tuple[bytes, str]:
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ContractError.at(source, field, f"cannot read {path}: {exc.strerror}") from exc
    try:
        return content, content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError.at(source, field, f"{path} is not UTF-8 text") from exc


def _normalized_type(column: ColumnSpec, source: Path, field: str) -> str:
    if column.type is None:
        raise ContractError.at(
            source, f"{field}.type", "required unless the column comes from an ODCS file"
        )
    try:
        return normalize_type(column.type)
    except ContractError as exc:
        raise ContractError.at(source, f"{field}.type", str(exc)) from exc


def _merge_odcs(spec: DataProductContract, base_dir: Path, source: Path) -> DataProductContract:
    inputs = {
        name: _merge_table(table, f"inputs.{name}", base_dir, source)
        for name, table in spec.inputs.items()
    }
    output = _merge_table(spec.output, "output", base_dir, source)
    return spec.model_copy(update={"inputs": inputs, "output": output})


def _merge_table[T: OutputSpec](table: T, field: str, base_dir: Path, source: Path) -> T:
    if table.odcs is None:
        return table
    odcs_path = (base_dir / table.odcs.path).resolve()
    if not odcs_path.is_file():
        raise ContractError.at(source, f"{field}.odcs.path", f"file not found: {odcs_path}")
    imported = load_odcs_table(odcs_path, table.odcs.schema_name)
    columns = dict(imported.columns)
    for name, column in table.columns.items():
        column_field = f"{field}.columns.{name}"
        base = imported.columns.get(name)
        if base is None:
            raise ContractError.at(source, column_field, f"not a column in {odcs_path}")
        if column.type is not None:
            declared = _normalized_type(column, source, column_field)
            if declared != _normalized_type(base, odcs_path, f"properties[{name}]"):
                raise ContractError.at(
                    source,
                    f"{column_field}.type",
                    f"{column.type} differs from {base.type} in {odcs_path}",
                )
        if column.nullable is not None and column.nullable != base.nullable:
            raise ContractError.at(
                source,
                f"{column_field}.nullable",
                f"{column.nullable} contradicts required: {not base.nullable} in {odcs_path}",
            )
        columns[name] = base.model_copy(
            update={
                "unit": column.unit,
                "unit_column": column.unit_column,
                "additivity": column.additivity,
                "converts": column.converts,
            }
        )
    if table.grain is not None and imported.grain and table.grain != imported.grain:
        raise ContractError.at(
            source, f"{field}.grain", f"{table.grain} differs from {imported.grain} in {odcs_path}"
        )
    return table.model_copy(
        update={"columns": columns, "grain": table.grain or imported.grain or None}
    )


def _grain_not_null(spec: DataProductContract, source: Path) -> DataProductContract:
    inputs = {
        name: _table_grain_not_null(table, f"inputs.{name}", source)
        for name, table in spec.inputs.items()
    }
    output = _table_grain_not_null(spec.output, "output", source)
    return spec.model_copy(update={"inputs": inputs, "output": output})


def _table_grain_not_null[T: OutputSpec](table: T, field: str, source: Path) -> T:
    columns = dict(table.columns)
    for name, column in table.columns.items():
        if name not in (table.grain or []):
            continue
        if column.nullable:
            origin = f" (required: false in {table.odcs.path})" if table.odcs else ""
            raise ContractError.at(
                source,
                f"{field}.columns.{name}.nullable",
                f"is true{origin}, but {name} is in the grain, and a grain column cannot hold NULL",
            )
        columns[name] = column.model_copy(update={"nullable": False})
    return table.model_copy(update={"columns": columns})


def _tables(spec: DataProductContract) -> Iterator[tuple[str, OutputSpec]]:
    for name, table in spec.inputs.items():
        yield f"inputs.{name}", table
    yield "output", spec.output


def _input_names_distinct(spec: DataProductContract, source: Path) -> None:
    first_use: dict[str, str] = {}
    for name in spec.inputs:
        if name.startswith("__"):
            raise ContractError.at(
                source, f"inputs.{name}", "names starting with __ are reserved for verielt's tables"
            )
        other = first_use.setdefault(name.lower(), name)
        if other != name:
            raise ContractError.at(
                source,
                f"inputs.{name}",
                f"clashes with input {other!r}; DuckDB table names ignore case",
            )


def _column_types(spec: DataProductContract, source: Path) -> None:
    for field, table in _tables(spec):
        for name, column in table.columns.items():
            _normalized_type(column, source, f"{field}.columns.{name}")
            if column.nullable is None:
                raise ContractError.at(
                    source,
                    f"{field}.columns.{name}.nullable",
                    "required unless the column is in the grain or comes from an ODCS file",
                )


def _grain_declared(spec: DataProductContract, source: Path) -> None:
    for field, table in _tables(spec):
        if not table.grain:
            raise ContractError.at(
                source, f"{field}.grain", "required, here or as primaryKey in the ODCS file"
            )


def _grain_columns_exist(spec: DataProductContract, source: Path) -> None:
    for field, table in _tables(spec):
        for index, column in enumerate(table.grain or []):
            if column not in table.columns:
                raise ContractError.at(
                    source, f"{field}.grain[{index}]", f"{column!r} is not in columns"
                )


def _unit_columns_in_table(spec: DataProductContract, source: Path) -> None:
    for field, table in _tables(spec):
        for name, column in table.columns.items():
            references = {
                "unit_column": column.unit_column,
                "converts.unit_column": column.converts.unit_column if column.converts else None,
            }
            for attribute, target in references.items():
                if target is not None and target not in table.columns:
                    raise ContractError.at(
                        source,
                        f"{field}.columns.{name}.{attribute}",
                        f"{target!r} is not a column of the same table",
                    )


def _relationship_targets(spec: DataProductContract, source: Path) -> None:
    for name, table in spec.inputs.items():
        for index, relationship in enumerate(table.relationships):
            field = f"inputs.{name}.relationships[{index}]"
            references = relationship.references
            target = spec.inputs.get(references.input)
            if target is None:
                raise ContractError.at(
                    source, f"{field}.references.input", f"no input named {references.input!r}"
                )
            if sorted(references.columns) != sorted(target.grain or []):
                raise ContractError.at(
                    source,
                    f"{field}.references.columns",
                    f"must be exactly the grain of {references.input}, {target.grain}",
                )
            if len(relationship.columns) != len(references.columns):
                raise ContractError.at(
                    source, f"{field}.columns", "must pair one to one with references.columns"
                )
            for position, column in enumerate(relationship.columns):
                if column not in table.columns:
                    raise ContractError.at(
                        source, f"{field}.columns[{position}]", f"{column!r} is not in columns"
                    )


def _relationship_types(spec: DataProductContract, source: Path) -> None:
    for name, table in spec.inputs.items():
        for index, relationship in enumerate(table.relationships):
            field = f"inputs.{name}.relationships[{index}]"
            target_name = relationship.references.input
            target = spec.inputs[target_name]
            pairs = zip(relationship.columns, relationship.references.columns, strict=True)
            for position, (child, parent) in enumerate(pairs):
                child_type = _normalized_type(
                    table.columns[child], source, f"inputs.{name}.columns.{child}"
                )
                parent_type = _normalized_type(
                    target.columns[parent], source, f"inputs.{target_name}.columns.{parent}"
                )
                if child_type != parent_type:
                    raise ContractError.at(
                        source,
                        f"{field}.columns[{position}]",
                        f"{child} is {child_type} but {target_name}.{parent} is {parent_type}",
                    )


def _relationships_acyclic(spec: DataProductContract, source: Path) -> None:
    sorter: TopologicalSorter[str] = TopologicalSorter()
    for name, table in spec.inputs.items():
        sorter.add(name, *(relationship.references.input for relationship in table.relationships))
    try:
        sorter.prepare()
    except CycleError as exc:
        cycle: list[str] = exc.args[1]
        raise ContractError.at(
            source,
            f"inputs.{cycle[0]}.relationships",
            f"relationships form a cycle: {' -> '.join(cycle)}",
        ) from exc


def _ids_unique(spec: DataProductContract, source: Path) -> None:
    declared = [
        *(
            (f"inputs.{name}.checks[{index}].id", check.id)
            for name, table in spec.inputs.items()
            for index, check in enumerate(table.checks)
        ),
        *((f"assumptions[{index}].id", item.id) for index, item in enumerate(spec.assumptions)),
        *((f"invariants[{index}].id", item.id) for index, item in enumerate(spec.invariants)),
    ]
    first_use: dict[str, str] = {}
    for field, check_id in declared:
        if check_id in first_use:
            raise ContractError.at(
                source, field, f"{check_id!r} is already used at {first_use[check_id]}"
            )
        first_use[check_id] = field


def _row_preservation_inputs_exist(spec: DataProductContract, source: Path) -> None:
    for index, invariant in enumerate(spec.invariants):
        if isinstance(invariant, RowPreservationSpec) and invariant.input not in spec.inputs:
            raise ContractError.at(
                source, f"invariants[{index}].input", f"no input named {invariant.input!r}"
            )


CONTRACT_RULES: tuple[Callable[[DataProductContract, Path], None], ...] = (
    _input_names_distinct,
    _column_types,
    _grain_declared,
    _grain_columns_exist,
    _unit_columns_in_table,
    _relationship_targets,
    _relationship_types,
    _relationships_acyclic,
    _ids_unique,
    _row_preservation_inputs_exist,
)
