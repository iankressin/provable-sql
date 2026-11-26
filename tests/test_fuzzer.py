import os
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings

from verielt import load_contract
from verielt.contracts import LoadedContract
from verielt.errors import ContractError
from verielt.results import CounterexampleWitness, FuzzResult
from verielt.runtime.engine import build_tables
from verielt.verification import fuzz
from verielt.verification.fuzzer import forced_cases, typed_tables
from verielt.verification.strategies import Database, database_strategy

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "ecommerce_revenue"


def example_contract(sql_name: str) -> LoadedContract:
    return load_contract(EXAMPLE / "contract.yaml", sql_override=EXAMPLE / "models" / sql_name)


def contract_with(tmp_path: Path, inputs: dict[str, Any]) -> LoadedContract:
    (tmp_path / "model.sql").write_text("SELECT 1 AS n", encoding="utf-8")
    contract = {
        "apiVersion": "verielt/v1",
        "kind": "DataProductContract",
        "metadata": {"name": "test", "version": "1", "owner": "tests"},
        "inputs": inputs,
        "transformation": {"dialect": "duckdb", "sql_path": "model.sql"},
        "output": {"grain": ["n"], "columns": {"n": {"type": "INTEGER", "nullable": False}}},
        "invariants": [],
    }
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return load_contract(path)


def column(type_name: str, nullable: bool = False) -> dict[str, Any]:
    return {"type": type_name, "nullable": nullable}


EVERY_TYPE = {
    "accounts": {
        "path": "accounts.parquet",
        "grain": ["account_id"],
        "columns": {
            "account_id": column("BIGINT"),
            "name": column("VARCHAR"),
            "opened": column("DATE"),
            "seen_at": column("TIMESTAMP", nullable=True),
            "active": column("BOOLEAN"),
            "visits": column("INTEGER"),
            "score": column("DOUBLE", nullable=True),
            "balance": column("DECIMAL(6, 2)"),
            "fee": column("DECIMAL"),
            "currency": column("VARCHAR"),
            "credit": column("DOUBLE") | {"unit_column": "currency"},
            "usd_rate": column("DOUBLE") | {"converts": {"unit_column": "currency", "to": "USD"}},
        },
    },
    "transfers": {
        "path": "transfers.parquet",
        "grain": ["transfer_id"],
        "columns": {
            "transfer_id": column("VARCHAR"),
            "account_id": column("BIGINT"),
            "amount": column("DOUBLE"),
        },
        "relationships": [
            {
                "columns": ["account_id"],
                "references": {"input": "accounts", "columns": ["account_id"]},
                "cardinality": "many_to_one",
            }
        ],
    },
}


def generated(contract: LoadedContract, examples: int = 60) -> list[Database]:
    databases: list[Database] = []

    @seed(0)
    @settings(
        max_examples=examples,
        database=None,
        deadline=None,
        phases=[Phase.generate],
        suppress_health_check=list(HealthCheck),
    )
    @given(database_strategy(contract))
    def collect(database: Database) -> None:
        databases.append(database)

    collect()
    return databases


def values(databases: list[Database], table: str, name: str) -> set[Any]:
    return {row[name] for database in databases for row in database[table]}


@pytest.fixture(scope="module")
def fanout() -> LoadedContract:
    return example_contract("buggy_fanout.sql")


@pytest.fixture(scope="module")
def fanout_result(fanout: LoadedContract) -> FuzzResult:
    return fuzz(fanout, fanout.sql_text)


@pytest.fixture(scope="module")
def witness(fanout_result: FuzzResult) -> CounterexampleWitness:
    assert fanout_result.witness is not None
    return fanout_result.witness


def test_fanout_sql_fails_with_a_witness_of_at_most_four_rows(
    fanout_result: FuzzResult, witness: CounterexampleWitness
) -> None:
    assert not fanout_result.passed
    orders, refunds = witness.inputs["orders"], witness.inputs["refunds"]
    assert len(orders) == 1
    assert len(refunds) >= 2
    assert len(orders) + len(refunds) <= 4
    assert "inv_money_conservation" in {failure.id for failure in witness.failures}


def test_fanout_witness_reads_in_small_whole_numbers(witness: CounterexampleWitness) -> None:
    amounts = [
        *(
            order[name]
            for order in witness.inputs["orders"]
            for name in ("gross_amount", "fx_rate")
        ),
        *(refund["refund_amount"] for refund in witness.inputs["refunds"]),
    ]

    assert [amount for amount in amounts if not (amount.is_integer() and 0 <= amount <= 10)] == []


@pytest.mark.perf
@pytest.mark.skipif(os.environ.get("VERIELT_PERF") != "1", reason="timing test: set VERIELT_PERF=1")
def test_fanout_witness_appears_in_under_two_seconds(fanout: LoadedContract) -> None:
    start = time.perf_counter()
    result = fuzz(fanout, fanout.sql_text)
    elapsed = time.perf_counter() - start

    assert not result.passed
    assert elapsed < 2


def test_generated_values_pass_the_simple_per_row_checks(fanout: LoadedContract) -> None:
    databases = generated(fanout)

    assert min(values(databases, "orders", "gross_amount")) >= 0
    assert min(values(databases, "orders", "fx_rate")) > 0
    assert min(values(databases, "refunds", "refund_amount")) > 0


def test_simple_per_row_checks_narrow_each_numeric_type(tmp_path: Path) -> None:
    items = {
        "path": "items.parquet",
        "grain": ["item_id"],
        "columns": {
            "item_id": column("VARCHAR"),
            "quantity": column("INTEGER"),
            "price": column("DECIMAL(6, 2)"),
            "discount": column("DOUBLE"),
            "weight": column("DOUBLE"),
        },
        "checks": [
            {"id": "quantity_positive", "sql": "quantity > 0"},
            {"id": "quantity_small", "sql": "3 >= quantity"},
            {"id": "price_positive", "sql": "0 < price"},
            {"id": "price_cents", "sql": "items.price < 0.05"},
            {"id": "discount_floor", "sql": "(discount >= -0.5)"},
            {"id": "discount_negative", "sql": "discount < 0"},
            {"id": "weight_or_quantity", "sql": "weight > 1 OR quantity > 1"},
        ],
    }

    databases = generated(contract_with(tmp_path, {"items": items}), examples=100)

    cents = {Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.04")}
    assert values(databases, "items", "quantity") == {1, 2, 3}
    assert values(databases, "items", "price") == cents
    discounts = values(databases, "items", "discount")
    assert min(discounts) >= -0.5
    assert max(discounts) < 0
    # A check that is not one comparison narrows nothing; evaluation drops its rows instead.
    assert min(values(databases, "items", "weight")) <= 1


def test_checks_that_leave_no_value_stop_the_fuzzer_before_it_starts(tmp_path: Path) -> None:
    items = {
        "path": "items.parquet",
        "grain": ["item_id"],
        "columns": {"item_id": column("VARCHAR"), "quantity": column("INTEGER")},
        "checks": [
            {"id": "above_five", "sql": "quantity > 5"},
            {"id": "below_six", "sql": "quantity < 6"},
        ],
    }
    contract = contract_with(tmp_path, {"items": items})

    with pytest.raises(ContractError, match=r"inputs\.items\.columns\.quantity: .*no value"):
        fuzz(contract, contract.sql_text)


def test_cases_are_typed_exactly_as_the_engine_types_them(tmp_path: Path) -> None:
    contract = contract_with(tmp_path, EVERY_TYPE)
    schemas = {name: table.schema for name, table in build_tables(contract.spec, {}).items()}

    for database in [*forced_cases(contract), *generated(contract, examples=15)]:
        assert typed_tables(schemas, database) == build_tables(contract.spec, database)
