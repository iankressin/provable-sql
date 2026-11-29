"""Fails when a test the branch adds passes without the branch's change to the code.

A test that passes on the base commit's code does not test the change it came with: it would pass
whatever that change did. CI runs this on every pull request. It collects the tests on the base
commit and on HEAD, takes the ones only HEAD has, and runs them with the code as it was on the
base commit. The code is every Python file outside `tests/`. The tests and every other file, such
as an eval case or an example query, stay as HEAD has them. Each new test must fail there.

One that passes fails the check. Fix it or remove it. When it should stay as it is, such as a test
that pins behaviour before a refactor, the owner adds the `tests-ok` label.

Two limits. It reads committed files only. And it cannot tell a test that fails on the base code
for a good reason from one that fails only because it reads a data file HEAD added. A new test
that is skipped on the base code is left alone.

Exit codes: 0 every new test fails without the change, or the owner approved the ones that pass;
1 a new test passes without the change.
"""

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

# A git pathspec: every Python file outside tests/.
CODE = ("*.py", ":(exclude)tests/")
# Ahead of an editable install on sys.path, so a run in a worktree imports that worktree's package.
SOURCE = "src"
LABEL = "tests-ok"


def unproven(root: Path, base: str) -> tuple[set[str], set[str]]:
    """The tests HEAD adds, and the ones among them that pass on the base commit's code."""
    fork = _git(root, "merge-base", base, "HEAD").strip()
    head = _git(root, "rev-parse", "HEAD").strip()
    with tempfile.TemporaryDirectory() as folder:
        tree = Path(folder) / "tree"
        _git(root, "worktree", "add", "--quiet", "--detach", str(tree), fork)
        try:
            before = _collected(tree)
            _git(tree, "checkout", "--quiet", "--detach", head)
            new = _collected(tree) - before
            if not new:
                return set(), set()
            # HEAD's tests and data, with the code as it was before the branch touched it. A file
            # the branch added is removed, since checkout only restores what the base commit has.
            for added in _git(tree, "ls-files", "-z", "--", *CODE).split("\0"):
                if added:
                    (tree / added).unlink()
            _git(tree, "checkout", "--quiet", fork, "--", *CODE)
            # Whole files, not test ids: pytest refuses to start when an id names a file it cannot
            # import. And without the flag, one such file stops the run, so every other new test
            # would count as failing without having run.
            files = sorted({test.partition("::")[0] for test in new})
            output = _pytest(tree, "-rp", "--tb=line", "--continue-on-collection-errors", *files)
        finally:
            _git(root, "worktree", "remove", "--force", str(tree))
    print(output)
    passed = {
        line.removeprefix("PASSED ") for line in output.splitlines() if line.startswith("PASSED ")
    }
    return new, passed & new


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="new_tests.py", description=__doc__)
    parser.add_argument("--base", required=True, help="the branch or commit HEAD will merge into")
    parser.add_argument(
        "--approved", action="store_true", help=f"the pull request carries the {LABEL} label"
    )
    args = parser.parse_args(argv)
    new, passing = unproven(Path.cwd(), args.base)
    if not new:
        print("the branch adds no test")
        return 0
    if not passing:
        print(f"each of the {len(new)} new test(s) fails on the base commit's code")
        return 0
    print(f"{len(passing)} of the {len(new)} new test(s) pass without the branch's change:")
    for test in sorted(passing):
        print(f"  {test}")
    if args.approved:
        print(f"the pull request carries `{LABEL}`, so the owner has approved them")
        return 0
    print(
        "a test that passes without the change does not test it: make it fail on the base "
        f"commit, remove it, or have the owner add the `{LABEL}` label",
        file=sys.stderr,
    )
    return 1


def _collected(tree: Path) -> set[str]:
    return {
        line
        for line in _pytest(tree, "--collect-only").splitlines()
        if line.partition("::")[0].endswith(".py") and "::" in line
    }


def _pytest(tree: Path, *args: str) -> str:
    """pytest's output in `tree`, importing that tree's own code. The exit status is ignored: the
    new tests are meant to fail on the base code."""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=tree,
        env={**os.environ, "PYTHONPATH": str(tree / SOURCE)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    ).stdout


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE, text=True
    ).stdout


if __name__ == "__main__":
    sys.exit(main())
