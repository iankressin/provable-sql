import argparse
import random
from datetime import date, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

FX_RATES = {"USD": 1.0, "EUR": 1.08, "BRL": 0.18}
FIRST_DAY = date(2026, 10, 1)
DAYS = 30
ORDER_COUNT = 1000
REFUNDED_ORDER_COUNT = 49


def make_data(out_dir: Path, seed: int = 7, break_assumption: bool = False) -> None:
    rng = random.Random(seed)
    orders = [_order(index, rng) for index in range(ORDER_COUNT)]
    usd = {order["order_id"]: order["gross_amount"] * order["fx_rate"] for order in orders}

    first = orders[0]["order_id"]
    refunds = [
        _refund(1, first, usd[first] / 4),
        _refund(2, first, usd[first] / 4),
    ]
    others = rng.sample(sorted(usd)[1:], REFUNDED_ORDER_COUNT)
    for number, order_id in enumerate(others[:-1], start=3):
        # The 0.9 keeps the amount at or below the order's USD amount after rounding to cents.
        amount = round(rng.uniform(0.01, usd[order_id] * 0.9), 2)
        refunds.append(_refund(number, order_id, amount))
    if break_assumption:
        order_id = others[-1]
        refunds.append(_refund(51, order_id, round(usd[order_id] + 1.0, 2)))

    raw = Path(out_dir) / "data" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(orders, schema=ORDERS_SCHEMA), raw / "orders.parquet")
    pq.write_table(pa.Table.from_pylist(refunds, schema=REFUNDS_SCHEMA), raw / "refunds.parquet")


def _order(index: int, rng: random.Random) -> dict[str, object]:
    currency = rng.choice(sorted(FX_RATES))
    return {
        "order_id": f"o{index + 1:04d}",
        "order_date": FIRST_DAY + timedelta(days=index % DAYS),
        "currency": currency,
        "gross_amount": round(rng.uniform(5.0, 500.0), 2),
        "fx_rate": FX_RATES[currency],
    }


def _refund(number: int, order_id: str, amount: float) -> dict[str, object]:
    return {"refund_id": f"r{number:03d}", "order_id": order_id, "refund_amount": amount}


ORDERS_SCHEMA = pa.schema(
    [
        ("order_id", pa.string()),
        ("order_date", pa.date32()),
        ("currency", pa.string()),
        ("gross_amount", pa.float64()),
        ("fx_rate", pa.float64()),
    ]
)
REFUNDS_SCHEMA = pa.schema(
    [("refund_id", pa.string()), ("order_id", pa.string()), ("refund_amount", pa.float64())]
)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Write the example's orders and refunds.")
    parser.add_argument("out_dir", nargs="?", type=Path, default=Path(__file__).parent)
    parser.add_argument("--break-assumption", action="store_true")
    args = parser.parse_args()
    make_data(args.out_dir, break_assumption=args.break_assumption)
