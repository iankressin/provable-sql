from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, FiniteFloat, StringConstraints, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Scalar = int | FiniteFloat | str | bool

CheckKind = Literal[
    "input_schema",
    "input_grain",
    "input_not_null",
    "relationship",
    "row_check",
    "assumption",
    "output_grain",
    "output_not_null",
    "output_types",
    "conservation",
    "assertion",
    "row_preservation",
    "reference_equivalence",
    "provenance",
]


class Severity(StrEnum):
    ERROR = "ERROR"
    WARNING = "WARNING"


class SemanticViolation(StrictModel):
    rule_id: str
    severity: Severity
    message: str
    sql_snippet: str | None


class StaticCheckResult(StrictModel):
    passed: bool
    violations: list[SemanticViolation]


class CheckResult(StrictModel):
    id: str
    kind: CheckKind
    description: str | None
    passed: bool
    lhs: FiniteFloat | None
    rhs: FiniteFloat | None
    delta: FiniteFloat | None
    tolerance: FiniteFloat | None
    observed: Scalar | None
    expected: Scalar | None
    error: str | None

    @model_validator(mode="after")
    def _error_fails(self) -> Self:
        if self.error is not None and self.passed:
            raise ValueError("a check that recorded an error cannot pass")
        return self


class CounterexampleWitness(StrictModel):
    inputs: dict[str, list[dict[str, Any]]]
    output: list[dict[str, Any]]
    failures: list[CheckResult]


class FuzzSummary(StrictModel):
    passed: bool
    engine: Literal["hypothesis"]
    engine_version: str
    seed: int
    num_cases: int
    examples_run: int
    discarded: int
    checked: int
    max_shrink_runs: int
    shrink_runs: int


class FuzzResult(FuzzSummary):
    witness: CounterexampleWitness | None

    @model_validator(mode="after")
    def _witness_iff_failed(self) -> Self:
        if self.passed != (self.witness is None):
            raise ValueError("a failed fuzz run has a witness and a passed one has none")
        return self
