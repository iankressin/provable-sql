"""Scores verielt against the eval suites.

A suite is a folder under `evals/suites/` with a `contract.yaml` and a `cases/` folder. A case is
two files: `<id>.sql`, the query, and `<id>.yaml`, which says whether the query is correct or buggy
and pins what verielt reports for it. `python -m evals` measures every case, prints one row for
each, and exits 1 when a measurement differs from its pin. So a change to what verielt blocks shows
up as a changed pin in the same pull request.

Exit codes: 0 every measurement matches its pin, 1 one differs, 2 a suite or a case cannot be read.
"""

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from verielt import check_sql, fuzz, load_contract
from verielt.contracts import LoadedContract
from verielt.errors import VerieltError, field_path

SUITES = Path(__file__).parent / "suites"

Truth = Literal["buggy", "correct"]


class EvalError(Exception):
    """A suite or case file the scorer cannot read. main prints it and exits 2."""


@dataclass(frozen=True)
class Verdict:
    """What verielt reports for one query: the static rules that fire, and the checks the fuzzer's
    counterexample breaks. Two empty lists mean verielt lets the query run."""

    static: list[str]
    fuzz: list[str]

    @property
    def blocks(self) -> bool:
        return bool(self.static or self.fuzz)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    truth: Truth
    bug: str | None = None
    static: list[str]
    fuzz: list[str]

    @model_validator(mode="after")
    def _only_a_buggy_case_names_a_bug(self) -> Self:
        if (self.truth == "buggy") != bool(self.bug and self.bug.strip()):
            raise ValueError("a buggy case says what the bug is in `bug`; a correct case has none")
        return self

    @property
    def pinned(self) -> Verdict:
        return Verdict(self.static, self.fuzz)


@dataclass(frozen=True)
class Row:
    suite: str
    case: str
    truth: Truth
    pinned: Verdict
    measured: Verdict

    @property
    def result(self) -> str:
        if self.truth == "buggy":
            return "caught" if self.measured.blocks else "missed"
        return "blocked" if self.measured.blocks else "allowed"

    @property
    def mismatches(self) -> list[str]:
        layers = (
            ("static", self.pinned.static, self.measured.static),
            ("fuzz", self.pinned.fuzz, self.measured.fuzz),
        )
        return [
            f"{self.suite}/{self.case}: {layer} pinned {_listed(pinned)}, "
            f"measured {_listed(measured)}"
            for layer, pinned, measured in layers
            if pinned != measured
        ]


def measure(contract: LoadedContract, sql: str) -> Verdict:
    """Both layers, each on its own. run_pipeline stops at the first that blocks, but a bug that two
    layers catch stays caught when one of them regresses, and the pins should show which."""
    static = [violation.rule_id for violation in check_sql(contract.spec, sql).violations]
    witness = fuzz(contract, sql).witness
    return Verdict(static, [] if witness is None else [failure.id for failure in witness.failures])


def read_case(path: Path) -> Case:
    try:
        return Case.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as error:
        raise EvalError(f"{path}: not valid YAML: {' '.join(str(error).split())}") from error
    except ValidationError as error:
        problems = "; ".join(f"{field_path(e['loc'])}: {e['msg']}" for e in error.errors())
        raise EvalError(f"{path}: {problems}") from error


def read_cases(suite: Path) -> list[tuple[str, Case, str]]:
    """Each case's id, pin and SQL. A file without its pair is an error, not a skip: a case the
    scorer passes over is a case nobody checks."""
    folder = suite / "cases"
    pins = {path.stem: path for path in folder.glob("*.yaml")}
    queries = {path.stem: path for path in folder.glob("*.sql")}
    if not pins and not queries:
        raise EvalError(f"{folder} holds no case")
    unpaired = sorted(pins.keys() ^ queries.keys())
    if unpaired:
        raise EvalError(
            f"{folder}: a case is <id>.sql with <id>.yaml, and these have only one: "
            f"{', '.join(unpaired)}"
        )
    return [
        (case_id, read_case(pins[case_id]), queries[case_id].read_text(encoding="utf-8"))
        for case_id in sorted(pins)
    ]


def score(suites: Path = SUITES) -> list[Row]:
    folders = sorted(path for path in suites.iterdir() if path.is_dir()) if suites.is_dir() else []
    if not folders:
        raise EvalError(f"{suites} holds no suite")
    rows = []
    for folder in folders:
        cases = read_cases(folder)
        try:
            contract = load_contract(folder / "contract.yaml")
            rows += [
                Row(folder.name, case_id, case.truth, case.pinned, measure(contract, sql))
                for case_id, case, sql in cases
            ]
        except VerieltError as error:
            # A contract that does not load, or one whose assumptions leave the fuzzer no database.
            raise EvalError(f"{folder.name}: {error}") from error
    return rows


def render(rows: list[Row]) -> str:
    table = [("suite", "case", "truth", "static", "fuzz", "result")]
    table += [
        (
            row.suite,
            row.case,
            row.truth,
            _listed(row.measured.static),
            _listed(row.measured.fuzz),
            row.result,
        )
        for row in rows
    ]
    widths = [max(len(line[column]) for line in table) for column in range(len(table[0]))]
    lines = [
        "  ".join(cell.ljust(width) for cell, width in zip(line, widths, strict=True)).rstrip()
        for line in table
    ]
    buggy = [row for row in rows if row.truth == "buggy"]
    correct = [row for row in rows if row.truth == "correct"]
    lines += [
        "",
        f"bugs caught: {sum(row.measured.blocks for row in buggy)} of {len(buggy)}",
        f"correct SQL wrongly blocked: {sum(row.measured.blocks for row in correct)} "
        f"of {len(correct)}",
    ]
    mismatches = [line for row in rows for line in row.mismatches]
    if mismatches:
        lines += ["", "measurements that differ from their pins:", *mismatches]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    parser.add_argument(
        "suites", nargs="?", type=Path, default=SUITES, help="the folder of suites to score"
    )
    args = parser.parse_args(argv)
    try:
        rows = score(args.suites)
    except EvalError as error:
        print(f"evals: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(render(rows))
    return 1 if any(row.mismatches for row in rows) else 0


def _listed(ids: list[str]) -> str:
    return ", ".join(ids) or "-"
