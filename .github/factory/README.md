# Factory workflows

The code behind [docs/factory.md](../../docs/factory.md): the workflows, their prompts and the glue between them.

| File | What it is |
|---|---|
| `../workflows/factory-scope.yml` | The scope run. Starts when the owner adds `scope` to a ticket. Posts one scope comment. |
| `scope.md` | The scope run's prompt. The model and the turn cap are in the workflow's `env`. |
| `factory.py` | Checks and assembles the scope comment, reads it back, renders the ticket, measures a scope's cases, masks secrets. Tested in `tests/test_factory.py`. |

## What runs when

Each run is three jobs: `claim`, `work` and `publish`. The model never shares a machine with a token that can write. It runs only in `work`, where `GITHUB_TOKEN` only reads. `claim` and `publish` each run on a fresh runner and make every GitHub write. The model can change anything on its runner, so `publish` trusts nothing `work` made: it reads the uploaded files as data and checks them with its own copy of `factory.py`, from the default branch. `publish` restores no cache and never runs the model's SQL.

Each job joins a queue per ticket, and a job in progress is never cancelled. A run's first write removes the label that started it, and a run that finds the label gone stops. GitHub keeps one waiting job per queue, so a newer job replaces a waiting one. Wait for a run to end before you add its label again.

- **Scope run.** `claim` removes `scope`. `work` writes `.factory/issue.md`, runs the model, puts the checkout back to its commit and measures the scoped cases with `factory.py measure`. It uploads `scope.yaml`, `comment.md`, `suite/` and the measurement. `publish` masks the secret in them, checks them and posts the comment. If the check fails, or the scorer could not read the cases, it posts the error and the model's prose and adds `ready-for-human`.

Each run uploads the model's transcript, with the secret masked, for seven days. When the model step fails, the error it ended with (a dead token, a used-up limit, a bad model name) goes into the hand-off comment, so nobody has to read the run's logs for it.

## Who can start a run

`claim` runs only when the label is the run's own and the person who added it is the repo's owner. claude-code-action also stops before the model runs when that person has no write access.

The model reads the ticket only through `factory.py ticket`. It keeps comments from the owner, members and collaborators and from Apps, drops the HTML comments GitHub does not show, and tells the model to read a stranger's ticket as data.

## What the model can reach

The model step holds one secret, its own credential, which the action needs. A hostile prompt could read it, so it should be a token made for the factory alone. The runner masks it in the transcript before upload, but the model can rewrite that code, so treat the transcript as the one artifact only the model's own mask protects. `publish` masks what it posts with trusted code.

The repo is public, so its run logs and artifacts are too.

## Tool rules

The model's tools come from `--allowedTools` in `claude_args`:

- `Bash(uv run *)` matches any command that starts with `uv run`.
- `--disallowedTools "Bash(git push *),Bash(gh *)"`: a deny rule wins over any allow rule. It is not a security boundary, which is why the model also gets no token that can write.
- `--permission-mode auto` is set by hand, so a run started by another workflow gets the same mode as one started by a label.

Each run is one turn. The action exits when the model ends it, so nothing that waits for a later turn reports back. The runs deny `ScheduleWakeup`, `Monitor` and `CronCreate`, and set `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`. `BASH_MAX_TIMEOUT_MS` ends a command after five minutes in the scope run, and the model step's `timeout-minutes` ends the step after 45.

## Dry run

1. Check the glue and the workflows:

   ```sh
   uv run pytest tests/test_factory.py
   uvx --from actionlint-py actionlint .github/workflows/*.yml
   ```

2. File a ticket whose finding you already know the answer to, and add `scope`.
3. Read the scope comment. Check its evidence, its cases and the workflow's measurement. Read the transcript in the run's artifacts.

## Rules for changing the factory

- Only `claim` and `publish` hold a token that can write. Never give the `work` job one, and never run `factory.py measure` or any of the model's code in `publish`.
- `publish` uses only `factory.py` from the default branch. Steps that run after the model in `work` use the copy saved before it.
- Upload or post a file only after the scrub that covers it has succeeded.
- The `work` job never saves a cache. The model can write to it, and CI would restore it.
- When the model step gets a new secret, add its name to every `scrub` call in that workflow.
- Pass anything a person typed, such as a title or a branch name, to a script through `env:`, never inside `run:`.

A change here is done when `uv run pytest tests/test_factory.py` and actionlint pass.
