"""The repository's .gitignore: no SQLite database file is committed (redesign plan D46).

Until 2026-12-01 the repository-root github_activity.db was tracked, through an exception to the
``*.db`` rule that D46 removed with the file. git answers for each path from the checkout's
.gitignore alone: ``--no-index`` asks the rules whatever the index holds, and the environment
gives git no user-level ignore file.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.support import git_environment

REPO_ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")


def ignored(path: str, home: Path) -> bool:
    assert GIT is not None
    result = subprocess.run(
        [GIT, "check-ignore", "--no-index", "--quiet", path],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        env=git_environment(home),
        timeout=60,
    )
    assert result.returncode in (0, 1), result.stderr
    return result.returncode == 0


@pytest.mark.parametrize(
    "path",
    [
        # The name the tracked file had, at the root: ignored since D46 removed its exception.
        "github_activity.db",
        "github_activity.local.db",
        "data/github_activity.db",
        "scratch.db",
    ],
)
def test_database_files_are_ignored(tmp_path: Path, path: str) -> None:
    assert ignored(path, tmp_path)


@pytest.mark.parametrize(
    "path",
    [
        "x.db-journal",
        "x.sqlite-journal",
        "x.sqlite3-wal",
        "x.sqlite-shm",
        "github_activity.db-journal",
        "github_activity.db-wal",
        "github_activity.db-shm",
    ],
)
def test_transient_files_are_ignored(tmp_path: Path, path: str) -> None:
    assert ignored(path, tmp_path)


@pytest.mark.parametrize("path", ["docs/database.md", "tests/db/rows_at_2d2ba76b177c.sql"])
def test_files_that_are_no_database_are_not_ignored(tmp_path: Path, path: str) -> None:
    assert (REPO_ROOT / path).is_file()
    assert not ignored(path, tmp_path)
