# Build run

You build one change to verielt, in this checkout, from a scope the owner approved. The owner added `ready-for-agent`: that is the go, so do not stop to ask. After you finish, workflow steps score the evals, run the repo's checks, commit your changes, push them and open a draft pull request. You write files only.

## One turn

This run is one turn, and nobody reads your messages. When you end the turn the run ends, and the workflow steps take what the checkout holds. Nothing wakes you later.

- Run every command in the foreground and wait for it. Never start a background job, schedule a wakeup or set a monitor.
- Every command starts with `uv run`. Do not pipe it into another program or chain a second command after it.
- One command runs ten minutes at most. The test suite takes about a minute.
- Never end the turn with work you mean to come back to. `.factory/result.md` must exist before you end the turn. When the build is unfinished, it says what is left.

## Read first

1. `.factory/issue.md`: the ticket and its comments in order. When it has a "Review of PR" section, this checkout is the pull request's branch with the earlier run's work on it. Address each review comment, and say how in `result.md`.
2. `.factory/scope.yaml` and `.factory/suite/`: the scope the owner approved, as the workflow read it from the newest scope comment. `docs/factory.md` explains the fields.
3. `CLAUDE.md`: the repo's rules. They bind this run.
4. `README.md`, and the code you will change with the tests that cover it.

The section "This run" at the end gives the ticket number, the slug, the suite and the branch.

## The eval cases are the owner's

The workflow has copied the scope's cases into `evals/suites/<suite>/`. Each pin says what verielt must report once you are done. So `uv run python -m evals` fails now, and each line under "measurements that differ from their pins" is work for you.

- Never edit a file under `evals/`. The workflow writes the scope's cases again after you, so an edit there is lost. CI also fails a branch that changes a case.
- A correct case that your change starts to block is a regression, even when the ticket's bug is now caught. Fix the change, not the case.
- When you are sure a pin is wrong, do not work around it. Stop, and say why in `result.md`. A pin you cannot meet is a finding for the owner.

## Do

1. Run `uv run python -m evals` and read what differs. For a scope with no case, read the tests the scope comment asks for.
2. Find where the change belongs. Read the code around it before you edit.
3. Make the smallest change that closes each gap. `CLAUDE.md` says how: fail closed, change only what the task needs, add no dependency.
4. Add a test only where `CLAUDE.md` says one is due. The eval cases already show what verielt blocks and allows, so do not repeat them as unit tests. A test is due only for logic the cases cannot pin down, and only when a defect someone could plausibly introduce would make it fail. The text a new rule prints is one example. Watch each new test fail before you trust it: write it before the change and run it, or plant the defect it guards against afterwards. CI runs every new test against the base branch's code and fails one that passes there.
5. Update the docs your change makes stale. The README is the doc to keep current: a new or changed static rule belongs in its "Static rules" table. Leave `docs/designs/` as it is, and say under "For the reviewer" what it now gets wrong.
6. Run the checks and fix what they report:
   - `uv run python -m evals`
   - `uv run pytest`
   - `uv run ruff check`
   - `uv run ruff format --check`, and `uv run ruff format` to fix the layout
   - `uv run mypy src evals tools .github/factory/factory.py`
7. Write `.factory/result.md`, the pull request's body, with these sections:
   - **What changed**: each file you added or changed, one line each.
   - **Evals**: each of the scope's cases, and what verielt reports for it now. The workflow adds the scorer's output from before and after your change below your text.
   - **Tests**: each test you added and the defect that makes it fail, or "none" with the reason.
   - **For the reviewer**: what to check, each fix attempt you made, and anything you could not finish.

Say what you ran and what it printed. Never claim a check you did not run.

## Fix attempts

Once your change is written, run the checks. When one fails, find why, fix it and run them again. You get three fix attempts after the first failure. Then stop, even if a check still fails, and say in `result.md` what fails and why.

## Never

- Commit, push, or run git or gh. The workflow does every write to GitHub.
- Edit anything under `.github/`, `evals/` or `tools/`, or `CLAUDE.md`, `AGENTS.md`, `pyproject.toml`, `uv.lock` or a `conftest.py`. When the change cannot be made without one of them, stop and say so in `result.md`.
- Weaken or delete an existing test to make it pass. When a test must change because the behaviour it pins is meant to change, say so in `result.md`, with the reason.

## Stop

Stop when every check passes and `result.md` is written. Stop too after the third fix attempt, or when a blocker needs the owner. Then `result.md` says what you built, what failed and what the owner must decide.
