import hashlib
from pathlib import Path
from typing import Any

import pytest

from verielt.contracts import ColumnSpec, DataProductContract, OutputSpec, TableSpec, load_contract
from verielt.static_analysis import check_sql, semantic_checker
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
DAILY = "SELECT o.order_date, {amount} AS amount FROM {source} o {rest} GROUP BY o.order_date"
FANOUT = "JOIN refunds r ON r.order_id = o.order_id"
REVERSED = "FROM refunds r JOIN orders o ON o.order_id = r.order_id"
TO_CUSTOMERS = "JOIN customers c ON c.customer_id = o.customer_id"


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


def with_customers(contract: DataProductContract) -> DataProductContract:
    customer_id = ColumnSpec(type="VARCHAR", nullable=False)
    credit_limit = ColumnSpec(type="DOUBLE", nullable=False, unit="USD", additivity="additive")
    customers = TableSpec(
        path="./data/raw/customers.parquet",
        grain=["customer_id"],
        columns={"customer_id": customer_id, "credit_limit": credit_limit},
    )
    orders = contract.inputs["orders"]
    columns = {**orders.columns, "customer_id": customer_id}
    inputs = {
        **contract.inputs,
        "orders": orders.model_copy(update={"columns": columns}),
        "customers": customers,
    }
    return contract.model_copy(update={"inputs": inputs})


def daily(amount: str, rest: str = "", source: str = "orders") -> str:
    return DAILY.format(amount=amount, rest=rest, source=source)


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
        (daily("SUM(o.gross_amount * o.fx_rate)", FANOUT), [SEM003]),
        (daily("SUM(r.refund_amount)", FANOUT), []),
        (
            REFUND_TOTALS
            + daily(
                "SUM(o.gross_amount * o.fx_rate)",
                "LEFT JOIN refund_totals rt ON rt.order_id = o.order_id",
            ),
            [],
        ),
        (
            REFUND_TOTALS
            + daily("SUM(o.gross_amount * o.fx_rate)", "JOIN refund_totals rt USING (order_id)"),
            [],
        ),
        (
            "WITH refunded AS (SELECT DISTINCT order_id FROM refunds) "
            + daily(
                "SUM(o.gross_amount * o.fx_rate)", "JOIN refunded d ON d.order_id = o.order_id"
            ),
            [],
        ),
        (daily("COUNT(*)", FANOUT), [SEM003]),
        (daily("MIN(o.gross_amount * o.fx_rate)", FANOUT), []),
        (daily("MAX(o.gross_amount * o.fx_rate)", FANOUT), []),
        (daily("COUNT(DISTINCT o.order_id)", FANOUT), []),
        (
            "SELECT o.order_date, SUM(r.refund_amount) AS amount FROM refunds r "
            "JOIN orders o ON o.order_id = r.order_id "
            "JOIN refunds r2 ON r2.order_id = o.order_id GROUP BY o.order_date",
            [SEM003],
        ),
        (
            f"SELECT MIN(o.order_date) AS order_date, SUM(r.refund_amount) AS amount {REVERSED}",
            [],
        ),
        (
            "SELECT r.order_id AS order_date, SUM(r2.refund_amount) AS amount FROM refunds r "
            "JOIN refunds r2 ON r2.order_id = r.order_id GROUP BY r.order_id",
            [SEM003],
        ),
        (
            daily(
                "SUM(o2.gross_amount * o2.fx_rate)",
                f"{FANOUT} JOIN orders o2 ON o2.order_id = o.order_id",
            ),
            [SEM003],
        ),
    ],
    ids=[
        "sum-order-amounts",
        "sum-refund-amounts",
        "pre-aggregated-cte",
        "pre-aggregated-cte-using",
        "distinct-cte",
        "count-star",
        "min",
        "max",
        "count-distinct",
        "chain-sums-earlier-side",
        "reversed-sum-earlier-side",
        "self-join-sums-later-side",
        "chain-sums-a-covered-side-after-a-fanout",
    ],
)
def test_sem003_unsafe_join_fanout(
    contract: DataProductContract, sql: str, expected: list[str]
) -> None:
    assert rule_ids(contract, sql) == expected


@pytest.mark.parametrize(
    ("amount", "expected"),
    [("SUM(c.credit_limit)", [SEM003]), ("SUM(r.refund_amount)", [])],
    ids=["sum-after-a-fanned-out-join", "sum-a-covered-side"],
)
def test_sem003_unsafe_join_fanout_in_a_chain(
    contract: DataProductContract, amount: str, expected: list[str]
) -> None:
    sql = daily(amount, f"{FANOUT} {TO_CUSTOMERS}")

    assert rule_ids(with_customers(contract), sql) == expected


def test_sem003_reports_the_join_and_the_uncovered_grain(contract: DataProductContract) -> None:
    [violation] = check_sql(contract, daily("SUM(o.gross_amount * o.fx_rate)", FANOUT)).violations

    assert violation.sql_snippet == "JOIN refunds AS r ON r.order_id = o.order_id"
    assert "does not cover its grain [refund_id]" in violation.message


def test_sem003_off_when_fanout_allowed(contract: DataProductContract) -> None:
    sql = daily("SUM(o.gross_amount * o.fx_rate)", FANOUT)

    assert rule_ids(with_flags(contract, allow_fanout=True), sql) == []


USD = "WITH usd AS (SELECT * FROM orders WHERE currency = 'USD')"
# SELECT * keeps refund_id, the grain of refunds, beside the order_id that QUALIFY makes a key.
LATEST_REFUND = (
    "WITH latest AS (SELECT * FROM refunds "
    "QUALIFY ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY refund_id) = 1)"
)
STAGED_NET_REVENUE = (
    "SELECT o.order_date, MIN(o.gross_amount) AS gross_revenue, "
    "SUM(r.refund_amount) AS total_refunds, 0.0 AS net_revenue {joined} GROUP BY o.order_date"
)


@pytest.mark.parametrize(
    "joined",
    [
        "FROM usd o JOIN refunds r ON r.order_id = o.order_id",
        "FROM refunds r JOIN usd o ON o.order_id = r.order_id",
    ],
    ids=["staging-first", "staging-second"],
)
def test_sem003_staging_cte_keeps_the_grain_of_its_source(
    example: DataProductContract, joined: str
) -> None:
    sql = f"{USD} {STAGED_NET_REVENUE.format(joined=joined)}"

    assert rule_ids(example, sql) == []


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            daily("SUM(r.refund_amount)", FANOUT, "(SELECT * FROM orders WHERE currency = 'USD')"),
            [],
        ),
        (
            f"{USD}, busy AS (SELECT order_id, order_date FROM usd "
            "QUALIFY COUNT(*) OVER (PARTITION BY order_date) > 1) "
            + daily("SUM(r.refund_amount)", FANOUT, "busy"),
            [],
        ),
        (
            "WITH usd AS (SELECT order_id AS id, order_date FROM orders WHERE currency = 'USD') "
            + daily("SUM(r.refund_amount)", "JOIN refunds r ON r.order_id = o.id", "usd"),
            [],
        ),
        (
            "WITH dated AS (SELECT customer_id, order_date FROM orders) "
            + daily("SUM(c.credit_limit)", TO_CUSTOMERS, "dated"),
            [SEM003],
        ),
        (f"{USD} " + daily("SUM(o.gross_amount * o.fx_rate)", FANOUT, "usd"), [SEM003]),
        (
            "WITH twice AS (SELECT o.*, UNNEST([1, 2]) AS copy FROM orders o) "
            + daily("SUM(r.refund_amount)", FANOUT, "twice"),
            [SEM003],
        ),
        (
            "WITH long AS (SELECT * FROM orders "
            "UNPIVOT (figure FOR measure IN (gross_amount, fx_rate))) "
            + daily("SUM(r.refund_amount)", FANOUT, "long"),
            [SEM003],
        ),
        (
            LATEST_REFUND
            + daily("SUM(o.gross_amount * o.fx_rate)", "JOIN latest r ON r.order_id = o.order_id"),
            [],
        ),
        (
            LATEST_REFUND
            + ", kept AS (SELECT order_id, refund_amount FROM latest) "
            + daily("SUM(o.gross_amount * o.fx_rate)", "JOIN kept r ON r.order_id = o.order_id"),
            [],
        ),
    ],
    ids=[
        "subquery",
        "two-levels",
        "renamed-grain-column",
        "dropped-grain-column",
        "sums-the-staged-side",
        "unnest-in-projection",
        "unpivot",
        "deduplicated-beside-source-grain",
        "deduplicated-then-source-grain-dropped",
    ],
)
def test_sem003_staging_scope_grain(
    contract: DataProductContract, sql: str, expected: list[str]
) -> None:
    assert rule_ids(with_customers(contract), sql) == expected


JOINED = (
    "WITH joined AS ("
    "SELECT o.order_date, o.gross_amount * o.fx_rate AS usd, r.refund_amount "
    f"FROM orders o {FANOUT})"
)
REVERSED_JOINED = (
    "WITH joined AS ("
    f"SELECT o.order_date, o.gross_amount * o.fx_rate AS usd, r.refund_amount {REVERSED})"
)
NET_REVENUE_OF_JOINED = (
    " SELECT order_date, SUM(usd) AS gross_revenue, "
    "SUM(refund_amount) AS total_refunds, SUM(usd) - SUM(refund_amount) AS net_revenue "
    "FROM joined GROUP BY order_date"
)
NET_REVENUE = JOINED + NET_REVENUE_OF_JOINED
REVERSED_NET_REVENUE = (
    "SELECT o.order_date, SUM(o.gross_amount * o.fx_rate) AS gross_revenue, "
    "SUM(r.refund_amount) AS total_refunds, "
    f"SUM(o.gross_amount * o.fx_rate) - SUM(r.refund_amount) AS net_revenue {REVERSED} "
    "GROUP BY o.order_date"
)
PER_ORDER = (
    "WITH per_order AS ("
    "SELECT o.order_id, o.order_date, o.gross_amount * o.fx_rate AS usd, "
    f"SUM(r.refund_amount) AS refunded FROM orders o {FANOUT} "
    "GROUP BY o.order_id, o.order_date, o.gross_amount, o.fx_rate) "
)
REFUNDED_ORDERS = (
    "WITH refunded AS ("
    "SELECT DISTINCT o.order_id, o.order_date, o.gross_amount * o.fx_rate AS usd "
    f"FROM orders o {FANOUT}) "
)


def outer(amount: str, source: str = "joined") -> str:
    return f"SELECT order_date, {amount} AS amount FROM {source} GROUP BY order_date"


def test_sem003_reports_a_join_repeated_in_an_earlier_scope(example: DataProductContract) -> None:
    result = check_sql(example, NET_REVENUE)

    assert [(item.rule_id, item.sql_snippet) for item in result.violations] == [
        (SEM003, "JOIN refunds AS r ON r.order_id = o.order_id")
    ]


@pytest.mark.parametrize(
    "sql",
    [REVERSED_NET_REVENUE, REVERSED_JOINED + NET_REVENUE_OF_JOINED],
    ids=["one-scope", "across-scopes"],
)
def test_sem003_reports_the_later_side_repeating(example: DataProductContract, sql: str) -> None:
    [violation] = check_sql(example, sql).violations

    assert violation.rule_id == SEM003
    assert violation.sql_snippet == "JOIN orders AS o ON o.order_id = r.order_id"
    assert "of r does not cover its grain [refund_id], so rows of o can repeat" in (
        violation.message
    )


def test_sem003_across_scopes_off_when_fanout_allowed(example: DataProductContract) -> None:
    assert rule_ids(with_flags(example, allow_fanout=True), NET_REVENUE) == []


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            JOINED + ", kept AS (SELECT order_date, usd FROM joined) " + outer("SUM(usd)", "kept"),
            [SEM003],
        ),
        (JOINED + " " + outer("COUNT(*)"), [SEM003]),
        (
            JOINED
            + ", ranked AS (SELECT order_date, usd, MIN(usd) OVER (PARTITION BY order_date) AS low "
            "FROM joined) " + outer("SUM(usd)", "ranked"),
            [SEM003],
        ),
        (JOINED + " " + outer("SUM(refund_amount)"), []),
        (JOINED + " " + outer("MIN(usd)"), []),
        (JOINED + " " + outer("COUNT(DISTINCT refund_amount)"), []),
        (PER_ORDER + outer("SUM(usd - refunded)", "per_order"), []),
        (REFUNDED_ORDERS + outer("SUM(usd)", "refunded"), []),
    ],
    ids=[
        "two-levels",
        "count-star",
        "through-window",
        "sum-refund-amounts",
        "min",
        "count-distinct",
        "grouped-per-order",
        "distinct",
    ],
)
def test_sem003_unsafe_join_fanout_across_scopes(
    contract: DataProductContract, sql: str, expected: list[str]
) -> None:
    assert rule_ids(contract, sql) == expected


@pytest.mark.parametrize(
    ("joined", "expected"),
    [
        ("FROM orders o CROSS JOIN refunds r", [SEM004]),
        ("FROM orders o JOIN refunds r", [SEM004]),
        ("FROM orders o, refunds r WHERE r.refund_amount > 0", [SEM004]),
        ("FROM orders o, refunds r WHERE r.order_id = o.order_id", []),
    ],
    ids=["cross-join", "join-without-on", "comma-without-equality", "comma-with-equality"],
)
def test_sem004_cross_join(contract: DataProductContract, joined: str, expected: list[str]) -> None:
    sql = f"SELECT o.order_date, r.refund_amount AS amount {joined}"

    assert rule_ids(contract, sql) == expected


@pytest.mark.parametrize(
    ("sql", "expected", "names"),
    [
        (
            "SELECT o.order_date, o.fx_rate AS amount, o.currency FROM orders o",
            [SEM005],
            "extra currency",
        ),
        ("SELECT o.order_date FROM orders o", [SEM005], "missing amount"),
        ("SELECT o.order_date, o.fx_rate AS amount FROM orders o", [], ""),
        (
            "WITH t AS (SELECT o.order_date, o.fx_rate AS amount FROM orders o) SELECT * FROM t",
            [],
            "",
        ),
    ],
    ids=["extra", "missing", "exact", "star-over-cte"],
)
def test_sem005_output_schema_mismatch(
    contract: DataProductContract, sql: str, expected: list[str], names: str
) -> None:
    result = check_sql(contract, sql)

    assert [violation.rule_id for violation in result.violations] == expected
    assert all(names in violation.message for violation in result.violations)


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("SELECT c.order_date, c.amount FROM customers c", [SEM006]),
        ("SELECT t.order_date, t.amount FROM read_csv('/tmp/orders.csv') AS t", [SEM006]),
        (
            "WITH daily AS (SELECT o.order_date, o.fx_rate AS amount FROM orders o) "
            "SELECT d.order_date, d.amount FROM daily d",
            [],
        ),
    ],
    ids=["unknown-table", "table-function", "cte-name"],
)
def test_sem006_unknown_input(contract: DataProductContract, sql: str, expected: list[str]) -> None:
    assert rule_ids(contract, sql) == expected


def test_sem006_names_the_table(contract: DataProductContract) -> None:
    [violation] = check_sql(contract, "SELECT c.order_date, c.amount FROM customers c").violations

    assert violation.message == "reads customers, which is neither a contract input nor a CTE"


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
        (
            "WITH t AS (SELECT o.order_date, o.currency AS cur, o.gross_amount FROM orders o) "
            "SELECT t.order_date, SUM(t.gross_amount) AS amount FROM t "
            "GROUP BY t.order_date, t.cur",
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
        "through-cte-grouped-by-renamed-currency",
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


def test_sem000_a_rule_that_raises_does_not_stop_the_others(
    contract: DataProductContract, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cross_join(context: semantic_checker.Context) -> list[Any]:
        raise RuntimeError("boom")

    rules = tuple(
        cross_join if rule is semantic_checker.cross_join else rule
        for rule in semantic_checker.RULES
    )
    monkeypatch.setattr(semantic_checker, "RULES", rules)

    result = check_sql(contract, "SELECT c.order_date, c.amount FROM customers c")

    assert not result.passed
    assert [(item.rule_id, item.message) for item in result.violations] == [
        (SEM000, "cross_join failed: RuntimeError: boom"),
        (SEM006, "reads customers, which is neither a contract input nor a CTE"),
    ]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("mart_daily_revenue.sql", []),
        ("ref_daily_revenue.sql", []),
        ("buggy_fanout.sql", [SEM003]),
        ("buggy_sum_fx_rate.sql", [SEM001, SEM007]),
        ("buggy_unit_mix.sql", [SEM002]),
        ("buggy_unconverted_currency.sql", [SEM007]),
    ],
)
def test_example_models(
    example: DataProductContract, contract_path: Path, model: str, expected: list[str]
) -> None:
    sql = (contract_path.parent / "models" / model).read_text(encoding="utf-8")

    assert rule_ids(example, sql) == expected


def test_canonical_fingerprint_ignores_layout_comments_and_case() -> None:
    plain = b"SELECT o.order_date AS day FROM orders o"
    restyled = b"select  O.Order_Date as DAY -- the day\nfrom Orders O"
    renamed = b"SELECT o.order_date AS date FROM orders o"

    raw, canonical = sql_fingerprints(plain)

    assert raw == hashlib.sha256(plain).hexdigest()
    assert sql_fingerprints(restyled) == (hashlib.sha256(restyled).hexdigest(), canonical)
    assert sql_fingerprints(renamed)[1] != canonical
