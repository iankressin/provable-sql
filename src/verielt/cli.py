"""The verielt command line: it parses arguments, prints results and sets the exit code."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from verielt.consumer import render_card, replay, trace_output_row, verify_dataset
from verielt.contracts import load_contract, write_policy
from verielt.errors import VerieltError
from verielt.results import CheckResult, CounterexampleWitness, SemanticViolation
from verielt.runtime import generate_keypair
from verielt.runtime.wap_runner import run_pipeline
from verielt.static_analysis import check_sql
from verielt.verification import fuzz


class _Commands(TyperGroup):
    def invoke(self, ctx: Any) -> Any:
        try:
            return super().invoke(ctx)
        except VerieltError as exc:
            _say(f"error: {exc}", stderr=True)
            raise typer.Exit(1) from exc


# Typer's own traceback printer is off, so a bug shows Python's plain traceback.
app = typer.Typer(
    cls=_Commands,
    help="Check, run, sign and verify SQL data products.",
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_enable=False,
)

ContractArgument = Annotated[Path, typer.Argument(metavar="CONTRACT", help="Contract YAML file.")]
TargetArgument = Annotated[
    Path,
    typer.Argument(
        metavar="TARGET", help="Product folder, or a published Parquet file with --evidence."
    ),
]
SqlOption = Annotated[
    Path | None, typer.Option("--sql", help="SQL file to use instead of the contract's.")
]
PolicyOption = Annotated[Path, typer.Option("--policy", help="Consumer trust policy.")]
EvidenceOption = Annotated[
    Path | None, typer.Option("--evidence", help="Evidence file to use instead of TARGET's.")
]


@app.command("init-keys")
def init_keys(
    out: Annotated[Path, typer.Option("--out", help="Folder for the key pair.")],
) -> None:
    """Write a new key pair and print its key ID."""
    keys = generate_keypair(out)
    _say(f"key ID: {keys.key_id}")
    _say(f"private key: {keys.private_path}")
    _say(f"public key: {keys.public_path}")


@app.command("init-policy")
def init_policy(
    product: Annotated[str, typer.Option("--product", help="Product the policy is for.")],
    contract: Annotated[Path, typer.Option("--contract", help="Contract to approve.")],
    key: Annotated[Path, typer.Option("--key", help="Producer's public key.")],
    out: Annotated[Path, typer.Option("--out", help="Policy file to write.")],
) -> None:
    """Write a policy that trusts one key and approves the contract as it is now."""
    _say(f"wrote {write_policy(product, contract, key, out)}")


@app.command()
def check(
    contract: ContractArgument,
    sql: SqlOption = None,
    fuzz_cases: Annotated[
        int, typer.Option("--fuzz-cases", min=1, help="Databases the fuzzer checks.")
    ] = 50,
    seed: Annotated[int, typer.Option("--seed", help="Seed of the fuzzer.")] = 42,
) -> None:
    """Check the SQL without reading data: static checks, then the fuzzer."""
    loaded = load_contract(contract, sql_override=sql)
    static = check_sql(loaded.spec, loaded.sql_text)
    _print_violations(static.violations)
    _say(f"static checks {'passed' if static.passed else 'failed'}")
    fuzzed = fuzz(loaded, loaded.sql_text, fuzz_cases, seed)
    outcome = "passed" if fuzzed.passed else "failed"
    _say(f"fuzzer {outcome}: {fuzzed.checked} databases checked, seed {fuzzed.seed}")
    if fuzzed.witness is not None:
        _print_witness(fuzzed.witness)
    if not (static.passed and fuzzed.passed):
        raise typer.Exit(1)


@app.command()
def run(
    contract: ContractArgument,
    publish_dir: Annotated[Path, typer.Option("--publish-dir", help="Folder to publish into.")],
    key: Annotated[Path, typer.Option("--key", help="Producer's private key.")],
    sql: SqlOption = None,
    no_fuzz: Annotated[bool, typer.Option("--no-fuzz", help="Skip the fuzzer.")] = False,
) -> None:
    """Check, run, audit, sign and publish the data product."""
    result = run_pipeline(contract, publish_dir, key, sql_path=sql, run_fuzzer=not no_fuzz)
    _say(result.status)
    _print_violations(result.static.violations)
    if result.run_dir is not None:
        _say(f"run folder: {result.run_dir}")
        return
    if result.fuzz is not None and result.fuzz.witness is not None:
        _print_witness(result.fuzz.witness)
    if result.stage is not None:
        _say(f"failed stage: {result.stage}")
    if result.error is not None:
        _say(f"error: {result.error}")
    _print_failures([c for c in [*result.input_checks, *result.invariants] if not c.passed])
    if result.staging_dir is not None:
        _say(f"files kept in: {result.staging_dir}")
    raise typer.Exit(1)


@app.command()
def verify(
    target: TargetArgument,
    policy: PolicyOption,
    evidence: EvidenceOption = None,
) -> None:
    """Check a published dataset against a trust policy before using it."""
    report = verify_dataset(target, policy, evidence)
    for item in report.items:
        status = "ok  " if item.passed else f"FAIL {item.reason_code}"
        _say(f"{status} {item.name}: {item.detail}")
    _say("verified" if report.verified else "NOT verified")
    if not report.verified:
        raise typer.Exit(1)


@app.command("replay")
def replay_command(
    contract: ContractArgument,
    evidence: Annotated[Path, typer.Option("--evidence", help="Evidence file of the run.")],
    policy: PolicyOption,
    sql: SqlOption = None,
    inputs: Annotated[
        list[str] | None,
        typer.Option("--input", metavar="NAME=PATH", help="File to read for one input."),
    ] = None,
    run_fuzzer: Annotated[bool, typer.Option("--fuzz", help="Run the fuzzer again too.")] = False,
    accept_tolerance: Annotated[
        float | None,
        typer.Option(
            "--accept-tolerance",
            metavar="REL",
            help="Largest relative float difference to accept.",
        ),
    ] = None,
) -> None:
    """Run a signed run again on your inputs and compare the result with its evidence."""
    report = replay(
        contract,
        evidence,
        policy,
        input_overrides=_paths_by_name(inputs, "--input"),
        sql_path=sql,
        run_fuzzer=run_fuzzer,
        accept_tolerance=accept_tolerance,
    )
    _say(report.outcome)
    for difference in report.differences:
        _say(f"difference in {difference.name}: {difference.detail}")
    if report.max_float_rel_diff is not None:
        _say(f"largest relative float difference: {report.max_float_rel_diff}")
    for note in report.notes:
        _say(f"note: {note}")
    # A rejected report compared nothing, so it names no versions and no commit.
    if report.versions:
        for name, pair in report.versions.items():
            _say(f"{name}: {pair.recorded} in the evidence, {pair.local} here")
        commit = report.git_commit or "none recorded"
        dirty = "unknown" if report.git_dirty is None else str(report.git_dirty).lower()
        _say(f"git commit: {commit}; dirty: {dirty}")
    raise typer.Exit(report.exit_code)


@app.command()
def trace(
    published_dir: Annotated[Path, typer.Argument(metavar="DIR", help="Publish folder.")],
    product: Annotated[str, typer.Argument(metavar="PRODUCT", help="Product name.")],
    where: Annotated[
        list[str],
        typer.Option(
            "--where", metavar="COL=VALUE", help="One per output grain column; repeat as needed."
        ),
    ],
    contract: Annotated[
        Path | None, typer.Option("--contract", help="The run's contract; needed for raw rows.")
    ] = None,
    raw: Annotated[
        list[str] | None,
        typer.Option("--raw", metavar="NAME=PATH", help="Raw file to read for one input."),
    ] = None,
    run_id: Annotated[
        str | None, typer.Option("--run", metavar="ID", help="Run to trace; default CURRENT.")
    ] = None,
) -> None:
    """Show the source rows behind one published output row.

    The trace checks no signature: run verify first on data you do not trust.
    """
    result = trace_output_row(
        published_dir,
        product,
        _pairs(where, "--where"),
        raw_input_paths=_paths_by_name(raw, "--raw"),
        run_id=run_id,
        contract_path=contract,
    )
    _say("output row:")
    _print_rows([result.output_row])
    for name, ids in result.source_ids.items():
        _say(f"source IDs of {name} ({len(ids)}): {', '.join(ids)}")
    if contract is None:
        _say("pass --contract to see the raw rows")
    for name, rows in result.raw_rows.items():
        _say(f"raw rows of {name} ({len(rows)} of {result.raw_totals[name]}):")
        _print_rows(rows)
    for name in result.changed_inputs:
        _say(f"warning: input {name} has changed since the run")


@app.command()
def report(
    target: TargetArgument,
    policy: PolicyOption,
    out: Annotated[Path, typer.Option("--out", help="HTML file to write.")],
    evidence: EvidenceOption = None,
) -> None:
    """Verify a published dataset and write a one-page HTML summary."""
    verification = render_card(target, policy, out, evidence_path=evidence)
    _say(f"wrote {out}")
    _say("verified" if verification.verified else "NOT verified")


def _pairs(values: Sequence[str], option: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for value in values:
        name, separator, rest = value.partition("=")
        if not separator:
            raise typer.BadParameter(f"{value!r} has no '='", param_hint=option)
        if name in pairs:
            raise typer.BadParameter(f"{name!r} is given twice", param_hint=option)
        pairs[name] = rest
    return pairs


def _paths_by_name(values: Sequence[str] | None, option: str) -> dict[str, Path]:
    return {name: Path(path) for name, path in _pairs(values or [], option).items()}


def _escaped(value: object) -> str:
    """The value as text, with each control character, newlines too, shown as an escape.

    Evidence and data come from other people, and must not be able to drive the terminal or
    print a line of their own.
    """
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(value))


def _plain(value: object) -> Text:
    """Text with no rich markup, and with control characters shown as escapes."""
    return Text(_escaped(value))


def _say(message: str, stderr: bool = False) -> None:
    # soft_wrap leaves a long path or ID on one line, so it can be copied.
    Console(stderr=stderr).print(_plain(message), soft_wrap=True)


def _print_table(
    columns: Sequence[str], rows: Sequence[Sequence[object]], show_lines: bool = False
) -> None:
    table = Table(show_lines=show_lines)
    for column in columns:
        # fold wraps a long value; the default would cut it off.
        table.add_column(_plain(column), overflow="fold")
    for row in rows:
        table.add_row(*(_cell(value) for value in row))
    Console().print(table)


def _cell(value: object) -> Text:
    """A cell already escaped as Text stays as it is, so its own line breaks show."""
    if isinstance(value, Text):
        return value
    return _plain("NULL" if value is None else value)


def _print_rows(rows: Sequence[Mapping[str, Any]]) -> None:
    if rows:
        _print_table(list(rows[0]), [list(row.values()) for row in rows])


def _print_violations(violations: Sequence[SemanticViolation]) -> None:
    if violations:
        _print_table(
            ["rule", "severity", "message", "SQL"],
            [[v.rule_id, v.severity, v.message, v.sql_snippet or ""] for v in violations],
            show_lines=True,
        )


def _print_failures(failures: Sequence[CheckResult]) -> None:
    if not failures:
        return
    _say("failed checks:")
    rows = []
    for failure in failures:
        values = failure.model_dump(
            include={"lhs", "rhs", "delta", "tolerance", "observed", "expected", "error"},
            exclude_none=True,
        )
        lines = [f"{_escaped(name)}: {_escaped(value)}" for name, value in values.items()]
        rows.append([failure.id, Text("\n".join(lines))])
    _print_table(["check", "values"], rows, show_lines=True)


def _print_witness(witness: CounterexampleWitness) -> None:
    sections = {f"witness input {name}": rows for name, rows in witness.inputs.items()}
    sections["witness output"] = witness.output
    for title, rows in sections.items():
        _say(f"{title}:" if rows else f"{title}: no rows")
        _print_rows(rows)
    _print_failures(witness.failures)
