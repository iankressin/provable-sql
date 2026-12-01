import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from evals import scorer
from evals.scorer import Row, Verdict

NOTHING = Verdict([], [])
BLOCKED = Verdict(["SEM003_UNSAFE_JOIN_FANOUT"], [])


@pytest.fixture
def cases(tmp_path: Path) -> Path:
    """The real suite cut to three cases: the two queries its contract names, and one bug."""
    suite = tmp_path / "ecommerce_revenue"
    shutil.copytree(scorer.SUITES / "ecommerce_revenue", suite)
    for extra in ("sum_fx_rate", "unit_mix", "unconverted_currency"):
        (suite / "cases" / f"{extra}.sql").unlink()
        (suite / "cases" / f"{extra}.yaml").unlink()
    return suite / "cases"


def rewrite(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")


def test_a_pin_that_differs_from_the_measurement_fails_the_run(
    cases: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rewrite(cases / "fanout.yaml", "static: [SEM003_UNSAFE_JOIN_FANOUT]", "static: []")

    assert scorer.main([str(cases.parents[1])]) == 1
    assert (
        "ecommerce_revenue/fanout: static pinned -, measured SEM003_UNSAFE_JOIN_FANOUT"
        in capsys.readouterr().out
    )


def test_the_summary_counts_what_was_measured_against_the_truth() -> None:
    rows = [
        Row("s", "caught", "buggy", BLOCKED, BLOCKED),
        Row("s", "caught_by_the_fuzzer_alone", "buggy", NOTHING, Verdict([], ["inv_total"])),
        Row("s", "missed", "buggy", NOTHING, NOTHING),
        Row("s", "false_alarm", "correct", NOTHING, BLOCKED),
        Row("s", "allowed", "correct", NOTHING, NOTHING),
    ]

    out = scorer.render(rows)

    assert [row.result for row in rows] == ["caught", "caught", "missed", "blocked", "allowed"]
    assert "bugs caught: 2 of 3" in out
    assert "correct SQL wrongly blocked: 1 of 2" in out


@pytest.mark.parametrize(
    ("damage", "named"),
    [
        pytest.param(lambda cases: (cases / "fanout.yaml").unlink(), "fanout", id="query, no pin"),
        pytest.param(lambda cases: (cases / "fanout.sql").unlink(), "fanout", id="pin, no query"),
        pytest.param(
            lambda cases: rewrite(
                cases / "fanout.yaml", "truth: buggy", "truth: buggy\nskip: true"
            ),
            "fanout.yaml",
            id="unknown key",
        ),
        pytest.param(
            lambda cases: rewrite(cases / "fanout.yaml", "truth: buggy", "truth: correct"),
            "fanout.yaml",
            id="correct case that names a bug",
        ),
        pytest.param(lambda cases: shutil.rmtree(cases.parent), "holds no suite", id="no suite"),
    ],
)
def test_a_suite_the_scorer_cannot_read_stops_the_run(
    cases: Path, capsys: pytest.CaptureFixture[str], damage: Callable[[Path], None], named: str
) -> None:
    damage(cases)

    assert scorer.main([str(cases.parents[1])]) == 2
    assert named in capsys.readouterr().err
