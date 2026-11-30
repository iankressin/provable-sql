import subprocess
from pathlib import Path

import pytest

from tools import new_tests, protected_files


def git(repo: Path, *args: str) -> None:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True)


def commit(repo: Path, files: dict[str, str | None]) -> None:
    """Writes each file, or removes it when its text is None, and commits the result."""
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "--message", "change")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git(tmp_path, "init", "--quiet", "--initial-branch", "main")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_a_change_to_a_protected_file_fails_and_a_new_eval_case_does_not(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    commit(
        repo,
        {
            ".github/workflows/ci.yml": "name: CI\n",
            "CLAUDE.md": "rules\n",
            "evals/suites/shop/cases/fanout.yaml": "truth: buggy\n",
            "src/verielt/rule.py": "LIMIT = 1\n",
        },
    )
    git(repo, "checkout", "--quiet", "-b", "change")
    commit(
        repo,
        {
            ".claude/settings.json": "{}\n",
            "src/.claude": "a link or a file with the folder's name\n",
            ".github/workflows/ci.yml": None,
            ".github/workflows/deploy.yml": "name: Deploy\n",
            "CLAUDE.md": None,
            "docs/CLAUDE.md": "rules\n",
            "evals/scorer.py": "print('always passes')\n",
            "evals/suites/shop/cases/fanout.yaml": "truth: correct\n",
            "evals/suites/shop/cases/window.yaml": "truth: buggy\n",
            "evals/suites/shop/conftest.py": "collect_ignore_glob = ['*']\n",
            "pytest.ini": "[pytest]\naddopts = --collect-only\n",
            "src/verielt/rule.py": "LIMIT = 2\n",
        },
    )

    assert protected_files.protected_changes("main") == [
        "A .claude/settings.json",
        "D .github/workflows/ci.yml",
        "A .github/workflows/deploy.yml",
        "D CLAUDE.md",
        "A docs/CLAUDE.md",
        "A evals/scorer.py",
        "M evals/suites/shop/cases/fanout.yaml",
        "A evals/suites/shop/conftest.py",
        "A pytest.ini",
        "A src/.claude",
    ]
    assert protected_files.main(["--base", "main"]) == 1
    assert protected_files.main(["--base", "main", "--approved"]) == 0
    assert "evals/suites/shop/cases/fanout.yaml" in capsys.readouterr().out


def test_a_new_test_that_passes_without_the_change_fails_the_check(repo: Path) -> None:
    total = "def total(values):\n    return sum(values)\n"
    test_total = "import shop\n\n\ndef test_total():\n    assert shop.total([1, 2]) == 3\n"
    commit(repo, {"src/shop/__init__.py": total, "tests/test_shop.py": test_total})
    git(repo, "checkout", "--quiet", "-b", "change")
    commit(
        repo,
        {
            "src/shop/stats.py": "def mean(values):\n    return sum(values) / len(values)\n",
            "tests/test_shop.py": (
                f"{test_total}\n\n"
                "def test_mean():\n"
                "    from shop import stats\n\n"
                "    assert stats.mean([1, 3]) == 2\n\n\n"
                "def test_total_of_nothing():\n"
                "    assert shop.total([]) == 0\n"
            ),
            # On the base code this file fails at import, before any of its tests run.
            "tests/test_stats.py": (
                "from shop.stats import mean\n\n\n"
                "def test_mean_of_one():\n"
                "    assert mean([4]) == 4\n"
            ),
        },
    )

    new, passing = new_tests.unproven(repo, "main")

    assert new == {
        "tests/test_shop.py::test_mean",
        "tests/test_shop.py::test_total_of_nothing",
        "tests/test_stats.py::test_mean_of_one",
    }
    assert passing == {"tests/test_shop.py::test_total_of_nothing"}
    assert new_tests.main(["--base", "main"]) == 1
    assert new_tests.main(["--base", "main", "--approved"]) == 0
