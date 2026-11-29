import math
import os
import time
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import hypothesis
import pytest
import yaml
from hypothesis import HealthCheck, Phase, given, seed, settings

from verielt import load_contract
from verielt.contracts import LoadedContract
from verielt.errors import ContractError
from verielt.results import CounterexampleWitness, FuzzResult
from verielt.runtime.engine import build_tables, connect, load_tables, lock_down
from verielt.verification import check_inputs, fuzz, fuzzer
from verielt.verification.fuzzer import forced_cases, typed_tables
from verielt.verification.strategies import Database, database_strategy

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "ecommerce_revenue"
FORCED_ORDER = {
    "order_id": "a",
    "order_date": date(2026, 10, 1),
    "currency": "USD",
    "gross_amount": 1.0,
    "fx_rate": 1.0,
}


def example_contract(sql_name: str) -> LoadedContract:
    return load_contract(EXAMPLE / "contract.yaml", sql_override=EXAMPLE / "models" / sql_name)


def column(type_name: str, nullable: bool = False) -> dict[str, Any]:
    return {"type": type_name, "nullable": nullable}


def contract_with(
    tmp_path: Path,
    inputs: dict[str, Any],
    sql: str = "SELECT 1 AS n",
    output_columns: dict[str, Any] | None = None,
    invariants: list[dict[str, Any]] | None = None,
    assumptions: list[dict[str, Any]] | None = None,
) -> LoadedContract:
    (tmp_path / "model.sql").write_text(sql, encoding="utf-8")
    columns = output_columns or {"n": column("INTEGER")}
    contract = {
        "apiVersion": "verielt/v1",
        "kind": "DataProductContract",
        "metadata": {"name": "test", "version": "1", "owner": "tests"},
        "inputs": inputs,
        "assumptions": assumptions or [],
        "transformation": {"dialect": "duckdb", "sql_path": "model.sql"},
        "output": {"grain": [next(iter(columns))], "columns": columns},
        "invariants": invariants or [],
    }
    path = tmp_path / "contract.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return load_contract(path)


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


@pytest.fixture(scope="module")
def corrected() -> LoadedContract:
    return example_contract("mart_daily_revenue.sql")


@pytest.mark.parametrize("seed", [42, 1, 2])
def test_corrected_sql_passes_fifty_cases(corrected: LoadedContract, seed: int) -> None:
    result = fuzz(corrected, corrected.sql_text, seed=seed)

    assert (result.passed, result.witness, result.shrink_runs) == (True, None, 0)
    assert (result.seed, result.num_cases, result.max_shrink_runs) == (seed, 50, 500)
    assert (result.engine, result.engine_version) == ("hypothesis", hypothesis.__version__)
    # The assumption turns away the cases where an order's refunds exceed it. They run but
    # are not checked, so they do not count toward the 50.
    assert result.checked == 50
    assert result.discarded > 0


def record_cases(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Database, str]]:
    run_case = fuzzer._run_case
    cases: list[tuple[Database, str]] = []

    def recording_run_case(*args: Any) -> Any:
        case = run_case(*args)
        cases.append((args[-1], case.reached))
        return case

    monkeypatch.setattr(fuzzer, "_run_case", recording_run_case)
    return cases


def test_num_cases_counts_distinct_databases_that_reach_the_sql(
    corrected: LoadedContract, monkeypatch: pytest.MonkeyPatch
) -> None:
    cases = record_cases(monkeypatch)

    result = fuzz(corrected, corrected.sql_text)

    reached = [database for database, reached in cases if reached != "assumptions"]
    distinct: list[Database] = []
    for database in reached:
        if database not in distinct:
            distinct.append(database)
    assert result.checked == len(distinct) == len(reached) == 50
    assert result.discarded == len(cases) - len(reached) > 0


@pytest.mark.parametrize(("num_cases", "checked"), [(3, 3), (1, 2)])
def test_num_cases_counts_the_forced_cases(
    corrected: LoadedContract, monkeypatch: pytest.MonkeyPatch, num_cases: int, checked: int
) -> None:
    cases = record_cases(monkeypatch)

    result = fuzz(corrected, corrected.sql_text, num_cases=num_cases)

    # The two distinct forced cases always run, even past num_cases.
    reached = [database for database, reached in cases if reached != "assumptions"]
    assert (result.passed, result.checked, len(reached)) == (True, checked, checked)


FLAGS = {"path": "flags.parquet", "grain": ["flag"], "columns": {"flag": column("BOOLEAN")}}
NEVER = {"id": "never", "description": "No database satisfies this.", "sql": "SELECT 1"}


def test_run_out_of_new_databases_passes_with_the_true_count(tmp_path: Path) -> None:
    contract = contract_with(tmp_path, {"flags": FLAGS})

    result = fuzz(contract, contract.sql_text)

    # The grain lets a table hold [], [true], [false], [true, false] or [false, true].
    assert (result.passed, result.checked, result.discarded) == (True, 5, 0)


def test_run_whose_every_case_breaks_an_assumption_raises_with_each_count(tmp_path: Path) -> None:
    no_true_flag = {
        "id": "no_true_flag",
        "description": "No flag is true.",
        "sql": "SELECT COUNT(*) FROM flags WHERE flag",
    }
    contract = contract_with(tmp_path, {"flags": FLAGS}, assumptions=[no_true_flag, NEVER])

    # no_true_flag runs first and turns away the three tables that hold true. never turns
    # away the other two.
    with pytest.raises(
        ContractError,
        match=r"^assumptions discarded all 5 generated databases, so the fuzzer checked none "
        r"\(no_true_flag discarded 3, never discarded 2\)$",
    ):
        fuzz(contract, contract.sql_text)


def test_error_on_some_generated_databases_is_raised(
    corrected: LoadedContract, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_case = fuzzer._run_case

    def run_case_that_errors_on_three_orders(*args: Any) -> Any:
        if len(args[-1]["orders"]) >= 3:
            raise ContractError("assumption refunds_within_order: cannot run")
        return run_case(*args)

    monkeypatch.setattr(fuzzer, "_run_case", run_case_that_errors_on_three_orders)

    # find shrinks the error, and the smaller databases it tries pass. They must not reach
    # num_cases and end the search as a pass.
    with pytest.raises(ContractError, match="refunds_within_order: cannot run"):
        fuzz(corrected, corrected.sql_text, num_cases=20)


def test_same_seed_gives_an_identical_result(
    fanout: LoadedContract, fanout_result: FuzzResult
) -> None:
    assert fuzz(fanout, fanout.sql_text) == fanout_result


def test_witness_obeys_every_input_check(
    fanout: LoadedContract, witness: CounterexampleWitness
) -> None:
    with connect() as conn:
        lock_down(conn)
        load_tables(conn, build_tables(fanout.spec, witness.inputs))
        results = check_inputs(conn, fanout)

    assert [result.id for result in results if not result.passed] == []
    assert {result.kind for result in results} >= {"input_grain", "relationship", "row_check"}
    assert "refunds_within_order" in {result.id for result in results}


def test_shrink_cap_of_one_returns_a_failing_witness(
    fanout: LoadedContract, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_case = fuzzer._run_case
    failed: list[bool] = []

    def recording_run_case(*args: Any) -> Any:
        case = run_case(*args)
        failed.append(bool(case.failures))
        return case

    monkeypatch.setattr(fuzzer, "_run_case", recording_run_case)

    result = fuzz(fanout, fanout.sql_text, max_shrink_runs=1)

    assert not result.passed
    assert result.witness is not None and result.witness.failures
    # The last run rebuilds the witness. Answers from the cache ran nothing, so they are in
    # neither count.
    counted = failed[:-1]
    assert result.examples_run == len(counted)
    assert result.shrink_runs == len(counted) - (counted.index(True) + 1) == 1


def test_bug_on_an_empty_input_is_caught_by_the_forced_cases(tmp_path: Path) -> None:
    correct = (EXAMPLE / "models" / "mart_daily_revenue.sql").read_text(encoding="utf-8")
    sql_path = tmp_path / "nothing_without_refunds.sql"
    sql_path.write_text(
        f"SELECT * FROM ({correct}) WHERE EXISTS (SELECT 1 FROM refunds)", encoding="utf-8"
    )
    contract = load_contract(EXAMPLE / "contract.yaml", sql_override=sql_path)

    result = fuzz(contract, contract.sql_text)

    assert result.witness is not None
    assert result.witness.inputs == {"orders": [FORCED_ORDER], "refunds": []}
    assert result.witness.output == []
    counts = (result.examples_run, result.discarded, result.checked, result.shrink_runs)
    assert counts == (2, 0, 2, 0)


def test_forced_cases_empty_each_input_in_turn_with_the_inputs_that_reference_it(
    tmp_path: Path,
) -> None:
    def table(grain: str, columns: dict[str, Any], parent: str | None = None) -> dict[str, Any]:
        key = next(reversed(columns))
        relationship = {
            "columns": [key],
            "references": {"input": parent, "columns": [key]},
            "cardinality": "many_to_one",
        }
        return {
            "path": f"{grain}.parquet",
            "grain": [grain],
            "columns": columns,
            "relationships": [relationship] if parent else [],
        }

    rate = column("DOUBLE") | {"converts": {"unit_column": "currency", "to": "USD"}}
    inputs = {
        "regions": table("region_id", {"region_id": column("VARCHAR")}),
        "stores": table(
            "store_id", {"store_id": column("BIGINT"), "region_id": column("VARCHAR")}, "regions"
        ),
        "sales": table(
            "sale_id",
            {
                "sale_id": column("VARCHAR"),
                "amount": column("DOUBLE"),
                "store_id": column("BIGINT"),
            },
            "stores",
        ),
        "rates": table("currency", {"rate": rate, "currency": column("VARCHAR")}),
        "prices": table(
            "price_id", {"price_id": column("VARCHAR"), "currency": column("VARCHAR")}, "rates"
        ),
    }

    cases = forced_cases(contract_with(tmp_path, inputs))

    assert sorted(tuple(len(case[name]) for name in inputs) for case in cases) == [
        (0, 0, 0, 0, 0),
        (0, 0, 0, 1, 1),
        (1, 0, 0, 1, 1),
        (1, 1, 0, 1, 1),
        (1, 1, 1, 0, 0),
        (1, 1, 1, 1, 0),
    ]
    rows = {name: row for case in cases for name in inputs for row in case[name]}
    assert rows["sales"] == {"sale_id": "a", "amount": 1.0, "store_id": 1}
    assert rows["rates"] == {"rate": 1.0, "currency": "USD"}
    # On its own the price's currency would be "a"; it copies the key of its parent row.
    assert rows["prices"] == {"price_id": "a", "currency": "USD"}


def test_sql_that_fails_on_generated_data_is_a_counterexample(tmp_path: Path) -> None:
    items = {
        "path": "items.parquet",
        "grain": ["item_id"],
        "columns": {"item_id": column("VARCHAR")},
    }
    contract = contract_with(
        tmp_path,
        {"items": items},
        sql="SELECT COUNT(CAST(item_id AS BIGINT)) + 1 AS n FROM items",
        output_columns={"n": column("BIGINT")},
    )

    result = fuzz(contract, contract.sql_text)

    assert result.witness is not None
    assert result.witness.inputs == {"items": [{"item_id": "a"}]}
    # Earlier cases ran the SQL and left their rows in the output table.
    assert result.witness.output == []
    errors = {failure.id: failure.error or "" for failure in result.witness.failures}
    assert set(errors) == {"output_grain", "output_not_null", "output_types"}
    for error in errors.values():
        assert error.startswith("transformation SQL failed: Conversion Error")


def test_rows_that_break_a_per_row_check_never_reach_the_sql(tmp_path: Path) -> None:
    columns = {"item_id": column("VARCHAR"), "quantity": column("INTEGER")}
    items = {
        "path": "items.parquet",
        "grain": ["item_id"],
        "columns": columns,
        "checks": [{"id": "quantity_positive", "sql": "quantity > 0 AND quantity < 100"}],
    }
    only_checked_rows = {
        "id": "only_checked_rows",
        "description": "No output row breaks the per-row check.",
        "type": "assertion",
        "sql": "SELECT COUNT(*) FROM __output__ WHERE quantity <= 0 OR quantity >= 100",
        "expected": 0,
    }
    contract = contract_with(
        tmp_path,
        {"items": items},
        sql="SELECT item_id, quantity FROM items",
        output_columns=columns,
        invariants=[only_checked_rows],
    )

    result = fuzz(contract, contract.sql_text)

    assert result.passed
    # The check is not one comparison, so the strategy still draws rows that break it.
    assert min(values(generated(contract), "items", "quantity")) <= 0


def test_transformation_that_is_not_one_select_is_refused(fanout: LoadedContract) -> None:
    with pytest.raises(ContractError, match="must be a SELECT statement, found DELETE"):
        fuzz(fanout, "DELETE FROM orders")


def test_column_type_without_a_value_strategy_stops_the_fuzzer(tmp_path: Path) -> None:
    items = {
        "path": "items.parquet",
        "grain": ["item_id"],
        "columns": {"item_id": column("VARCHAR"), "ratio": column("FLOAT")},
    }
    contract = contract_with(tmp_path, {"items": items})

    with pytest.raises(ContractError, match=r"inputs\.items\.columns\.ratio\.type: .*FLOAT"):
        fuzz(contract, contract.sql_text)


def test_generated_values_are_finite_and_within_bounds(tmp_path: Path) -> None:
    databases = generated(contract_with(tmp_path, EVERY_TYPE), examples=100)
    accounts = [row for database in databases for row in database["accounts"]]
    assert len(accounts) > 100

    def column_values(name: str) -> set[Any]:
        return {account[name] for account in accounts}

    def all_within(name: str, low: float, high: float) -> bool:
        present = [value for value in column_values(name) if value is not None]
        return all(math.isfinite(value) and low <= value <= high for value in present)

    assert all_within("account_id", -1_000_000, 1_000_000)
    assert all_within("visits", -1_000_000, 1_000_000)
    assert all_within("score", -1e6, 1e6)
    assert all_within("credit", -1e6, 1e6)
    assert all_within("usd_rate", 1e-6, 100)
    assert all_within("balance", Decimal("-9999.99"), Decimal("9999.99"))
    assert all_within("fee", -1_000_000, 1_000_000)
    assert {value.as_tuple().exponent for value in column_values("balance")} == {-2}
    assert {value.as_tuple().exponent for value in column_values("fee")} == {-3}
    assert all(type(value) is int for value in column_values("visits"))
    assert all(
        1 <= len(name) <= 6 and set(name) <= set("abcdefghij0123456789")
        for name in column_values("name")
    )
    assert column_values("currency") == {"USD", "EUR", "BRL"}
    assert column_values("opened") == {date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 3)}
    assert column_values("seen_at") == {
        None,
        *(datetime(2026, 10, day, hour) for day in (1, 2, 3) for hour in (0, 12)),
    }
    assert column_values("active") == {True, False}
    assert None in column_values("score")
    for required in ("account_id", "name", "opened", "active", "visits", "balance", "usd_rate"):
        assert None not in column_values(required)


def test_grain_and_child_key_columns_are_never_null(tmp_path: Path) -> None:
    accounts = {
        "path": "accounts.parquet",
        "grain": ["account_id"],
        "columns": {"account_id": {"type": "BIGINT"}},
    }
    # A child key copies its parent's grain, so it holds no NULL even where nullable is true.
    transfers = EVERY_TYPE["transfers"] | {
        "columns": {
            "transfer_id": {"type": "VARCHAR"},
            "account_id": column("BIGINT", nullable=True),
        },
    }
    contract = contract_with(tmp_path, {"accounts": accounts, "transfers": transfers})

    databases = generated(contract, examples=100)

    keys = {
        "accounts.account_id": values(databases, "accounts", "account_id"),
        "transfers.transfer_id": values(databases, "transfers", "transfer_id"),
        "transfers.account_id": values(databases, "transfers", "account_id"),
    }
    assert all(found and None not in found for found in keys.values()), keys


def test_generated_rows_keep_their_grain_and_their_parents(tmp_path: Path) -> None:
    databases = generated(contract_with(tmp_path, EVERY_TYPE), examples=100)

    for database in databases:
        account_ids = [account["account_id"] for account in database["accounts"]]
        transfer_ids = [transfer["transfer_id"] for transfer in database["transfers"]]
        assert len(set(account_ids)) == len(account_ids) <= 15
        assert len(set(transfer_ids)) == len(transfer_ids) <= 15
        assert values([database], "transfers", "account_id") <= set(account_ids)
    sizes = {len(database["accounts"]) for database in databases}
    assert 0 in sizes and max(sizes) > 5
    per_account = [
        Counter(transfer["account_id"] for transfer in database["transfers"])
        for database in databases
    ]
    assert any(max(transfers.values(), default=0) > 1 for transfers in per_account)
    assert any(len(transfers) > 1 for transfers in per_account)
