import hashlib
from pathlib import Path
from typing import Any

import pytest

from verielt.contracts import ColumnSpec, DataProductContract, OutputSpec, load_contract
from verielt.static_analysis import check_sql
from verielt.static_analysis.lineage import sql_fingerprints

SEM000 = "SEM000_CHECKER_ERROR"
SEM001 = "SEM001_NON_ADDITIVE_AGG"
SEM002 = "SEM002_UNIT_MISMATCH"
SEM003 = "SEM003_UNSAFE_JOIN_FANOUT"
SEM004 = "SEM004_CROSS_JOIN"
SEM005 = "SEM005_OUTPUT_SCHEMA_MISMATCH"
SEM006 = "SEM006_UNKNOWN_INPUT"
SEM007 = "SEM007_MIXED_UNIT_AGG"

REFUND_TOTALS = (
    "WITH refund_totals AS ("
    "SELECT order_id, SUM(refund_amount) AS refund_total FROM refunds GROUP BY order_id) "
)
DAILY = "SELECT o.order_date, {amount} AS amount FROM orders o {rest} GROUP BY o.order_date"


@pytest.fixture
def example(contract_path: Path) -> DataProductContract:
    return load_contract(contract_path).spec


@pytest.fixture
def contract(example: DataProductContract) -> DataProductContract:
    return with_amount(example)


def with_amount(contract: DataProductContract, **amount: Any) -> DataProductContract:
    """Replaces the output with order_date and amount, so test queries stay short."""
    columns = {
        "order_date": ColumnSpec(type="DATE", nullable=False),
        "amount": ColumnSpec(type="DOUBLE", nullable=False, **amount),
    }
    output = OutputSpec(grain=["order_date"], columns=columns)
    return contract.model_copy(update={"output": output})


def with_flags(contract: DataProductContract, **flags: bool) -> DataProductContract:
    transformation = contract.transformation.model_copy(update=flags)
    return contract.model_copy(update={"transformation": transformation})


def with_balance(contract: DataProductContract) -> DataProductContract:
    orders = contract.inputs["orders"]
    balance = ColumnSpec(type="DOUBLE", nullable=False, unit="USD", additivity="semi_additive")
    columns = {**orders.columns, "balance": balance}
    inputs = {**contract.inputs, "orders": orders.model_copy(update={"columns": columns})}
    return contract.model_copy(update={"inputs": inputs})


def daily(amount: str, rest: str = "") -> str:
    return DAILY.format(amount=amount, rest=rest)


def rule_ids(contract: DataProductContract, sql: str) -> list[str]:
    result = check_sql(contract, sql)
    assert result.passed == (not result.violations)
    return [violation.rule_id for violation in result.violations]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (daily("SUM(o.fx_rate)"), [SEM001]),
        (daily("AVG(o.fx_rate)"), [SEM001]),
        (daily("SUM(o.balance)"), [SEM001]),
        (daily("SUM(o.gross_amount * o.fx_rate)"), []),
        (daily("AVG(o.balance)"), []),
        (daily("MAX(o.fx_rate)"), []),
    ],
    ids=["sum-rate", "avg-rate", "sum-semi", "sum-converted", "avg-semi", "max-rate"],
)
def test_sem001_non_additive_aggregate(
    contract: DataProductContract, sql: str, expected: list[str]
) -> None:
    assert rule_ids(with_balance(contract), sql) == expected


@pytest.mark.parametrize(
    ("amount", "currency", "snippet"),
    [
        ("SUM(o.gross_amount + rt.refund_total)", "EUR", "o.gross_amount + rt.refund_total"),
        ("SUM(o.gross_amount * o.fx_rate + rt.refund_total)", "EUR", None),
        (
            "SUM(o.gross_amount * o.fx_rate) + SUM(o.gross_amount)",
            "EUR",
            "SUM(o.gross_amount * o.fx_rate) + SUM(o.gross_amount)",
        ),
        (
            "SUM(COALESCE(o.gross_amount, rt.refund_total))",
            "EUR",
            "COALESCE(o.gross_amount, rt.refund_total)",
        ),
        ("SUM(COALESCE(o.gross_amount * o.fx_rate, rt.refund_total))", "EUR", None),
        ("SUM(o.gross_amount)", "EUR", "SUM(o.gross_amount) AS amount"),
        ("SUM(o.gross_amount)", "USD", None),
    ],
    ids=[
        "usd-plus-eur",
        "usd-plus-usd",
        "converted-plus-eur",
        "mixed-coalesce",
        "usd-coalesce",
        "eur-output",
        "usd-output",
    ],
)
def test_sem002_unit_mismatch(
    contract: DataProductContract, amount: str, currency: str, snippet: str | None
) -> None:
    rest = f"LEFT JOIN refund_totals rt ON rt.order_id = o.order_id WHERE o.currency = '{currency}'"
    sql = REFUND_TOTALS + daily(amount, rest)

    result = check_sql(with_amount(contract, unit="USD"), sql)

    expected = [] if snippet is None else [(SEM002, snippet)]
    assert [(item.rule_id, item.sql_snippet) for item in result.violations] == expected


@pytest.mark.parametrize("amount", ["o.gross_amount * o.fx_rate", "o.fx_rate * o.gross_amount"])
def test_sem002_converted_amount_is_in_the_target_unit(
    contract: DataProductContract, amount: str
) -> None:
    sql = daily(f"SUM({amount})")

    [violation] = check_sql(with_amount(contract, unit="EUR"), sql).violations

    assert violation.rule_id == SEM002
    assert violation.message == "output column amount is in USD, but the contract says EUR"


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (daily("SUM(o.gross_amount)"), [SEM007]),
        (daily("AVG(o.gross_amount)"), [SEM007]),
        (
            "SELECT o.order_date, SUM(o.gross_amount) AS amount FROM orders o "
            "GROUP BY o.order_date, o.currency",
            [],
        ),
        (daily("SUM(o.gross_amount)", "WHERE o.currency = 'USD'"), []),
        (daily("SUM(o.gross_amount * o.fx_rate)"), []),
        (
            "WITH t AS (SELECT o.order_date, o.currency, o.gross_amount FROM orders o) "
            "SELECT t.order_date, SUM(t.gross_amount) AS amount FROM t GROUP BY t.order_date",
            [SEM007],
        ),
        (
            "WITH t AS (SELECT o.order_date, o.currency, o.gross_amount FROM orders o) "
            "SELECT t.order_date, SUM(t.gross_amount) AS amount FROM t "
            "GROUP BY t.order_date, t.currency",
            [],
        ),
    ],
    ids=[
        "sum-unconverted",
        "avg-unconverted",
        "grouped-by-currency",
        "filtered-to-usd",
        "converted",
        "through-cte",
        "through-cte-grouped",
    ],
)
def test_sem007_mixed_unit_aggregate(
    contract: DataProductContract, sql: str, expected: list[str]
) -> None:
    assert rule_ids(contract, sql) == expected


def test_sem007_off_when_mixed_units_allowed(contract: DataProductContract) -> None:
    sql = daily("SUM(o.gross_amount)")

    assert rule_ids(with_flags(contract, allow_mixed_units=True), sql) == []


@pytest.mark.parametrize(
    "sql", ["SELEC order_date FROM orders", "SELECT 1; SELECT 2", "DELETE FROM orders"]
)
def test_sem000_unparsable_sql(contract: DataProductContract, sql: str) -> None:
    result = check_sql(contract, sql)

    assert not result.passed
    [violation] = result.violations
    assert violation.rule_id == SEM000
    assert violation.message.startswith("cannot parse the SQL: ")


def test_canonical_fingerprint_ignores_layout_comments_and_case() -> None:
    plain = b"SELECT o.order_date AS day FROM orders o"
    restyled = b"select  O.Order_Date as DAY -- the day\nfrom Orders O"
    renamed = b"SELECT o.order_date AS date FROM orders o"

    raw, canonical = sql_fingerprints(plain)

    assert raw == hashlib.sha256(plain).hexdigest()
    assert sql_fingerprints(restyled) == (hashlib.sha256(restyled).hexdigest(), canonical)
    assert sql_fingerprints(renamed)[1] != canonical
