# verielt

verielt checks, runs and signs one SQL transformation that a YAML contract describes. A consumer trusts a signed table without reading its SQL, so a wrong answer here ships a wrong number. A change counts only with evidence that it works. `README.md` says what a run does, and `docs/designs/verielt-v1.md` is the design.

## Commands

Run these from the repo root.

- Install: `uv sync`
- Tests: `uv run pytest`, or one file with `uv run pytest tests/test_fuzzer.py`. The whole suite takes about 40 seconds and skips one timing test.
- Lint and format: `uv run ruff check` and `uv run ruff format --check`. `uv run ruff format` rewrites the files.
- Types: `uv run mypy src evals tools .github/factory/factory.py`. mypy runs in strict mode.
- Evals: `uv run python -m evals`.

A change is done when all five pass. CI (`.github/workflows/ci.yml`) runs them on every pull request, and `.github/workflows/guards.yml` runs the two guards below.

## Where things are

- `src/verielt/contracts/` loads and validates a contract or a consumer policy.
- `src/verielt/static_analysis/` holds the static rules, whose ids start with `SEM`. They read the SQL and never run it.
- `src/verielt/verification/` holds the fuzzer, the input checks and the invariants.
- `src/verielt/runtime/` runs the SQL in DuckDB, records provenance, hashes, signs and publishes. `wap_runner.py` has `run_pipeline`, which ties the steps together.
- `evals/` holds the scorer and the eval suites.
- `tools/` holds the two guards CI runs.
- `.github/factory/` holds the factory's prompts and glue, and `docs/factory.md` says how to drive it.
- `examples/ecommerce_revenue/` is the README's walkthrough. Many tests read it.

## Evidence

- A change to what verielt blocks or allows needs eval cases that show it. Add the case first, run `uv run python -m evals`, and see it fail for the reason you expect. Then change the code.
- When you add a rule or widen one, add correct queries that look like the bug and must stay allowed. A checker that blocks correct SQL gets turned off.
- A pin records what verielt reports today. Never edit a case that is on `main` to make a run pass. When a verdict must change, say why in the pull request.
- Say what you ran and what it printed. Never claim a check you did not run.

## Tests

- Write a test only when a defect someone could plausibly introduce would make it fail. Before you keep it, plant that defect, run the test, see it fail, then remove the defect.
- Assert what a caller can see: a result, a file, an error message. Not which helper ran.
- Do not test a library, such as pydantic, DuckDB or sqlglot. Do not add a second test for behaviour that has one. Add a row to a parametrized test before you write a new function.
- Add a row to a parametrized test at the end of its list, or give the rows ids. pytest numbers rows without ids, so a row in the middle renames the tests after it, and the new-tests guard then takes those old tests for new ones.
- "verielt blocks this query" and "verielt allows this query" are eval cases, not unit tests.

## Guards

CI runs two guards on every pull request. Each takes its script from `main`, so a branch cannot pass by editing its own guard.

- **Protected files** (`tools/protected_files.py`). A pull request may add files under `evals/suites/`. Any other change under `.github/`, `.claude/`, `evals/` or `tools/`, or to `uv.lock`, fails until the owner adds the `protected-ok` label. So does a change, in any folder, to a `CLAUDE.md`, an `AGENTS.md` or an `.mcp.json`, which agents read as instructions, and to a `conftest.py`, a `pyproject.toml` or another file that sets what ruff, mypy or pytest checks.
- **New tests** (`tools/new_tests.py`). Each test a pull request adds runs against the base branch's code. One that passes there does not test the change, and fails the guard until it is fixed or removed, or the owner adds the `tests-ok` label.

Never add either label yourself, and never work around a guard. If one blocks a change that is right, say so in the pull request and leave the label to the owner.

## Writing code

- Fail closed. verielt never publishes output that failed a check, and a static rule that raises counts as a violation. New code that cannot decide must block, not pass.
- Change what the task needs. Do not refactor nearby code, rename things or add options nobody asked for.
- Add no dependency unless the task names it.
- Check input where it enters: a contract, a policy, an evidence file, an argument. Raise the `VerieltError` subclass that fits, with a message that names the file and the field. Past that point, trust the types.
- Comments say why the code is the way it is. Leave out comments that restate the code or tell its history.
- ruff formats the code, at 100 columns.
- Docs, comments and pull request text use plain, short words and the active voice.

## Commits and pull requests

- Write the subject as one imperative sentence in sentence case, with no type prefix: `Raise when assumptions discard every fuzzed database`. The body says what changed and why.
- Keep the `Co-Authored-By:` trailer on commits. Never put a Claude session link in a commit message or a pull request.
- The repo is public. Keep hosts, keys, private URLs and client names out of code, docs, commits and pull requests.

## Factory runs

Unattended GitHub Actions runs turn research tickets into pull requests. The owner's `scope` label on a ticket starts a scope run, and `ready-for-agent` starts a build run, which opens a pull request and starts a review run on it. A failed review sends the change back for rework, twice at most. See `docs/factory.md` for the labels and the files, and `.github/factory/README.md` for how the workflows are built. A factory run is one turn with no git, no gh and no background jobs. Its prompt in `.github/factory/` wins where it differs from this file.
