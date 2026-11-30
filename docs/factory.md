# The factory

How a research ticket becomes a pull request without a person at the keyboard. This page is the operating contract: the labels, the runs, and the files that cross between them. `.github/factory/README.md` says how the workflows are built.

## Labels

| Label | Who sets it | What happens |
|---|---|---|
| `scope` | the owner | a scope run starts |
| `ready-for-agent` | the owner, after reading the scope comment | a build run starts |
| `ready-for-human` | a run that stopped or failed a check | nothing. The owner reads the ticket and the draft PR |

A run's first write removes the label that started it. That is the claim. A second run on the same ticket queues behind the first, finds the label gone and exits at once.

Only the owner's label starts a run. A label from anyone else does nothing.

Never add `scope` or `ready-for-agent` from inside a run. A run that needs a human ends with `ready-for-human` and a comment. The one loop the factory runs by itself, review then rework, has a cap of two reworks.

## Runs

**Scope run.** It reads the ticket and checks the finding against the code. For a finding about what verielt blocks or allows, it writes eval cases: the query that shows the finding, with what verielt must report for it after the change, and a few correct queries that look like it and must stay allowed. It shows that each query it calls buggy gives a wrong answer on a small input. The workflow then measures the cases on `main` and posts one scope comment. The run writes nothing in the repo.

**Build run.** It reads the newest scope comment and checks out `factory/<issue>-<slug>`, resuming the branch when it exists. The workflow copies the scope's cases into the suite, so the scorer fails until the change is built. The model builds the change, with three fix attempts at most after the checks first fail. The workflow then writes the scope's cases again, scores the evals and runs ruff, mypy and pytest. It opens or updates a draft PR whose body holds the model's account, the scorer's output before and after, and each check's result. When a check failed, the ticket gets `ready-for-human`. The run never merges and never marks the PR ready for review.

The cases in the PR are always the ones in the scope comment. The job that pushes reads the comment itself and writes its cases over whatever the model's changes hold.

A build run's push starts no CI by itself, because GitHub starts no run for a push made with the job's own token. So the run starts CI and the guards on the branch by hand. Their results show on the PR like any other.

**Review run.** The build run starts it once its PR exists. A model that did not write the change, and is not the model that did, reads it cold against the scope and `CLAUDE.md`. It runs the evals and the checks itself, tries correct queries near the bug to see whether the change blocks them, and tries the bug in other forms. The workflow posts its review as one comment on the PR, headed "Automated review: pass" or "fail". A fail starts a rework, as below. A commit gets one review: a second run for the same commit does nothing.

A push of your own to the branch starts no review. To get one for the new commit, start the run by hand: Actions, "Factory review", "Run workflow", with the ticket's number.

**Rework.** A rework is a build run on a branch that has a PR. The model gets the build prompt and then the rework prompt, which narrows its task to what the newest review says must change. Three things start one:

- A failed automated review, twice at most for a PR. After the third failed review the factory stops, and the ticket gets `ready-for-human`.
- The owner's review with "Request changes" on the PR.
- The owner adding `ready-for-agent` to the ticket again.

A rework that changes nothing ends with `ready-for-human`, since the review's findings then stand. Each rework that pushes a commit gets a new review.

The runs are on GitHub Actions, in `.github/workflows/factory-scope.yml`, `factory-build.yml`, `factory-review.yml` and `factory-rework.yml`. Their prompts and glue are under `.github/factory/`.

## The scope comment

The build run reads it by machine, so its shape is fixed:

1. The marker `<!-- factory:scope -->`.
2. Prose for the owner: the finding, the evidence, the cases, the change, what is out of scope, and what the owner must decide.
3. `## What verielt reports today`: the scorer's output on `main` with the scoped cases added. The workflow measures it. A line under "measurements that differ from their pins" is a gap the build run must close.
4. `## The scope`: one fenced block for each file, under a heading with its path.

The first block is `scope.yaml`:

| Key | Meaning |
|---|---|
| `slug` | Lower-case words joined by `-`. It names the branch. |
| `summary` | One sentence: what verielt does after the change that it does not do today. |
| `suite` | The eval suite the cases join. Left out when the scope adds no case. |

The other blocks are the files the build run adds to `evals/suites/<suite>/`. A case is `cases/<id>.sql`, the query, with `cases/<id>.yaml`, its pin. A pin has these keys:

| Key | Meaning |
|---|---|
| `truth` | `buggy` or `correct`. |
| `bug` | One sentence on what goes wrong. For a buggy case only. |
| `static` | The ids of the static rules verielt reports, in order. `[]` for none. |
| `fuzz` | The ids of the checks the fuzzer's counterexample breaks. `[]` when it finds none. |

A pin in a scope says what verielt must report after the change, so it can differ from what verielt reports today.

The checks on a scope:

- A file path is lower-case folders and a name that ends in `.sql` or `.yaml`.
- Every case has both of its files, and its pin is valid.
- A scope for an existing suite adds files under `cases/` only, and never a file that exists.
- A scope for a new suite adds its `contract.yaml`.

A scope that fails a check is not posted as a scope. The ticket gets the check's error, the model's prose and `ready-for-human`.

To change a scope, edit the ticket or reply to the comment, then add `scope` again. The newest scope comment wins. You can also edit the comment's blocks by hand.

## What the owner does

1. File a ticket. There is a template each for a bug, a feature and a refactor, under `.github/ISSUE_TEMPLATE/`. Each asks for what the scope run needs. Leave its hints in place: they sit in HTML comments, which no run reads. A blank ticket works too: say what verielt gets wrong or should do, why it matters, and give a query or a source if you have one.
2. Add `scope`.
3. Read the scope comment. Check the evidence, the cases and each pin. Reply and add `scope` again until it is right.
4. Add `ready-for-agent`.
5. Review the draft PR: the automated review, the scorer's output before and after, the checks, the diff. The automated review is a second reader, not a replacement for you. To have the agent fix what you found, submit your review with "Request changes". To fix by hand, push to the branch.
6. Merge.

A guard on the PR may wait for you. "Protected files" fails when the change touches a file only you may change, and "New tests" fails when a new test passes without the change. Read what the guard printed. Add `protected-ok` or `tests-ok` to the PR when the change is right, and the guard runs again.

## Setup

Three steps, each done once by the owner. The factory's runs change none of them.

1. **The secret.** Add the repository secret `CLAUDE_CODE_OAUTH_TOKEN`, from `claude setup-token`. Make it for the factory alone, so you can revoke it without touching anything else.
2. **Let Actions open pull requests.** Settings, Actions, General, "Allow GitHub Actions to create and approve pull requests". Without it the build run cannot open a PR. The setting also lets a workflow approve a PR, so do not add a rule that counts approvals without thinking about that.
3. **Protect `main`.** Settings, Rules, Rulesets, a new branch ruleset on the default branch:
   - "Require status checks to pass", with the checks `Checks`, `Protected files` and `New tests`.
   - "Block force pushes" and "Restrict deletions".
   - Add yourself to the bypass list only if you mean to keep pushing to `main` directly.

The runs act as `github-actions[bot]`, through the token GitHub gives each job. They need no App.
