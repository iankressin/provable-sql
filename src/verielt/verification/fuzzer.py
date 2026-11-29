import json
import random
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import Literal

import duckdb
import hypothesis
import pyarrow as pa
from hypothesis import HealthCheck, Phase, find, settings
from hypothesis.errors import NoSuchExample

from verielt.contracts import LoadedContract
from verielt.errors import ContractError
from verielt.results import CheckResult, CounterexampleWitness, FuzzResult
from verielt.runtime.engine import (
    build_tables,
    connect,
    fetch_arrow,
    load_tables,
    lock_down,
    run_into,
)
from verielt.verification.input_checks import (
    broken_assumption,
    drop_rows_failing_row_checks,
    relationship_order,
)
from verielt.verification.invariants import OUTPUT_TABLE, evaluate_invariants, invariant_checks
from verielt.verification.strategies import (
    Database,
    database_strategy,
    input_domains,
    with_parent_keys,
)

MAX_SHRINK_RUNS = 500
# find gives up after this many cases for each database num_cases asks it to check.
SEARCH_BUDGET = 10


@dataclass(frozen=True)
class _Case:
    reached: Literal["assumptions", "sql", "checks"]
    failures: list[CheckResult]
    broken_assumption: str | None = None


class _Enough(BaseException):
    """Ends find once num_cases databases have reached the SQL.

    Hypothesis lets a BaseException other than SystemExit and GeneratorExit through, as it
    does KeyboardInterrupt, so find stops instead of reading this as a failure.
    """


@dataclass
class _Search:
    run_case: Callable[[Database], _Case]
    num_cases: int
    max_shrink_runs: int
    results: dict[str, bool] = field(default_factory=dict)
    examples_run: int = 0
    discarded_by: Counter[str] = field(default_factory=Counter)
    shrink_runs: int = 0
    failed: bool = False
    errored: bool = False

    @property
    def discarded(self) -> int:
        return self.discarded_by.total()

    @property
    def checked(self) -> int:
        return self.examples_run - self.discarded

    def fails(self, database: Database) -> bool:
        key = json.dumps(database, sort_keys=True, default=str)
        # The cache answers before the cap can: Hypothesis replays the example it settles on,
        # and a "no" for a case that failed earlier makes find raise FlakyFailure.
        if key in self.results:
            return self.results[key]
        if self.failed:
            if self.shrink_runs >= self.max_shrink_runs:
                return False
            self.shrink_runs += 1
        try:
            case = self.run_case(database)
        except Exception:
            # find shrinks an error as it does a failure, and then raises it.
            self.errored = True
            raise
        self.examples_run += 1
        if case.broken_assumption is not None:
            self.discarded_by[case.broken_assumption] += 1
        self.results[key] = bool(case.failures)
        self.failed = self.failed or bool(case.failures)
        return bool(case.failures)

    def condition(self, database: Database) -> bool:
        # Hypothesis counts repeats and discards toward max_examples, so the search counts
        # checked databases and stops itself. Marking repeats invalid with assume would give a
        # database two answers, and find raises FlakyFailure when shrinking re-runs a case and
        # gets the other one.
        if not (self.failed or self.errored) and self.checked >= self.num_cases:
            raise _Enough
        return self.fails(database)


def fuzz(
    contract: LoadedContract,
    sql: str,
    num_cases: int = 50,
    seed: int = 42,
    max_shrink_runs: int = MAX_SHRINK_RUNS,
) -> FuzzResult:
    strategy = database_strategy(contract)
    schemas = {name: table.schema for name, table in build_tables(contract.spec, {}).items()}
    with connect() as conn:
        lock_down(conn)
        run_case = partial(_run_case, conn, contract, sql, schemas)
        search = _Search(run_case, num_cases, max_shrink_runs)
        forced = (database for database in forced_cases(contract) if search.fails(database))
        example = next(forced, None)
        if example is None:
            example = _find(strategy, search, seed)
        if search.checked == 0:
            breakdown = ", ".join(
                f"{assumption} discarded {count}"
                for assumption, count in search.discarded_by.most_common()
            )
            # A pass would rest on no database, and a failure needs a witness that reached the SQL.
            raise ContractError(
                f"assumptions discarded all {search.discarded} generated databases, "
                f"so the fuzzer checked none ({breakdown})"
            )
        witness = None if example is None else _witness(conn, contract, run_case(example))
    return FuzzResult(
        passed=witness is None,
        engine="hypothesis",
        engine_version=hypothesis.__version__,
        seed=seed,
        num_cases=num_cases,
        examples_run=search.examples_run,
        discarded=search.discarded,
        checked=search.checked,
        max_shrink_runs=max_shrink_runs,
        shrink_runs=search.shrink_runs,
        witness=witness,
    )


def forced_cases(contract: LoadedContract) -> list[Database]:
    order = relationship_order(contract.spec)
    forced_rows = {
        name: {column: domain.forced for column, domain in domains.items()}
        for name, domains in input_domains(contract).items()
    }

    def one_row_each(empty: set[str]) -> Database:
        database: Database = {}
        for name in order:
            table = contract.spec.inputs[name]
            parents = [
                database[relationship.references.input] for relationship in table.relationships
            ]
            if name in empty or not all(parents):
                database[name] = []
                continue
            first_rows = [rows[0] for rows in parents]
            database[name] = [with_parent_keys(table, forced_rows[name], first_rows)]
        return database

    return [one_row_each(empty) for empty in (set(order), *({name} for name in order))]


def _find(
    strategy: hypothesis.strategies.SearchStrategy[Database],
    search: _Search,
    seed: int,
) -> Database | None:
    search_settings = settings(
        max_examples=SEARCH_BUDGET * search.num_cases,
        database=None,
        deadline=None,
        phases=[Phase.generate, Phase.shrink],
        suppress_health_check=[
            HealthCheck.too_slow,
            HealthCheck.data_too_large,
            HealthCheck.large_base_example,
        ],
    )
    try:
        return find(
            strategy, search.condition, settings=search_settings, random=random.Random(seed)
        )
    except (NoSuchExample, _Enough):
        return None


def typed_tables(schemas: Mapping[str, pa.Schema], database: Database) -> dict[str, pa.Table]:
    # build_tables opens a DuckDB connection on every call, about 10 ms and half the cost of a
    # case. Its schemas, read once, type every case the same way.
    return {
        name: pa.Table.from_pylist(database[name], schema=schema)
        for name, schema in schemas.items()
    }


def _run_case(
    conn: duckdb.DuckDBPyConnection,
    contract: LoadedContract,
    sql: str,
    schemas: Mapping[str, pa.Schema],
    database: Database,
) -> _Case:
    load_tables(conn, typed_tables(schemas, database))
    drop_rows_failing_row_checks(conn, contract)
    broken = broken_assumption(conn, contract)
    if broken is not None:
        return _Case("assumptions", [], broken)
    try:
        run_into(conn, sql, OUTPUT_TABLE)
    except duckdb.Error as exc:
        error = f"transformation SQL failed: {exc}"
        return _Case("sql", [check.fail(error) for check in invariant_checks(contract)])
    results = evaluate_invariants(conn, contract)
    return _Case("checks", [result for result in results if not result.passed])


def _witness(
    conn: duckdb.DuckDBPyConnection, contract: LoadedContract, case: _Case
) -> CounterexampleWitness:
    return CounterexampleWitness(
        inputs={name: fetch_arrow(conn, name).to_pylist() for name in contract.spec.inputs},
        # After a failed transformation the connection still holds an earlier case's output.
        output=fetch_arrow(conn, OUTPUT_TABLE).to_pylist() if case.reached == "checks" else [],
        failures=case.failures,
    )
