from collections.abc import Mapping
from typing import Any, Literal, Protocol

import pyarrow as pa

from verielt.contracts import LoadedContract
from verielt.evidence import EvidenceBundle
from verielt.results import CounterexampleWitness, StrictModel


class FormalResult(StrictModel):
    status: Literal["proved", "refuted", "unknown"]
    counterexample: CounterexampleWitness | None = None
    details: dict[str, Any] = {}


class ProofArtifact(StrictModel):
    backend: str
    data: dict[str, Any]


class FormalVerifier(Protocol):
    name: str

    def check(self, contract: LoadedContract, sql: str) -> FormalResult: ...


class ProofBackend(Protocol):
    name: str

    def prove(
        self,
        contract: LoadedContract,
        sql: str,
        inputs: Mapping[str, pa.Table],
        output: pa.Table,
    ) -> ProofArtifact: ...

    def verify(self, artifact: ProofArtifact, evidence: EvidenceBundle) -> bool: ...
