"""`ghactivity verify` (redesign plan 5.4, version 1, D43).

In process through CliRunner over the scenario model, with the command's own source factory,
whose HTTP transport the model's replay replaces, and the model's clock; and through the
installed package in a child interpreter over go-gdpr's first-sync recordings. A verify that
never starts exits 1 before any request and leaves the report path as it was; one that starts
exits with verify's code and prints its summary.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from typer.testing import CliRunner

from github_activity_db.cli import common
from github_activity_db.cli import sync as sync_cli
from github_activity_db.cli.app import app
from github_activity_db.config import get_settings
from github_activity_db.db.schema import HEAD_REVISION
from github_activity_db.source import client
from github_activity_db.sync import verify as verification
from github_activity_db.sync.verify import Verification, VerifyOptions
from tests.source.scenario import Scenario
from tests.sync.engine_support import SETTLED, World, project
from tests.sync.records import fetch
from tests.test_cli_sync import CHILD, TRACKING

ROOT = Path(__file__).resolve().parent.parent
runner = CliRunner()
JS = "prebid/Prebid.js"
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_BOX_DRAWING = re.compile(r"[─-╿]")
CLEAN_CLASSES = (
    "Classes: not synced 0, known failure 0, pending 0, halted deletion 0, drift 0, "
    "association drift 0, removed since sync 0, unchecked 0, error 0"
)


def _plain(text: str) -> str:
    return " ".join(_BOX_DRAWING.sub(" ", _ANSI_ESCAPE.sub("", text)).split())


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tracking_toml(world: World) -> str:
    """The world's ``tracking.toml`` as a file the command reads."""
    lines = ["[coverage]", f"floor = {world.floor.strftime('%Y-%m-%dT%H:%M:%SZ')}", ""]
    accepted = world.sync_settings.get("accepted_failures", [])
    if accepted:
        lines += ["[sync]", "accepted_failures = ["]
        lines += [
            f'  {{ repository = "{entry["repository"]}", number = {entry["number"]}, '
            f'reason = "{entry["reason"]}" }},'
            for entry in accepted
        ]
        lines += ["]", ""]
    for entry in world.tracked:
        lines += [
            "[[repositories]]",
            f'owner = "{entry["owner"]}"',
            f'name = "{entry["name"]}"',
            f'group = "{entry["group"]}"',
            "",
        ]
    return "\n".join(lines)


@pytest.fixture
def world(scenario: Scenario, migrated_database: Path) -> Iterator[World]:
    yield World(scenario, migrated_database)


@pytest.fixture
def ghactivity(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[Callable[..., Any]]:
    """Run ``ghactivity`` in process over the world: its database, its ``tracking.toml`` as
    the world lists it when the command runs, the model as GitHub, and the model's clock. The
    summary prints on a plain console wide enough for each line."""
    tracking = tmp_path / "tracking.toml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_SHA", "test")
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("DATABASE_URL", world.url)
    monkeypatch.setenv("TRACKING_CONFIG_PATH", str(tracking))
    monkeypatch.setattr(sync_cli, "console", Console(width=400))
    monkeypatch.setattr(common, "clock", lambda: world.scenario.clock)
    build_github = client.build_github
    monkeypatch.setattr(
        client,
        "build_github",
        lambda auth, *, http_transport=None: build_github(
            auth, http_transport=world.scenario.replay.transport()
        ),
    )
    get_settings.cache_clear()

    def run(*args: str) -> Any:
        tracking.write_text(tracking_toml(world))
        return runner.invoke(app, list(args))

    yield run
    get_settings.cache_clear()


def sync(world: World, ghactivity: Callable[..., Any], code: int = 0) -> None:
    """``ghactivity sync`` once the clock is past the unsettled window, as ``World.sync``
    moves it, so the stored items are settled."""
    world.scenario.clock.advance(SETTLED)
    result = ghactivity("sync")
    assert result.exit_code == code, result.output


def requests(world: World) -> int:
    return len(world.scenario.replay.seen)


def lines(result: Any) -> list[str]:
    return [_ANSI_ESCAPE.sub("", line) for line in result.output.splitlines()]


def test_verify_is_listed_with_its_options() -> None:
    commands = _plain(runner.invoke(app, ["--help"]).stdout)
    options = _plain(runner.invoke(app, ["verify", "--help"]).stdout)

    assert " verify " in commands
    for option in ("--repo", "--exact", "--max-minutes", "--report"):
        assert f" {option} " in options, option


# --------------------------------------------------------------------------------------------
# Verifies that never start
# --------------------------------------------------------------------------------------------
USAGE_ERRORS = [
    pytest.param(
        ["--max-minutes", "1", "--max-minutes", "2"],
        "--max-minutes is given more than once",
        id="max-minutes twice",
    ),
    pytest.param(
        ["--report", "a.json", "--report", "b.json"],
        "--report is given more than once",
        id="report twice",
    ),
    pytest.param(["--repo", "prebid/nope"], "which tracking.toml does not list", id="unknown repo"),
    pytest.param(
        ["--repo", "prebid/Prebid.j\u0455"], "--repo takes an ASCII owner/name", id="non-ASCII repo"
    ),
    pytest.param(["--max-minutes", "0"], "0 is not in the range x>=1", id="max-minutes 0"),
    pytest.param(["--unknown"], "No such option: --unknown", id="unknown option"),
]


@pytest.mark.parametrize(("args", "message"), USAGE_ERRORS)
def test_a_usage_error_exits_1_before_any_request(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path, args: list[str], message: str
) -> None:
    project(world)
    sync(world, ghactivity)
    before = (requests(world), _digest(world.database))

    result = ghactivity("verify", "--report", "report.json", *args)

    assert result.exit_code == 1, result.output
    assert message in _plain(result.output)
    assert (requests(world), _digest(world.database)) == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["test.db", "tracking.toml"]


def test_a_missing_token_exits_1(
    world: World, ghactivity: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project(world)
    monkeypatch.delenv("GITHUB_TOKEN")
    get_settings.cache_clear()

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 1
    assert "GITHUB_TOKEN is not set" in _plain(result.output)
    assert requests(world) == 0
    assert not (tmp_path / "report.json").exists()


def test_an_invalid_tracking_config_exits_1(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    """The world tracks nothing, and a ``tracking.toml`` lists at least one repository."""
    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 1
    assert "invalid tracking config" in _plain(result.output)
    assert requests(world) == 0
    assert not (tmp_path / "report.json").exists()


def test_a_database_not_at_head_exits_1(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    project(world)
    world.execute("UPDATE alembic_version SET version_num = 'older'")
    (tmp_path / "report.json").write_text("an earlier report\n")

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 1
    assert (
        "Verify did not start: the database is at revision older, not the code's head "
        f"{HEAD_REVISION}" in _plain(result.output)
    )
    assert requests(world) == 0
    assert (tmp_path / "report.json").read_text() == "an earlier report\n"


def test_a_missing_database_file_exits_1_and_creates_none(
    world: World, ghactivity: Callable[..., Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    project(world)
    missing = tmp_path / "missing.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{missing}")
    get_settings.cache_clear()

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 1, result.output
    assert "Verify did not start: database file not found" in _plain(result.output)
    assert not missing.exists()
    assert not (tmp_path / "report.json").exists()
    assert requests(world) == 0


def test_a_running_sync_exits_1_and_names_the_run(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    project(world)
    sync(world, ghactivity)
    world.execute(
        "INSERT INTO sync_runs (started_at, status, trigger, code_version, config_source, "
        "config_sha256, graphql_points, rest_calls, items_planned, items_hydrated, "
        "items_deleted, failures) VALUES ('2026-10-17', 'running', 'manual', 'x', 'test', "
        "'0', 0, 0, 0, 0, 0, 0)"
    )
    before = (requests(world), _digest(world.database))
    (tmp_path / "report.json").write_text("an earlier report\n")

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 1
    assert (
        "Verify did not start: sync run 2 is running; verify reads a database no sync is writing"
        in _plain(result.output)
    )
    assert (requests(world), _digest(world.database)) == before
    assert (tmp_path / "report.json").read_text() == "an earlier report\n"


def test_a_report_path_that_cannot_be_opened_exits_1_before_any_request(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    project(world)
    sync(world, ghactivity)
    before = requests(world)

    result = ghactivity("verify", "--report", "absent/report.json")

    assert result.exit_code == 1
    assert (
        "Verify did not start: cannot open the report absent/report.json for writing: "
        "No such file or directory" in _plain(result.output)
    )
    assert requests(world) == before
    assert not (tmp_path / "absent").exists()


# --------------------------------------------------------------------------------------------
# Verifies that start
# --------------------------------------------------------------------------------------------
def test_a_clean_verify_exits_0_and_prints_its_summary(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    project(world, pulls=2)
    sync(world, ghactivity)
    before = _digest(world.database)

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 0, result.output
    assert lines(result) == [
        "Verify: exit 0",
        CLEAN_CLASSES,
        "Child counts: 10 checks, 0 mismatched",
        "GraphQL points 2, REST calls 0, 0 s",
    ]
    document = json.loads((tmp_path / "report.json").read_text())
    assert (document["version"], document["exit_code"], document["exact"]) == (1, 0, False)
    assert _digest(world.database) == before


def mixed(world: World, ghactivity: Callable[..., Any]) -> None:
    """A synced repository with drift, an association change, a draft marked ready (unchecked),
    a removed item, and a child-count mismatch, and a configured repository that does not
    resolve."""
    scenario = world.scenario
    repository, author = project(world, pulls=4)
    repository.pulls[2].set(isDraft=True)
    repository.pulls[4].add("comments", scenario.node("comments", by=author))
    sync(world, ghactivity)
    world.track("prebid/missing")
    repository.pulls[1].touch()
    repository.pulls[2].set(isDraft=False, authorAssociation="MEMBER")
    repository.pulls[3].gone = True
    world.execute("DELETE FROM pr_comments")


def test_a_verify_with_differences_prints_each_repository_that_is_not_clean(
    world: World, ghactivity: Callable[..., Any], tmp_path: Path
) -> None:
    mixed(world, ghactivity)

    result = ghactivity("verify", "--report", "report.json")

    assert result.exit_code == 2, result.output
    assert lines(result) == [
        "Verify: exit 2: fails on unchecked, child_counts, unverified",
        "Classes: not synced 0, known failure 0, pending 0, halted deletion 0, drift 1, "
        "association drift 1, removed since sync 1, unchecked 1, error 0",
        "Child counts: 10 checks, 1 mismatched",
        "prebid/Prebid.js: drift #1; association drift #2; removed since sync #3; unchecked #2",
        "prebid/missing: unverified: RepositoryNotFound: prebid/missing: repository not found",
        "Child count pr_comments: prebid/Prebid.js#4: rows 0, pull_requests.comments_total 1",
        "GraphQL points 4, REST calls 0, 0 s",
    ]
    document = json.loads((tmp_path / "report.json").read_text())
    assert (document["exit_code"], document["failing"]) == (
        2,
        ["unchecked", "child_counts", "unverified"],
    )


def test_exact_also_fails_on_what_the_sync_left_and_says_so(
    world: World, ghactivity: Callable[..., Any]
) -> None:
    project(world)
    project(world, name="dropped")
    sync(world, ghactivity)
    world.untrack("prebid/dropped")

    default = ghactivity("verify")
    exact = ghactivity("verify", "--exact")

    assert (default.exit_code, exact.exit_code) == (0, 2)
    assert lines(default)[0] == "Verify: exit 0"
    assert lines(exact) == [
        "Verify (--exact): exit 2: fails on not_synced",
        CLEAN_CLASSES,
        "Child counts: 10 checks, 0 mismatched",
        "prebid/dropped: not synced (last outcome complete)",
        "GraphQL points 2, REST calls 0, 0 s",
    ]


def test_an_accepted_failure_passes_exact(world: World, ghactivity: Callable[..., Any]) -> None:
    scenario = world.scenario
    project(world, pulls=2)

    def alias_error(body: dict[str, Any]) -> None:
        body["data"]["repository"]["p0"] = None
        body["errors"] = [{"type": "FORBIDDEN", "message": "no", "path": ["repository", "p0"]}]

    scenario.replay.modify(
        alias_error, when=lambda seen: seen.operation == "PullRequestBatch", times=2
    )
    sync(world, ghactivity, code=2)

    unaccepted = ghactivity("verify", "--exact")
    world.sync_settings["accepted_failures"] = [{"repository": JS, "number": 1, "reason": "known"}]
    accepted = ghactivity("verify", "--exact")

    assert (unaccepted.exit_code, accepted.exit_code) == (2, 0)
    assert lines(unaccepted)[0] == "Verify (--exact): exit 2: fails on known_failure"
    assert lines(accepted)[0] == "Verify (--exact): exit 0"
    assert lines(accepted)[3] == "prebid/Prebid.js: known failure #1"


def test_max_minutes_stops_verify_with_a_timeout(
    world: World, ghactivity: Callable[..., Any]
) -> None:
    scenario = world.scenario
    project(world)
    sync(world, ghactivity)
    scenario.after("Resolve", lambda: scenario.clock.advance(60))
    before = requests(world)

    result = ghactivity("verify", "--max-minutes", "1")

    assert result.exit_code == 1, result.output
    assert requests(world) == before + 1
    assert lines(result)[0] == "Verify: exit 1: fails on unverified"
    assert lines(result)[-2:] == [
        "GraphQL points 1, REST calls 0, 60 s",
        "Error: timeout: the --max-minutes deadline was reached",
    ]


def test_a_verify_that_can_verify_no_repository_exits_1(
    world: World, ghactivity: Callable[..., Any]
) -> None:
    world.track("prebid/missing")

    result = ghactivity("verify")

    assert result.exit_code == 1, result.output
    assert lines(result) == [
        "Verify: exit 1: fails on unverified",
        CLEAN_CLASSES,
        "Child counts: 10 checks, 0 mismatched",
        "prebid/missing: unverified: RepositoryNotFound: prebid/missing: repository not found",
        "GraphQL points 1, REST calls 0, 0 s",
        "Error: every repository verify attempted is unverified",
    ]


@pytest.mark.parametrize("exact", [False, True])
def test_every_option_reaches_verify(
    world: World,
    ghactivity: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    exact: bool,
) -> None:
    """A spy in verify's place records the options it is called with, and the command exits
    with the code it returns."""
    project(world)
    project(world, name="other")
    project(world, name="third")
    called: list[VerifyOptions] = []

    async def spy(options: VerifyOptions, **kwargs: Any) -> Verification:
        called.append(options)
        return Verification(
            exit_code=2,
            exact=options.exact,
            complete=True,
            reason=None,
            failing=("error",),
            repositories=(),
            differences=(),
            child_counts=(),
            graphql_points=0,
            rest_calls=0,
            seconds=0.0,
        )

    monkeypatch.setattr(verification, "verify", spy)
    args = ["--repo", "PREBID/THIRD", "--repo", JS, "--max-minutes", "30", "--report", "r.json"]

    result = ghactivity("verify", *args, *(["--exact"] if exact else []))

    assert result.exit_code == 2, result.output
    (options,) = called
    entries = get_settings().tracking_config().config.repositories
    # tracking.toml order, the two named.
    assert options.repositories == (entries[0], entries[2])
    assert (options.exact, options.max_minutes, options.report) == (exact, 30, Path("r.json"))
    assert options.database_url == world.url
    assert options.config.source == str(tmp_path / "tracking.toml")
    assert requests(world) == 0


def test_without_options_verify_covers_every_repository_with_no_deadline_or_report(
    world: World, ghactivity: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    project(world)
    called: list[VerifyOptions] = []
    real = verification.verify

    async def spy(options: VerifyOptions, **kwargs: Any) -> Verification:
        called.append(options)
        return await real(options, **kwargs)

    monkeypatch.setattr(verification, "verify", spy)

    result = ghactivity("verify")

    assert result.exit_code == 0, result.output
    (options,) = called
    assert (options.repositories, options.exact, options.max_minutes, options.report) == (
        None,
        False,
        None,
        None,
    )


# --------------------------------------------------------------------------------------------
# Through the installed package
# --------------------------------------------------------------------------------------------
# A child started with SIGINT ignored inherits that; Python then installs no handler of its own,
# so the setup installs Python's default, as at a terminal.
# The replay answers within one step of the event loop, where a real connection waits on the
# network: this transport gives the loop a turn after each answer, so the cancellation a SIGINT
# asks for reaches verify at its next request, as it would on a connection.
INTERRUPT_AT_THE_INDEX = """\
import asyncio, os, signal
import httpx
signal.signal(signal.SIGINT, signal.default_int_handler)
class Yielding(httpx.AsyncBaseTransport):
    def __init__(self, inner):
        self.inner = inner
    async def handle_async_request(self, request):
        response = await self.inner.handle_async_request(request)
        await asyncio.sleep(0)
        return response
client.build_github = lambda auth, *, http_transport=None: build_github(
    auth, http_transport=Yielding(replay.transport())
)
replay.modify(
    lambda body: os.kill(os.getpid(), signal.SIGINT),
    when=lambda seen: seen.operation == "PullRequestIndex",
)
"""


@pytest.fixture
def tracking(tmp_path: Path) -> Path:
    path = tmp_path / "tracking.toml"
    path.write_text(TRACKING)
    return path


def _child(
    args: list[str],
    *,
    database: Path,
    tracking: Path,
    cwd: Path,
    setup: str = "",
    stdout: int = subprocess.PIPE,
) -> subprocess.CompletedProcess[str]:
    """Run the installed package in an isolated interpreter over go-gdpr's first-sync
    recordings, as ``tests/test_cli_sync.py`` does, after ``setup``."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GITHUB_SHA": "test",
        "GITHUB_TOKEN": "test-token",
        "DATABASE_URL": f"sqlite+aiosqlite:///{database}",
        "TRACKING_CONFIG_PATH": str(tracking),
    }
    script = CHILD.format(root=str(ROOT), setup=setup, args=args)
    return subprocess.run(
        [sys.executable, "-I", "-c", script],
        stdout=stdout,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=cwd,
        timeout=120,
        check=False,
    )


def test_the_installed_command_verifies_the_database_its_sync_wrote(
    migrated_database: Path, tracking: Path, tmp_path: Path
) -> None:
    synced = _child(["sync"], database=migrated_database, tracking=tracking, cwd=tmp_path)
    assert synced.returncode == 0, synced.stderr
    before = _digest(migrated_database)

    verified = _child(
        ["verify", "--exact", "--report", "report.json"],
        database=migrated_database,
        tracking=tracking,
        cwd=tmp_path,
    )

    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert verified.stdout.splitlines() == [
        "Verify (--exact): exit 0",
        CLEAN_CLASSES,
        "Child counts: 10 checks, 0 mismatched",
        "GraphQL points 2, REST calls 0, 0 s",
    ]
    document = json.loads((tmp_path / "report.json").read_text())
    assert (document["exit_code"], document["exact"], document["complete"]) == (0, True, True)
    # go-gdpr's 11 pull requests, each compared by every pull-request check.
    assert {name: check["parents"] for name, check in document["child_counts"].items()} == {
        **dict.fromkeys(document["child_counts"], 11),
        "repo_labels": 1,
    }
    assert _digest(migrated_database) == before
    assert fetch(migrated_database, "SELECT count(*) AS n FROM sync_runs") == [{"n": 1}]

    usage = _child(
        ["verify", "--report", "a.json", "--report", "b.json"],
        database=migrated_database,
        tracking=tracking,
        cwd=tmp_path,
    )
    assert usage.returncode == 1, usage.stderr
    assert "--report is given more than once" in _plain(usage.stderr)


def test_a_closed_stdout_keeps_verifys_exit_code(
    migrated_database: Path, tracking: Path, tmp_path: Path
) -> None:
    """``ghactivity verify | true``: the summary is not printed, stderr says so, and the command
    exits with verify's code, here 0 under --exact after go-gdpr's sync."""
    synced = _child(["sync"], database=migrated_database, tracking=tracking, cwd=tmp_path)
    assert synced.returncode == 0, synced.stderr
    read, write = os.pipe()
    os.close(read)
    try:
        child = _child(
            ["verify", "--exact"],
            database=migrated_database,
            tracking=tracking,
            cwd=tmp_path,
            stdout=write,
        )
    finally:
        os.close(write)

    assert child.returncode == 0, child.stderr
    assert child.stderr == "The summary could not be printed: BrokenPipeError\n"


def test_a_sigint_exits_130_and_writes_the_report(
    migrated_database: Path, tracking: Path, tmp_path: Path
) -> None:
    """A first SIGINT under asyncio.run cancels verify's task: it writes its report with 130,
    re-raises, and the command exits 130 (5.4)."""
    synced = _child(["sync"], database=migrated_database, tracking=tracking, cwd=tmp_path)
    assert synced.returncode == 0, synced.stderr
    before = _digest(migrated_database)

    interrupted = _child(
        ["verify", "--report", "report.json"],
        database=migrated_database,
        tracking=tracking,
        cwd=tmp_path,
        setup=INTERRUPT_AT_THE_INDEX,
    )

    assert interrupted.returncode == 130, interrupted.stdout + interrupted.stderr
    document = json.loads((tmp_path / "report.json").read_text())
    assert (document["exit_code"], document["complete"], document["reason"]) == (
        130,
        False,
        "interrupted",
    )
    assert _digest(migrated_database) == before
