import os
import time
from pathlib import Path

import pytest

from verielt import load_contract
from verielt.contracts import LoadedContract
from verielt.verification import fuzz


@pytest.fixture
def fanout(example_dir: Path, contract_path: Path) -> LoadedContract:
    return load_contract(contract_path, sql_override=example_dir / "models" / "buggy_fanout.sql")


def test_fanout_sql_fails_with_a_witness_of_at_most_four_rows(fanout: LoadedContract) -> None:
    result = fuzz(fanout, fanout.sql_text)

    assert not result.passed
    assert result.witness is not None
    orders, refunds = result.witness.inputs["orders"], result.witness.inputs["refunds"]
    assert len(orders) == 1
    assert len(refunds) >= 2
    assert len(orders) + len(refunds) <= 4
    assert "inv_money_conservation" in {failure.id for failure in result.witness.failures}


@pytest.mark.perf
@pytest.mark.skipif(os.environ.get("VERIELT_PERF") != "1", reason="timing test: set VERIELT_PERF=1")
def test_fanout_witness_appears_in_under_two_seconds(fanout: LoadedContract) -> None:
    start = time.perf_counter()
    result = fuzz(fanout, fanout.sql_text)
    elapsed = time.perf_counter() - start

    assert not result.passed
    assert elapsed < 2
