# Factory workflows

The code behind [docs/factory.md](../../docs/factory.md): the workflows, their prompts and the glue between them.

| File | What it is |
|---|---|
| `../workflows/factory-scope.yml` | The scope run. Starts when the owner adds `scope` to a ticket. Posts one scope comment. |
| `../workflows/factory-build.yml` | The build run. Starts when the owner adds `ready-for-agent`. Opens or updates a draft PR. |
| `../workflows/factory-review.yml` | The review run. The build run starts it, or the owner by hand. Posts one review comment on the PR, and sends a failed change back for rework. |
| `../workflows/factory-rework.yml` | Starts a build run as a rework when the owner asks for changes on a factory PR. |
| `scope.md`, `build.md`, `rework.md`, `review.md` | The prompts. A rework gets `build.md` and then `rework.md`. The model and the turn cap are in each workflow's `env`. The review run uses another model than the build run, so the two share fewer blind spots. |
| `factory.py` | Checks and assembles the scope comment, reads it back, renders the ticket, measures a scope's cases, checks a patch, reads a review's verdict, masks secrets. Tested in `tests/test_factory.py`. |

## What runs when

Each run is three jobs: `claim`, `work` and `publish`. The review run's first job is `find`, since no label starts it. The model never shares a machine with a token that can write. It runs only in `work`, where `GITHUB_TOKEN` only reads. `claim` and `publish` each run on a fresh runner and make every GitHub write. The model can change anything on its runner, so `publish` trusts nothing `work` made: it reads the uploaded files as data and checks them with its own copy of `factory.py`, from the default branch. `publish` restores no cache and never runs the model's SQL.

Each job joins a queue per ticket, and a job in progress is never cancelled. A run's first write removes the label that started it, and a run that finds the label gone stops. GitHub keeps one waiting job per queue, so a newer job replaces a waiting one. Wait for a run to end before you add its label again.

- **Scope run.** `claim` removes `scope`. `work` writes `.factory/issue.md`, runs the model, puts the checkout back to its commit and measures the scoped cases with `factory.py measure`. It uploads `scope.yaml`, `comment.md`, `suite/` and the measurement. `publish` masks the secret in them, checks them and posts the comment. If the check fails, or the scorer could not read the cases, it posts the error and the model's prose and adds `ready-for-human`.

- **Build run.** `claim` removes `ready-for-agent`. `work` reads the newest scope comment the factory posted, checks out `factory/<issue>-<slug>`, copies the scope's cases into the suite and scores them, runs the model, puts git's settings and the scope's cases back, scores the evals, runs the repo's checks and saves the model's changes as a patch. `publish` reads the scope comment again by itself, applies the patch to the branch's commit from before the model, writes the scope's cases over it, commits, pushes and opens the draft PR. Then it starts `ci.yml` and `guards.yml` on the branch, since a push made with `GITHUB_TOKEN` starts no run. It adds `ready-for-human` to the ticket when a check failed. When someone pushed to the branch during the run, it does not force the push: it comments and adds `ready-for-human`.

- **Review run.** `find` looks up the ticket's open PR by its branch, `factory/<issue>-`, and stops when the PR's head commit already has a review from the factory. `work` reads the scope on the default branch, checks out that commit, writes the diff, the PR's text and the default branch's `CLAUDE.md` to `.factory/`, and runs the model. `publish` reads `verdict` and `review.md`, and posts them as one comment that starts with `<!-- factory:review <commit> -->`. A fail starts a rework, or at the cap adds `ready-for-human` to the ticket. A verdict that is not one clear word, or one with no review behind it, counts as no review and goes to the owner.

- **Rework.** The build workflow also starts from `workflow_dispatch` with a ticket's number. `claim` then has no label to remove: it checks that the ticket has an open PR from the factory. The review run's `publish` starts it after a failed review, while the count of the factory's failed reviews on the PR is at most `MAX_REWORKS`, which is 2. Past that it adds `ready-for-human`. The count comes from the PR's comments, through `factory.py reviews`, so no run has to remember it. `factory-rework.yml` starts a rework when the owner submits a review that asks for changes. A rework that stages nothing pushes nothing, starts no review, and hands the ticket to the owner.

`publish` takes the branch's base commit from a job output set before the model ran. The check results come after the model, so they go only into the PR body and the comments, which a human reads. CI's results on the PR are the ones a merge depends on.

Each run uploads the model's transcript, with the secret masked, for seven days. When the model step fails, the error it ended with (a dead token, a used-up limit, a bad model name) goes into the hand-off comment, so nobody has to read the run's logs for it.

## Who can start a run

`claim` runs only when the label is the run's own and the person who added it is the repo's owner. claude-code-action also stops before the model runs when that person has no write access.

The review run and a rework start from `workflow_dispatch`, which takes write access or a job's token. Their first job runs only for the owner and for `github-actions[bot]`, which is another factory run. claude-code-action refuses a run a bot started unless the bot is named, so those model steps set `allowed_bots: github-actions[bot]`. `factory-rework.yml` acts only on a review from the owner that asks for changes, on a branch of this repo named `factory/...`.

The model reads the ticket only through `factory.py ticket`. It keeps comments from the owner, members and collaborators and from Apps, drops the HTML comments GitHub does not show, and tells the model to read a stranger's ticket as data.

## What the model can reach

The model step holds one secret, its own credential, which the action needs. A hostile prompt could read it, so it should be a token made for the factory alone. The runner masks it in the transcript before upload, but the model can rewrite that code, so treat the transcript as the one artifact only the model's own mask protects. `publish` masks what it posts with trusted code, then searches the same files for the secret in its common encodings (base64, hex, URL) and posts nothing on a hit.

These checks catch a careless leak. They do not stop a model that sets out to leak: it can encode the token in a way no check lists. The defence against that is the token itself. Keep it for the factory alone, and revoke it when a run does something you cannot explain.

In the build run, `publish` applies the patch and searches every changed file for the secret and its common encodings (base64, hex, URL). A hit, a binary file, a symlink, a mode change, or a change under `.github/`, `.gitattributes`, `.gitignore` or `.gitmodules` ends the run before any push, with a comment and `ready-for-human`. So does a change to a file an agent reads as instructions or settings: a `CLAUDE.md` or `AGENTS.md` in any folder, `.claude/` and `.mcp.json`. The review run works in the branch it reviews, so a branch that changed those could tell its own reviewer what to say. The review run also takes those files from the default branch before the model starts. `GITHUB_TOKEN` cannot push a change to a workflow file in any case.

The repo is public, so its run logs and artifacts are too.

## Tool rules

The model's tools come from `--allowedTools` in `claude_args`:

- `Bash(uv run *)` matches any command that starts with `uv run`.
- `--disallowedTools "Bash(git push *),Bash(gh *)"`: a deny rule wins over any allow rule. It is not a security boundary, which is why the model also gets no token that can write.
- `--permission-mode auto` is set by hand, so a run started by another workflow gets the same mode as one started by a label.

Each run is one turn. The action exits when the model ends it, so nothing that waits for a later turn reports back. The runs deny `ScheduleWakeup`, `Monitor` and `CronCreate`, and set `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`. `BASH_MAX_TIMEOUT_MS` ends a command after five minutes in the scope run, and the model step's `timeout-minutes` ends the step after 45. In the build run a command gets ten minutes, and the job four hours.

## Dry run

1. Check the glue and the workflows:

   ```sh
   uv run pytest tests/test_factory.py
   uvx --from actionlint-py actionlint .github/workflows/*.yml
   ```

2. File a ticket whose finding you already know the answer to, and add `scope`.
3. Read the scope comment. Check its evidence, its cases and the workflow's measurement. Read the transcript in the run's artifacts.
4. Add `ready-for-agent`. Review the draft PR: the scorer's output before and after, the factory checks, the files. Check that CI and the guards ran on it, and that the review run posted its comment.
5. Close the PR without merging and delete its `factory/<issue>-<slug>` branch.

## Rules for changing the factory

- Only `claim` and `publish` hold a token that can write. Never give the `work` job one, and never run `factory.py measure` or any of the model's code in `publish`.
- In the build run, `publish` runs the project's code only before it applies the patch. After that it uses git and `python3 -I factory.py`, which needs only the standard library. A `uv run` there would build the patched project.
- `publish` uses only `factory.py` from the default branch. Steps that run after the model in `work` use the copy saved before it.
- Upload or post a file only after the scrub that covers it has succeeded. In `publish`, run `leaks` over every file whose text the job posts.
- The `work` job never saves a cache. The model can write to it, and CI would restore it.
- When the model step gets a new secret, add its name to every `scrub` call in that workflow.
- Pass anything a person typed, such as a title or a branch name, to a script through `env:`, never inside `run:`.
- Every loop of runs has a cap that a workflow enforces from what is on GitHub. Never leave the count to a model.
- An action that GitHub does not publish is pinned to a commit, with its version in a comment. A tag can be moved to other code, and these jobs hold a secret or a token that can write. To take a new version, read what changed, then change the commit and the comment together.

A change here is done when `uv run pytest tests/test_factory.py` and actionlint pass.
