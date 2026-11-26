from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from verielt.contracts.models import ColumnSpec
from verielt.errors import ContractError
from verielt.runtime.engine import normalize_type

LOGICAL_TYPES = {
    "string": "VARCHAR",
    "integer": "BIGINT",
    "number": "DOUBLE",
    "boolean": "BOOLEAN",
    "date": "DATE",
    "timestamp": "TIMESTAMP",
}


def _v3(value: str) -> str:
    if not value.startswith("v3."):
        raise ValueError(f"{value!r} is not an ODCS v3 version")
    return value


class _OdcsModel(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Property(_OdcsModel):
    name: str
    logicalType: str | None = None
    physicalType: str | None = None
    required: bool | None = None
    primaryKey: bool = False
    primaryKeyPosition: int | None = None


class _Schema(_OdcsModel):
    name: str
    properties: list[_Property] = []


class _Document(_OdcsModel):
    apiVersion: Annotated[str, AfterValidator(_v3)]
    kind: Literal["DataContract"]
    schemas: list[_Schema] = Field(alias="schema")


@dataclass(frozen=True)
class ImportedTable:
    columns: dict[str, ColumnSpec]
    grain: list[str]


def load_odcs_table(path: Path, schema_name: str | None) -> ImportedTable:
    schema = _select_schema(_read_document(path), path, schema_name)
    columns: dict[str, ColumnSpec] = {}
    for prop in schema.properties:
        field = f"schema[{schema.name}].properties[{prop.name}]"
        # A primary key that leaves `required` out cannot hold NULL, as in SQL.
        required = prop.primaryKey if prop.required is None else prop.required
        columns[prop.name] = ColumnSpec(type=_column_type(prop, path, field), nullable=not required)
    keyed = sorted(
        (prop for prop in schema.properties if prop.primaryKey),
        key=lambda prop: (prop.primaryKeyPosition is None, prop.primaryKeyPosition or 0),
    )
    return ImportedTable(columns=columns, grain=[prop.name for prop in keyed])


def _read_document(path: Path) -> _Document:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ContractError(f"{path}: cannot read ODCS file: {exc.strerror}") from exc
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ContractError(f"{path}: not valid YAML: {exc}") from exc
    try:
        return _Document.model_validate(data)
    except ValidationError as exc:
        raise ContractError.from_validation(path, exc) from exc


def _select_schema(document: _Document, path: Path, schema_name: str | None) -> _Schema:
    if schema_name is None:
        if len(document.schemas) != 1:
            names = [schema.name for schema in document.schemas]
            raise ContractError.at(
                path, "schema", f"has {len(names)} entries {names}; name one with odcs.schema"
            )
        return document.schemas[0]
    for schema in document.schemas:
        if schema.name == schema_name:
            return schema
    raise ContractError.at(path, "schema", f"no entry named {schema_name!r}")


def _column_type(prop: _Property, path: Path, field: str) -> str:
    if prop.logicalType is not None and prop.logicalType not in LOGICAL_TYPES:
        raise ContractError.at(
            path,
            f"{field}.logicalType",
            f"unknown logical type {prop.logicalType!r}; known: {sorted(LOGICAL_TYPES)}",
        )
    declared = prop.physicalType
    if declared is None and prop.logicalType is not None:
        declared = LOGICAL_TYPES[prop.logicalType]
    if declared is None:
        raise ContractError.at(path, field, "has neither physicalType nor logicalType")
    try:
        normalize_type(declared)
    except ContractError as exc:
        raise ContractError.at(path, f"{field}.physicalType", str(exc)) from exc
    return declared
