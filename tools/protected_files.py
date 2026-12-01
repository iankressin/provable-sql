"""Fails when a branch changes a file that only the repo's owner may change.

The eval cases are the answer key. The factory's prompts, the workflows, these check scripts and
the settings in `pyproject.toml` decide what the checks mean and what gets merged. A branch that
edits any of them to pass its own checks proves nothing, so CI runs this on every pull request.

Adding a file under `evals/suites/` is allowed: that is how a new eval case arrives. Any other
change to a protected path fails the check until the owner reads it and adds the `protected-ok`
label. That covers a new file as well, such as a new workflow or a `pytest.ini`.

The guard stops a shortcut, not sabotage: a branch can still weaken a test it changes, and only a
reviewer catches that.

Exit codes: 0 nothing protected changed, or the owner approved it; 1 a protected file changed.
"""

import argparse
import subprocess
import sys

# An entry that ends in a slash covers everything under that folder. Any other names one file.
PROTECTED = (".github/", "evals/", "tools/", "uv.lock")
# Protected as any part of a path: a folder of agent settings, or a link that stands in for one.
PROTECTED_PART = ".claude"
# Protected in any folder. Each sets what ruff, mypy or pytest checks, runs before any test, or is
# read by an agent as its instructions: a conftest.py can skip or change every test near it, the
# customize modules run at startup, and a CLAUDE.md speaks to the review run as well as the build.
PROTECTED_NAMES = frozenset(
    {
        "AGENTS.md",
        "CLAUDE.md",
        "CLAUDE.local.md",
        ".mcp.json",
        ".claude.json",
        "conftest.py",
        "pyproject.toml",
        "pytest.ini",
        ".pytest.ini",
        "pytest.toml",
        ".pytest.toml",
        "tox.ini",
        "setup.cfg",
        "mypy.ini",
        ".mypy.ini",
        "ruff.toml",
        ".ruff.toml",
        "uv.toml",
        ".python-version",
        "sitecustomize.py",
        "usercustomize.py",
    }
)
# A .pth file adds to the import path, or runs code, when Python starts.
PROTECTED_SUFFIX = ".pth"
# New eval cases and suites arrive as new files here.
OPEN_TO_NEW_FILES = "evals/suites/"
LABEL = "protected-ok"


def needs_owner(status: str, path: str) -> bool:
    parts = path.split("/")
    if parts[-1] in PROTECTED_NAMES or path.endswith(PROTECTED_SUFFIX) or PROTECTED_PART in parts:
        return True
    listed = any(
        path.startswith(entry) if entry.endswith("/") else path == entry for entry in PROTECTED
    )
    return listed and not (status == "A" and path.startswith(OPEN_TO_NEW_FILES))


def protected_changes(base: str) -> list[str]:
    """Git's status letter and path for each protected file that HEAD adds, changes or removes,
    counted from the commit where HEAD left `base`. A new file under evals/suites/ is left out.
    --no-renames shows a rename as the old path removed and the new one added, so moving a
    protected file away counts as removing it."""
    fork = _git("merge-base", base, "HEAD").strip()
    fields = _git("diff", "--name-status", "--no-renames", "-z", fork, "HEAD").split("\0")
    return [
        f"{status} {path}"
        for status, path in zip(fields[0::2], fields[1::2], strict=False)
        if needs_owner(status, path)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="protected_files.py", description=__doc__)
    parser.add_argument("--base", required=True, help="the branch or commit HEAD will merge into")
    parser.add_argument(
        "--approved", action="store_true", help=f"the pull request carries the {LABEL} label"
    )
    args = parser.parse_args(argv)
    found = protected_changes(args.base)
    if not found:
        print("no protected file changed")
        return 0
    print("this branch changes files that only the owner may change:")
    for line in found:
        print(f"  {line}")
    if args.approved:
        print(f"the pull request carries `{LABEL}`, so the owner has approved them")
        return 0
    print(
        f"the owner reads these changes and adds the `{LABEL}` label, "
        "or the branch leaves the files as they were",
        file=sys.stderr,
    )
    return 1


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE, text=True).stdout


if __name__ == "__main__":
    sys.exit(main())
