from typing import Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from verielt.results import Scalar, Sha256Hex, StrictModel
from verielt.runtime.layout import PRODUCT_NAME_RULE, is_product_name

BUILT_IN_CHECK_IDS = frozenset({"output_grain", "output_not_null", "output_types", "provenance"})


def _not_built_in(value: str) -> str:
    if value in BUILT_IN_CHECK_IDS:
        raise ValueError(f"{value!r} is the ID of a built-in check")
    return value


def _product_name(value: str) -> str:
    if not is_product_name(value):
        raise ValueError(f"must be {PRODUCT_NAME_RULE}, got {value!r}")
    return value


Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
CheckId = Annotated[Identifier, AfterValidator(_not_built_in)]
Tolerance = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class MetadataSpec(StrictModel):
    name: Annotated[str, AfterValidator(_product_name)]
    version: str
    owner: str
    description: str | None = None


class ConvertsSpec(StrictModel):
    unit_column: str
    to: str


class ColumnSpec(StrictModel):
    type: str | None = None
    nullable: bool | None = None
    unit: str | None = None
    unit_column: str | None = None
    additivity: Literal["additive", "semi_additive", "non_additive"] | None = None
    converts: ConvertsSpec | None = None

    @model_validator(mode="after")
    def _one_unit_source(self) -> Self:
        if self.unit is not None and self.unit_column is not None:
            raise ValueError("set unit or unit_column, not both")
        return self


class OdcsRef(StrictModel):
    path: str
    schema_name: str | None = Field(None, alias="schema")


class ReferencesSpec(StrictModel):
    input: str
    columns: list[str]


class RelationshipSpec(StrictModel):
    columns: list[str]
    references: ReferencesSpec
    cardinality: Literal["many_to_one", "one_to_one"]


class RowCheckSpec(StrictModel):
    id: CheckId
    sql: str
    description: str | None = None


class AssumptionSpec(StrictModel):
    id: CheckId
    description: str
    sql: str


class OutputSpec(StrictModel):
    grain: list[str] | None = None
    columns: dict[str, ColumnSpec]
    odcs: OdcsRef | None = None


class TableSpec(OutputSpec):
    path: str
    relationships: list[RelationshipSpec] = []
    checks: list[RowCheckSpec] = []


class TransformationSpec(StrictModel):
    dialect: Literal["duckdb"]
    sql_path: str
    allow_fanout: bool = False
    allow_mixed_units: bool = False


class ConservationSpec(StrictModel):
    type: Literal["conservation"]
    id: CheckId
    description: str
    lhs: str
    rhs: str
    tolerance: Tolerance


class AssertionSpec(StrictModel):
    type: Literal["assertion"]
    id: CheckId
    description: str
    sql: str
    expected: Scalar


class RowPreservationSpec(StrictModel):
    type: Literal["row_preservation"]
    id: CheckId
    description: str
    input: str
    relation: Literal["eq", "le", "ge"]


class ReferenceEquivalenceSpec(StrictModel):
    type: Literal["reference_equivalence"]
    id: CheckId
    description: str
    reference_sql_path: str
    tolerance: Tolerance


InvariantSpec = Annotated[
    ConservationSpec | AssertionSpec | RowPreservationSpec | ReferenceEquivalenceSpec,
    Field(discriminator="type"),
]


class DataProductContract(StrictModel):
    apiVersion: Literal["verielt/v1"]
    kind: Literal["DataProductContract"]
    metadata: MetadataSpec
    inputs: dict[Identifier, TableSpec]
    assumptions: list[AssumptionSpec] = []
    transformation: TransformationSpec
    output: OutputSpec
    invariants: list[InvariantSpec]


class TrustedKey(StrictModel):
    key_id: Sha256Hex
    public_key_path: str


class Requirements(StrictModel):
    require_static_checks_passed: bool = True
    require_fuzz_checks_passed: bool = False
    require_all_invariants_passed: bool = True
    required_invariant_ids: list[str] = []
    require_tuple_provenance: bool = True
    max_age_hours: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 24


class ConsumerTrustPolicy(StrictModel):
    apiVersion: Literal["verielt/v1"]
    kind: Literal["ConsumerTrustPolicy"]
    product_name: str
    approved_contract_sha256: Annotated[list[Sha256Hex], Field(min_length=1)]
    trusted_keys: list[TrustedKey]
    requirements: Requirements
