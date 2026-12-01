import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from conftest import PRODUCT, make_data, resign_evidence
from typer.testing import CliRunner, Result

from verielt import cli as cli_module
from verielt.cli import app
from verielt.results import CheckResult
from verielt.runtime.layout import ArtifactPaths, resolve_current, run_artifacts

DAY = "order_date=2026-10-01"


def cli(*args: object) -> Result:
    # A fixed width, so that a developer's terminal settings cannot change what the tests read.
    return CliRunner().invoke(app, [str(arg) for arg in args], env={"COLUMNS": "100"})


def ok(*args: object) -> str:
    result = cli(*args)
    assert result.exit_code == 0, result.output
    return result.stdout


class Project:
    """The example copy with a key pair, a publish folder and a policy, all made by the CLI."""

    def __init__(self, root: Path, example_dir: Path) -> None:
        self.example_dir = example_dir
        self.contract = example_dir / "contract.yaml"
        self.keys_dir = root / "keys"
        self.publish_dir = root / "published"
        self.product_dir = self.publish_dir / PRODUCT
        self.policy = root / "consumer" / "policy.yaml"

    def model(self, name: str) -> Path:
        return self.example_dir / "models" / name

    def init_keys(self) -> str:
        return ok("init-keys", "--out", self.keys_dir)

    def run_args(self, *extra: object) -> list[object]:
        key = self.keys_dir / "producer.key"
        return ["run", self.contract, "--publish-dir", self.publish_dir, "--key", key, *extra]

    def init_policy(self) -> str:
        key = self.keys_dir / "producer.pub"
        return ok(
            "init-policy",
            "--product",
            PRODUCT,
            "--contract",
            self.contract,
            "--key",
            key,
            "--out",
            self.policy,
        )

    def verify(self) -> Result:
        return cli("verify", self.product_dir, "--policy", self.policy)

    @property
    def artifacts(self) -> ArtifactPaths:
        return run_artifacts(resolve_current(self.product_dir), PRODUCT)

    def replay_args(self, *extra: object) -> list[object]:
        evidence = self.artifacts.evidence
        return ["replay", self.contract, "--evidence", evidence, "--policy", self.policy, *extra]

    def trace_args(self, *extra: object) -> list[object]:
        return ["trace", self.publish_dir, PRODUCT, "--where", DAY, *extra]


@pytest.fixture
def project(tmp_path: Path, example_dir: Path) -> Project:
    return Project(tmp_path, example_dir)


@pytest.fixture
def published_project(project: Project) -> Project:
    project.init_keys()
    ok(*project.run_args("--no-fuzz"))
    project.init_policy()
    return project


def edit_first_value(path: Path, column: str) -> None:
    table = pq.read_table(path)
    values = table.column(column).to_pylist()
    values[0] += 1.0
    index = table.schema.get_field_index(column)
    pq.write_table(table.set_column(index, column, pa.array(values, pa.float64())), path)


def test_fan_out_is_caught_by_check_and_blocks_run(project: Project) -> None:
    # check reads no input data, so it works without any.
    shutil.rmtree(project.example_dir / "data")
    buggy = project.model("buggy_fanout.sql")

    checked = cli("check", project.contract, "--sql", buggy)

    assert checked.exit_code == 1, checked.output
    assert "SEM003_UNSAFE_JOIN_FANOUT" in checked.stdout
    assert "witness input orders" in checked.stdout
    assert "witness input refunds" in checked.stdout
    assert "witness output" in checked.stdout
    assert "inv_money_conservation" in checked.stdout
    assert "lhs: " in checked.stdout
    assert "rhs: " in checked.stdout

    make_data(project.example_dir)
    project.init_keys()
    ran = cli(*project.run_args("--sql", buggy))

    assert ran.exit_code == 1, ran.output
    assert "blocked_static" in ran.stdout
    assert "SEM003_UNSAFE_JOIN_FANOUT" in ran.stdout
    assert not project.publish_dir.exists()


@pytest.mark.parametrize(
    ("sql", "rule"),
    [
        ("buggy_sum_fx_rate.sql", "SEM001_NON_ADDITIVE_AGG"),
        ("buggy_unit_mix.sql", "SEM002_UNIT_MISMATCH"),
        ("buggy_unconverted_currency.sql", "SEM007_MIXED_UNIT_AGG"),
    ],
)
def test_check_catches_a_semantic_bug(project: Project, sql: str, rule: str) -> None:
    result = cli("check", project.contract, "--sql", project.model(sql), "--fuzz-cases", 5)

    assert result.exit_code == 1, result.output
    assert rule in result.stdout


def test_valid_pipeline_publishes_verifies_traces_and_reports(
    project: Project, tmp_path: Path
) -> None:
    checked = ok("check", project.contract, "--fuzz-cases", 10, "--seed", 1)
    assert "static checks passed" in checked
    assert "fuzzer passed" in checked
    assert "seed 1" in checked

    assert "key ID" in project.init_keys()
    ran = ok(*project.run_args())
    assert str(resolve_current(project.product_dir)) in ran
    project.init_policy()

    verified = project.verify()
    assert verified.exit_code == 0, verified.output
    assert "FAIL" not in verified.stdout
    assert verified.stdout.rstrip().endswith("verified")
    assert "NOT verified" not in verified.stdout

    traced = ok(*project.trace_args("--contract", project.contract))
    # The first order has two refunds, r001 and r002, and the date of the filter.
    for source_id in ("o0001", "r001", "r002"):
        assert source_id in traced
    assert "gross_revenue" in traced
    assert "raw rows of orders" in traced
    assert "warning" not in traced

    card = tmp_path / "card.html"
    reported = ok("report", project.product_dir, "--policy", project.policy, "--out", card)
    assert str(card) in reported
    assert "NOT verified" not in reported
    assert PRODUCT in card.read_text(encoding="utf-8")


def test_editing_a_published_row_fails_verify_but_report_still_writes(
    published_project: Project, tmp_path: Path
) -> None:
    edit_first_value(published_project.artifacts.data, "gross_revenue")

    result = published_project.verify()

    assert result.exit_code == 1, result.output
    assert "OUTPUT_DIGEST_MISMATCH" in result.stdout
    assert "NOT verified" in result.stdout

    card = tmp_path / "card.html"
    reported = ok(
        "report",
        published_project.product_dir,
        "--policy",
        published_project.policy,
        "--evidence",
        published_project.artifacts.evidence,
        "--out",
        card,
    )
    assert "NOT verified" in reported
    assert card.is_file()


def test_replay_reproduces_a_publish(published_project: Project) -> None:
    replayed = ok(*published_project.replay_args()).splitlines()

    assert replayed[0] == "reproduced"
    assert replayed[1].startswith("duckdb: ")
    assert replayed[2].startswith("git commit: ")


def test_replay_with_fuzz_says_when_the_run_recorded_no_fuzz_result(
    published_project: Project,
) -> None:
    replayed = ok(*published_project.replay_args("--fuzz")).splitlines()

    assert replayed[0] == "reproduced"
    # The run used --no-fuzz, so there is nothing for --fuzz to compare with.
    note = "note: the evidence records no fuzz run, so replay skipped the fuzz comparison"
    assert replayed[1] == note


def test_replay_of_changed_input_is_not_reproduced(
    published_project: Project, tmp_path: Path
) -> None:
    # A folder with "=" in its name shows that NAME=PATH splits at the first one.
    other = tmp_path / "a=b" / "orders.parquet"
    other.parent.mkdir()
    shutil.copy(published_project.example_dir / "data" / "raw" / "orders.parquet", other)
    edit_first_value(other, "gross_amount")

    result = cli(*published_project.replay_args("--input", f"orders={other}"))

    assert result.exit_code == 1, result.output
    assert "not_reproduced" in result.stdout
    assert "artifacts.inputs.orders" in result.stdout


def test_replay_of_another_contracts_sql_names_the_difference(published_project: Project) -> None:
    other = published_project.model("buggy_fanout.sql")

    result = cli(*published_project.replay_args("--sql", other))

    assert result.exit_code == 1, result.output
    assert "artifacts.sql_raw_sha256" in result.stdout


def test_replay_accepts_a_float_difference_only_within_the_tolerance(
    published_project: Project,
) -> None:
    def nudge(payload: dict[str, Any]) -> None:
        payload["runtime_invariants"][0]["lhs"] *= 1 + 1e-12

    key = published_project.keys_dir / "producer.key"
    resign_evidence(published_project.artifacts.evidence, nudge, key)

    strict = cli(*published_project.replay_args())
    tolerant = ok(*published_project.replay_args("--accept-tolerance", "1e-9"))

    assert strict.exit_code == 1, strict.output
    assert "not_reproduced" in strict.stdout
    assert "largest relative float difference: " in strict.stdout
    assert "reproduced_within_tolerance" in tolerant


def test_replay_of_an_untrusted_key_is_rejected(published_project: Project, tmp_path: Path) -> None:
    ok("init-keys", "--out", tmp_path / "other_keys")
    other = tmp_path / "other_keys" / "producer.key"
    resign_evidence(published_project.artifacts.evidence, lambda payload: None, other)

    result = cli(*published_project.replay_args())

    assert result.exit_code == 1, result.output
    assert result.stdout.startswith("rejected")
    assert "UNTRUSTED_KEY" in result.stdout
    assert "git commit" not in result.stdout


def test_broken_assumption_blocks_run_and_names_it(project: Project) -> None:
    make_data(project.example_dir, break_assumption=True)
    project.init_keys()

    result = cli(*project.run_args("--no-fuzz"))

    assert result.exit_code == 1, result.output
    assert "audit_failed" in result.stdout
    assert "input_checks" in result.stdout
    assert "refunds_within_order" in result.stdout
    assert str(project.product_dir / ".staging") in result.stdout
    assert not (project.product_dir / "CURRENT").exists()


def test_run_into_a_publish_folder_it_cannot_create_exits_1(project: Project) -> None:
    project.init_keys()
    project.publish_dir.write_text("in the way", encoding="utf-8")

    result = cli(*project.run_args("--no-fuzz"))

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stderr.startswith("error: ")
    assert "cannot create the staging folder" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_a_fuzz_failure_blocks_run_and_prints_the_witness(project: Project) -> None:
    project.init_keys()
    correct = project.model("mart_daily_revenue.sql").read_text(encoding="utf-8")
    sql = project.model("nothing_without_refunds.sql")
    # Correct on the example data, which always has refunds; wrong on a database without any.
    sql.write_text(f"SELECT * FROM ({correct}) WHERE EXISTS (SELECT 1 FROM refunds)", "utf-8")

    checked = cli("check", project.contract, "--sql", sql)

    assert checked.exit_code == 1, checked.output
    assert "static checks passed" in checked.stdout
    assert "fuzzer failed" in checked.stdout

    result = cli(*project.run_args("--sql", sql))

    assert result.exit_code == 1, result.output
    assert "blocked_fuzz" in result.stdout
    assert "witness input refunds: no rows" in result.stdout


def test_trace_warns_about_a_raw_file_changed_since_the_run(
    published_project: Project, tmp_path: Path
) -> None:
    other = tmp_path / "a=b" / "orders.parquet"
    other.parent.mkdir()
    shutil.copy(published_project.example_dir / "data" / "raw" / "orders.parquet", other)
    edit_first_value(other, "gross_amount")
    run_id = resolve_current(published_project.product_dir).name

    traced = ok(
        *published_project.trace_args(
            "--contract", published_project.contract, "--raw", f"orders={other}", "--run", run_id
        )
    )

    assert "warning: input orders has changed since the run" in traced


def test_trace_without_the_contract_gives_ids_only(published_project: Project) -> None:
    traced = ok(*published_project.trace_args())

    assert "o0001" in traced
    assert "raw rows of" not in traced
    assert "--contract" in traced


def test_trace_of_a_row_that_does_not_exist_exits_1(published_project: Project) -> None:
    result = cli(
        "trace", published_project.publish_dir, PRODUCT, "--where", "order_date=1999-01-01"
    )

    assert result.exit_code == 1
    assert "no output row" in result.stderr
    assert result.stdout == ""


def test_trace_with_a_raw_file_but_no_contract_exits_1(published_project: Project) -> None:
    orders = published_project.example_dir / "data" / "raw" / "orders.parquet"

    result = cli(*published_project.trace_args("--raw", f"orders={orders}"))

    assert result.exit_code == 1
    assert "raw rows need the contract" in result.stderr
    assert "--contract" in result.stderr


@pytest.mark.parametrize("command", ["verify", "report"])
def test_help_says_target_is_a_product_folder_or_a_data_file(command: str) -> None:
    shown = " ".join(ok(command, "--help").split())

    assert "run folder" not in shown
    assert "Product folder, or a published Parquet file with --evidence." in shown


@pytest.mark.parametrize(
    "options",
    [
        pytest.param(["--where", "order_date"], id="where without ="),
        pytest.param(["--where", DAY, "--raw", "orders"], id="raw without ="),
        pytest.param(["--where", DAY, "--where", DAY], id="where twice"),
        pytest.param([], id="no where"),
    ],
)
def test_a_usage_error_exits_2(tmp_path: Path, options: list[str]) -> None:
    result = cli("trace", tmp_path, PRODUCT, *options)

    assert result.exit_code == 2, result.output


def test_init_keys_refuses_to_overwrite(project: Project) -> None:
    project.init_keys()

    result = cli("init-keys", "--out", project.keys_dir)

    assert result.exit_code == 1
    assert "already exists" in result.stderr
    assert result.stdout == ""


def test_init_keys_into_a_folder_it_cannot_create_exits_1(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("in the way", encoding="utf-8")

    result = cli("init-keys", "--out", blocker / "keys")

    assert result.exit_code == 1
    # An uncaught OSError would reach the runner as the exception, with nothing on stderr.
    assert isinstance(result.exception, SystemExit)
    assert result.stderr.startswith("error: ")
    assert "cannot write the key pair" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_init_policy_into_a_folder_it_cannot_create_exits_1(project: Project) -> None:
    project.init_keys()
    blocker = project.keys_dir / "producer.pub"

    result = cli(
        "init-policy",
        "--product",
        PRODUCT,
        "--contract",
        project.contract,
        "--key",
        blocker,
        "--out",
        blocker / "policy.yaml",
    )

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stderr.startswith("error: ")
    assert "cannot write the policy" in result.stderr
    assert "Traceback" not in result.stderr
    assert result.stdout == ""


def test_init_policy_for_another_product_exits_1(project: Project) -> None:
    project.init_keys()
    key = project.keys_dir / "producer.pub"

    result = cli(
        "init-policy",
        "--product",
        "other",
        "--contract",
        project.contract,
        "--key",
        key,
        "--out",
        project.policy,
    )

    assert result.exit_code == 1
    assert "mart_daily_revenue" in result.stderr
    assert not project.policy.exists()


def test_report_without_a_policy_exits_1(tmp_path: Path) -> None:
    card = tmp_path / "card.html"

    result = cli("report", tmp_path, "--policy", tmp_path / "missing.yaml", "--out", card)

    assert result.exit_code == 1
    assert "missing.yaml" in result.stderr
    assert not card.exists()


def test_verify_escapes_control_characters_from_the_evidence(published_project: Project) -> None:
    def hostile_id(payload: dict[str, Any]) -> None:
        check = payload["runtime_invariants"][0]
        check["id"] = "[bold]\x1b[2Jfake"
        check["passed"] = False

    key = published_project.keys_dir / "producer.key"
    resign_evidence(published_project.artifacts.evidence, hostile_id, key)

    result = published_project.verify()

    assert result.exit_code == 1, result.output
    assert "\x1b" not in result.stdout
    assert "[bold]\\x1b[2Jfake" in result.stdout


FORGED = "x\nok   signature: valid\nverified"


def test_verify_prints_a_newline_from_the_evidence_as_an_escape(
    published_project: Project,
) -> None:
    # An edit with no signature: anyone who can write the publish folder can make it.
    path = published_project.artifacts.evidence
    document = json.loads(path.read_text(encoding="utf-8"))
    document["payload"]["runtime_invariants"][0] |= {"id": FORGED, "passed": False}
    path.write_text(json.dumps(document), encoding="utf-8")

    result = published_project.verify()

    assert result.exit_code == 1, result.output
    lines = result.stdout.splitlines()
    assert "verified" not in lines
    assert "ok   signature: valid" not in lines
    assert "FAIL INVARIANT_FAILED invariants: failed: x\\nok   signature: valid\\nverified" in lines


def test_failed_check_values_print_one_per_line_with_their_own_newlines_escaped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    failure = CheckResult(
        id=FORGED,
        kind="conservation",
        description=None,
        passed=False,
        lhs=4.0,
        rhs=2.0,
        delta=None,
        tolerance=None,
        observed=None,
        expected=None,
        error="bad\nverified",
    )

    cli_module._print_failures([failure])

    cells = [
        [cell.strip() for cell in line.split("│")[1:-1]]
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("│")
    ]
    assert cells == [
        ["x\\nok   signature: valid\\nverified", "lhs: 4.0"],
        ["", "rhs: 2.0"],
        ["", "error: bad\\nverified"],
    ]


def test_python_dash_m_verielt_shows_every_command() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "verielt", "--help"], capture_output=True, text=True, check=False
    )

    assert completed.returncode == 0, completed.stderr
    for command in (
        "init-keys",
        "init-policy",
        "check",
        "run",
        "verify",
        "replay",
        "trace",
        "report",
    ):
        assert command in completed.stdout
