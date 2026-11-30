"""scripts/scheduled_sync.py, the steps of the scheduled sync that read files (redesign plan D41).

Inputs are what D39 allows: tracking.toml files and GitHub release responses the test writes,
databases the migrations built, with valid rows written through ``tests/db/seed.py``, and times
given on the command line (D40: the script reads no clock).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import insert, update

from github_activity_db.db.models import RepoSyncState
from github_activity_db.db.schema import SCHEMA_VERSION
from github_activity_db.tracking import TrackingConfigError, load_tracking_config
from tests.db.seed import T0, Seed, connect

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "scheduled_sync.py"
WORKFLOW = ROOT / ".github" / "workflows" / "sync.yml"

TRACKING = """\
[coverage]
floor = 2023-01-01T00:00:00Z

[[repositories]]
owner = "prebid"
name = "Prebid.js"
group = "Client"

[[repositories]]
owner = "prebid"
name = "go-gdpr"
group = "Server"

[[repositories]]
owner = "prebid"
name = "openrtb"
group = "Server"
"""


def _script(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *(str(arg) for arg in args)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", "")},
        timeout=120,
    )


def _refused(result: subprocess.CompletedProcess[str], reason: str) -> None:
    assert (result.returncode, result.stdout, result.stderr) == (1, "", f"refused: {reason}\n")


def _config(tmp_path: Path, text: str = TRACKING) -> Path:
    path = tmp_path / "tracking.toml"
    path.write_text(text)
    return path


# public-config ----------------------------------------------------------------------------------


def _public(
    tmp_path: Path, *skip: str, config: Path | None = None
) -> tuple[subprocess.CompletedProcess[str], Path]:
    out = tmp_path / "tracking.public.toml"
    args: list[str | Path] = ["public-config", "--out", out]
    if config is not None:
        args += ["--config", config]
    if skip:
        args += ["--skip", *skip]
    return _script(*args), out


def test_public_config_writes_tracking_toml_without_the_skipped_entries(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result, out = _public(tmp_path, "PREBID/go-gdpr", config=config)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == f"config={out}\nrepos=prebid/Prebid.js prebid/openrtb\n"
    original, written = load_tracking_config(config), load_tracking_config(out)
    assert written.full_names == ["prebid/Prebid.js", "prebid/openrtb"]
    assert written.model_copy(update={"repositories": original.repositories}) == original
    assert out.read_text() == TRACKING.replace(
        '[[repositories]]\nowner = "prebid"\nname = "go-gdpr"\ngroup = "Server"\n\n', ""
    )


def test_public_config_keeps_a_table_that_follows_a_skipped_entry(tmp_path: Path) -> None:
    text = (
        TRACKING + '\n[automation]\nemails = [{ email = "bot@example.test", reason = "a bot" }]\n'
    )
    config = _config(tmp_path, text)
    result, out = _public(tmp_path, "prebid/openrtb", config=config)
    assert (result.returncode, result.stderr) == (0, "")
    written = load_tracking_config(out)
    assert written.full_names == ["prebid/Prebid.js", "prebid/go-gdpr"]
    assert [entry.email for entry in written.automation.emails] == ["bot@example.test"]


def test_public_config_without_a_skip_list_keeps_every_repository(tmp_path: Path) -> None:
    config = _config(tmp_path)
    result, out = _public(tmp_path, config=config)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == (
        f"config={out}\nrepos=prebid/Prebid.js prebid/go-gdpr prebid/openrtb\n"
    )
    assert out.read_text() == TRACKING


def test_public_config_refuses_a_skip_entry_tracking_toml_does_not_list(tmp_path: Path) -> None:
    result, out = _public(tmp_path, "prebid/go-gdpr", "prebid/gone", config=_config(tmp_path))
    _refused(result, "--skip names a repository tracking.toml does not list: prebid/gone")
    assert not out.exists()


def test_public_config_refuses_a_skip_list_that_leaves_nothing(tmp_path: Path) -> None:
    skip = ("prebid/Prebid.js", "prebid/go-gdpr", "prebid/openrtb")
    result, out = _public(tmp_path, *skip, config=_config(tmp_path))
    _refused(result, "--skip leaves no repository to sync")
    assert not out.exists()


def test_public_config_refuses_a_tracking_file_that_fails_validation(tmp_path: Path) -> None:
    config = _config(tmp_path, TRACKING.replace("[coverage]", ""))
    with pytest.raises(TrackingConfigError) as raised:
        load_tracking_config(config)
    result, out = _public(tmp_path, config=config)
    _refused(result, f"cannot read tracking.toml: {raised.value}")
    assert not out.exists()


def test_public_config_refuses_a_result_that_does_not_load(tmp_path: Path) -> None:
    """An accepted failure naming the skipped repository leaves a file that fails validation."""
    text = TRACKING.replace(
        "[[repositories]]",
        '[sync]\naccepted_failures = [{ repository = "prebid/go-gdpr", number = 1, reason = "r" }]'
        "\n\n[[repositories]]",
        1,
    )
    config = _config(tmp_path, text)
    result, out = _public(tmp_path, "prebid/go-gdpr", config=config)
    written = tmp_path / "expected.toml"
    written.write_text(
        text.replace(
            '[[repositories]]\nowner = "prebid"\nname = "go-gdpr"\ngroup = "Server"\n\n', ""
        )
    )
    with pytest.raises(TrackingConfigError) as raised:
        load_tracking_config(written)
    _refused(
        result,
        "tracking.toml without the skipped repositories does not load: "
        + str(raised.value).replace(str(written), str(out)),
    )
    assert not out.exists()


def _workflow_skip_list() -> list[str]:
    """The private repositories sync.yml's SKIP names (D41 Phase 1)."""
    (line,) = [line for line in WORKFLOW.read_text().splitlines() if line.startswith("  SKIP: ")]
    return line.removeprefix("  SKIP: ").split()


def test_the_workflow_syncs_tracking_toml_without_exactly_the_private_repositories(
    tmp_path: Path,
) -> None:
    skip = _workflow_skip_list()
    assert skip == [
        "prebid/prebid-agent-skills",
        "prebid/repo-activity-dashboard",
        "prebid/prebidjs-releaser",
        "prebid/automation-testing",
        "prebid/pbs-review-tooling",
    ]
    result, out = _public(tmp_path, *skip)
    assert (result.returncode, result.stderr) == (0, "")
    packaged = load_tracking_config()
    expected = [name for name in packaged.full_names if name not in skip]
    assert result.stdout == f"config={out}\nrepos={' '.join(expected)}\n"
    written = load_tracking_config(out)
    assert written.full_names == expected
    assert written.model_copy(update={"repositories": packaged.repositories}) == packaged
    # Every skipped name is configured, so exactly five fewer are synced than tracked: 26 of 31.
    assert len(packaged.full_names) - len(expected) == len(skip) == 5
    assert (len(packaged.full_names), len(expected)) == (31, 26)


# assets -----------------------------------------------------------------------------------------


def _asset(name: str, state: str = "uploaded") -> dict[str, object]:
    """One asset as GitHub's release response lists it, with the fields the script reads."""
    return {"name": name, "state": state, "id": len(name), "size": 1}


def _release(tmp_path: Path, *assets: dict[str, object]) -> Path:
    path = tmp_path / "release.json"
    path.write_text(json.dumps({"tag_name": "db", "assets": list(assets)}))
    return path


STATES = [f"state-2026110{day}T101700Z.db.gz" for day in (1, 2, 3, 4)]


def test_assets_names_the_newest_uploaded_state(tmp_path: Path) -> None:
    """The newest of the four uploaded states; an unfinished newer upload and other assets are
    passed over. What to delete is the publish job's to read from the release, not this
    output's."""
    release = _release(
        tmp_path,
        _asset(STATES[2]),
        _asset(STATES[0]),
        _asset("state-20261105T101700Z.db.gz", state="starter"),
        _asset(STATES[3]),
        _asset("dashboard-v2.db.gz"),
        _asset(STATES[1]),
        _asset("notes.txt"),
    )
    result = _script("assets", release)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout.splitlines() == [
        f"latest_state={STATES[3]}",
        "latest_state_at=2026-11-04T10:17:00Z",
    ]


def test_assets_refuses_a_state_name_that_is_not_a_utc_time(tmp_path: Path) -> None:
    """The pattern's digits alone admit month 13; the name is refused, not a traceback."""
    impossible = "state-20261399T999999Z.db.gz"
    result = _script("assets", _release(tmp_path, _asset(STATES[0]), _asset(impossible)))
    _refused(result, f"{impossible}: the state snapshot's name is not a UTC time")


@pytest.mark.parametrize(
    "assets",
    [
        pytest.param([], id="no assets"),
        pytest.param([_asset(STATES[0], state="starter")], id="only an unfinished upload"),
        pytest.param([_asset("dashboard-v2.db.gz")], id="only the dashboard copy"),
    ],
)
def test_assets_refuses_a_release_without_an_uploaded_state(
    tmp_path: Path, assets: list[dict[str, object]]
) -> None:
    result = _script("assets", _release(tmp_path, *assets))
    _refused(result, "the release holds no uploaded state snapshot (state-<UTC time>.db.gz)")


def test_assets_refuses_a_response_without_an_assets_list(tmp_path: Path) -> None:
    path = tmp_path / "release.json"
    path.write_text(json.dumps({"message": "Not Found", "status": "404"}))
    _refused(_script("assets", path), "the release response has no assets list")


def test_assets_refuses_a_response_that_is_not_json(tmp_path: Path) -> None:
    path = tmp_path / "release.json"
    path.write_text("<html>")
    with pytest.raises(json.JSONDecodeError) as raised:
        json.loads("<html>")
    _refused(_script("assets", path), f"cannot read the release response: {raised.value}")


# due --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("interval", "now", "due"),
    [
        pytest.param("2", "2026-11-08T11:29:59Z", "false", id="a second short of 2h less 30m"),
        pytest.param("2", "2026-11-08T11:30:00Z", "true", id="exactly 2h less 30m"),
        pytest.param("2", "2026-11-08T13:00:00Z", "true", id="3h"),
        pytest.param("1", "2026-11-08T10:29:59Z", "false", id="1h interval, 29m59s"),
        pytest.param("1", "2026-11-08T10:30:00Z", "true", id="1h interval, 30m"),
        pytest.param("2", "2026-11-08T10:00:00Z", "false", id="now at the snapshot"),
        pytest.param("168", "2026-11-15T09:30:00Z", "true", id="a week less 30m"),
    ],
)
def test_due_after_the_interval_less_30_minutes(interval: str, now: str, due: str) -> None:
    result = _script(
        "due", "--interval-hours", interval, "--last", "2026-11-08T10:00:00Z", "--now", now
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, f"due={due}\n", "")


def test_due_refuses_a_snapshot_named_after_now() -> None:
    """A snapshot named in the future would make every run 'not due' until then, silently."""
    result = _script(
        "due",
        "--interval-hours",
        "2",
        "--last",
        "2026-11-08T10:00:00Z",
        "--now",
        "2026-11-08T09:59:59Z",
    )
    _refused(
        result,
        "the newest state snapshot is named 2026-11-08T10:00:00Z, after now "
        "(2026-11-08T09:59:59Z): no run would be due until then",
    )


@pytest.mark.parametrize("interval", ["0", "169", "", "1.5", "-2", "two"])
def test_due_refuses_an_interval_outside_1_to_168_whole_hours(interval: str) -> None:
    result = _script(
        "due",
        "--interval-hours",
        interval,
        "--last",
        "2026-11-08T10:00:00Z",
        "--now",
        "2026-11-08T12:00:00Z",
    )
    _refused(result, f"--interval-hours must be a whole number from 1 to 168, not {interval!r}")


@pytest.mark.parametrize("value", ["2026-11-08 10:00:00", "2026-11-08T10:00:00+00:00", ""])
def test_due_refuses_a_time_not_in_utc_z_form(value: str) -> None:
    result = _script(
        "due", "--interval-hours", "2", "--last", value, "--now", "2026-11-08T12:00:00Z"
    )
    _refused(result, f"--last must be UTC like 2026-11-08T14:17:00Z, not {value!r}")


# last-run ---------------------------------------------------------------------------------------


def test_last_run_is_0_on_a_database_without_runs(migrated_database: Path) -> None:
    result = _script("last-run", migrated_database)
    assert (result.returncode, result.stdout, result.stderr) == (0, "last_run=0\n", "")


def test_last_run_is_the_highest_sync_run_id(migrated_database: Path) -> None:
    with connect(migrated_database) as connection:
        seed = Seed(connection)
        ids = [seed.sync_run(status="complete", exit_code=0, finished_at=T0) for _ in range(3)]
    result = _script("last-run", migrated_database)
    assert (result.returncode, result.stdout, result.stderr) == (0, f"last_run={max(ids)}\n", "")


def test_last_run_refuses_a_missing_file_and_does_not_create_it(tmp_path: Path) -> None:
    missing = tmp_path / "activity.db"
    _refused(_script("last-run", missing), f"{missing}: no such database file")
    assert not missing.exists()


# check ------------------------------------------------------------------------------------------


def _synced(
    database: Path,
    outcomes: dict[str, str | None],
    *,
    exit_code: int = 0,
    running: bool = False,
    failed_items: frozenset[str] = frozenset(),
) -> tuple[int, int]:
    """An earlier closed run, then a run that synced each repository in ``outcomes`` with that
    outcome (None: stored, last synced by the earlier run). As the engine's close does, a
    repository ``complete`` without failed items gets ``last_success_at`` equal to the run's
    ``finished_at``; one named in ``failed_items`` keeps the earlier value. A running run has
    written no exit code and no outcome yet, as ``claim_run`` leaves it. Returns (earlier, run)."""
    with connect(database) as connection:
        seed = Seed(connection)
        earlier = seed.sync_run(status="complete", exit_code=0, finished_at=T0)
        stored = {name: seed.repository(name) for name in outcomes}
        for name in outcomes:
            connection.execute(
                insert(RepoSyncState).values(
                    repository_id=stored[name],
                    last_run_id=earlier,
                    last_outcome="complete",
                    last_success_at=T0,
                )
            )
        if running:
            return earlier, seed.sync_run()
        finished = T0 + timedelta(hours=1)
        run = seed.sync_run(status="complete", exit_code=exit_code, finished_at=finished)
        for name, outcome in outcomes.items():
            if outcome is None:
                continue
            values: dict[str, object] = {"last_run_id": run, "last_outcome": outcome}
            if outcome == "complete" and name not in failed_items:
                values["last_success_at"] = finished
            connection.execute(
                update(RepoSyncState)
                .where(RepoSyncState.repository_id == stored[name])
                .values(**values)
            )
    return earlier, run


def _check(
    database: Path, after: int, *repos: str, sync_exit: int = 0, version: int = SCHEMA_VERSION
) -> subprocess.CompletedProcess[str]:
    args: list[str | Path] = ["check", database, "--after-run", str(after)]
    args += ["--sync-exit", str(sync_exit), "--dashboard-version", str(version)]
    for repo in repos:
        args += ["--repo", repo]
    return _script(*args)


def test_check_publishes_when_every_repository_completed_in_the_run(
    migrated_database: Path,
) -> None:
    earlier, run = _synced(
        migrated_database, {"prebid/Prebid.js": "complete", "prebid/go-gdpr": "complete"}
    )
    result = _check(migrated_database, earlier, "prebid/prebid.js", "prebid/go-gdpr")
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == f"run_id={run}\npublish_dashboard=true\n"


def test_check_holds_the_dashboard_copy_for_each_repository_not_complete(
    migrated_database: Path,
) -> None:
    earlier, run = _synced(
        migrated_database,
        {
            "prebid/Prebid.js": "time_limited",
            "prebid/go-gdpr": "failed",
            "prebid/openrtb": None,
            "prebid/salesagent": "complete",
        },
    )
    with connect(migrated_database) as connection:
        Seed(connection).repository("prebid/prebid-cache")
    result = _check(
        migrated_database,
        earlier,
        "prebid/Prebid.js",
        "prebid/go-gdpr",
        "prebid/openrtb",
        "prebid/salesagent",
        "prebid/prebid-cache",
        "prebid/user-sync",
    )
    assert result.returncode == 0
    assert result.stdout == f"run_id={run}\npublish_dashboard=false\n"
    assert result.stderr.splitlines() == [
        "dashboard copy held: prebid/Prebid.js: time_limited",
        "dashboard copy held: prebid/go-gdpr: failed",
        f"dashboard copy held: prebid/openrtb: last synced by run {earlier}",
        "dashboard copy held: prebid/prebid-cache: never synced",
        "dashboard copy held: prebid/user-sync: not stored",
    ]


def test_check_holds_the_dashboard_copy_for_another_schema_version(
    migrated_database: Path,
) -> None:
    earlier, run = _synced(migrated_database, {"prebid/Prebid.js": "complete"})
    result = _check(migrated_database, earlier, "prebid/Prebid.js", version=SCHEMA_VERSION + 1)
    assert (result.returncode, result.stdout) == (0, f"run_id={run}\npublish_dashboard=false\n")
    assert result.stderr == (
        f"dashboard copy held: schema version {SCHEMA_VERSION}; the dashboard reads "
        f"{SCHEMA_VERSION + 1}\n"
    )


def test_check_publishes_a_run_that_exited_2_when_every_repository_succeeded(
    migrated_database: Path,
) -> None:
    """Exit 2 for a reason outside the synced repositories: each one still succeeded."""
    earlier, run = _synced(migrated_database, {"prebid/Prebid.js": "complete"}, exit_code=2)
    result = _check(migrated_database, earlier, "prebid/Prebid.js", sync_exit=2)
    assert (result.returncode, result.stderr) == (0, "")
    assert result.stdout == f"run_id={run}\npublish_dashboard=true\n"


def test_check_holds_the_dashboard_copy_for_a_repository_with_failed_items(
    migrated_database: Path,
) -> None:
    earlier, run = _synced(
        migrated_database,
        {"prebid/Prebid.js": "complete", "prebid/go-gdpr": "complete"},
        exit_code=2,
        failed_items=frozenset({"prebid/go-gdpr"}),
    )
    result = _check(migrated_database, earlier, "prebid/Prebid.js", "prebid/go-gdpr", sync_exit=2)
    assert (result.returncode, result.stdout) == (0, f"run_id={run}\npublish_dashboard=false\n")
    assert result.stderr == "dashboard copy held: prebid/go-gdpr: complete, with failed items\n"


def test_check_holds_the_dashboard_copy_for_a_tracked_repository_the_run_did_not_sync(
    migrated_database: Path,
) -> None:
    earlier, run = _synced(
        migrated_database, {"prebid/Prebid.js": "complete", "prebid/openrtb": None}
    )
    with connect(migrated_database) as connection:
        Seed(connection).repository("prebid/retired", is_tracked=False)
    result = _check(migrated_database, earlier, "prebid/Prebid.js")
    assert (result.returncode, result.stdout) == (0, f"run_id={run}\npublish_dashboard=false\n")
    # An untracked stored repository (prebid/retired) is not one the run should have synced.
    assert result.stderr == (
        "dashboard copy held: prebid/openrtb: stored and tracked, not synced by this run\n"
    )


def test_check_refuses_when_no_run_is_newer(migrated_database: Path) -> None:
    _, run = _synced(migrated_database, {"prebid/Prebid.js": "complete"})
    _refused(
        _check(migrated_database, run, "prebid/Prebid.js"),
        f"expected exactly one sync run newer than {run}, found 0",
    )


def test_check_refuses_when_two_runs_are_newer(migrated_database: Path) -> None:
    earlier, _ = _synced(migrated_database, {"prebid/Prebid.js": "complete"})
    _refused(
        _check(migrated_database, earlier - 1, "prebid/Prebid.js"),
        f"expected exactly one sync run newer than {earlier - 1}, found 2",
    )


def test_check_refuses_a_run_that_is_not_closed(migrated_database: Path) -> None:
    earlier, run = _synced(migrated_database, {"prebid/Prebid.js": "complete"}, running=True)
    _refused(
        _check(migrated_database, earlier, "prebid/Prebid.js"),
        f"sync run {run} is not closed (status running)",
    )


def test_check_refuses_a_run_closed_with_another_exit_code(migrated_database: Path) -> None:
    earlier, run = _synced(migrated_database, {"prebid/Prebid.js": "complete"}, exit_code=2)
    _refused(
        _check(migrated_database, earlier, "prebid/Prebid.js", sync_exit=0),
        f"sync run {run} closed with exit code 2, the sync exited 0",
    )


def test_check_refuses_without_a_repository(migrated_database: Path) -> None:
    earlier, _ = _synced(migrated_database, {"prebid/Prebid.js": "complete"})
    _refused(_check(migrated_database, earlier), "check needs at least one --repo")


def _not_a_run_record(tmp_path: Path) -> Path:
    """An SQLite file the test writes with no sync_runs table, as a wrong path would give."""
    path = tmp_path / "other.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY)")
    return path


def test_last_run_and_check_refuse_a_file_without_run_records(tmp_path: Path) -> None:
    path = _not_a_run_record(tmp_path)
    _refused(_script("last-run", path), f"{path}: cannot read sync_runs: no such table: sync_runs")
    _refused(
        _check(path, 0, "prebid/Prebid.js"),
        f"{path}: cannot read the run records: no such table: sync_runs",
    )


# snapshot ---------------------------------------------------------------------------------------


def _seeded(database: Path) -> dict[str, int]:
    """Two repositories, one pull request each, their authors, and one closed run."""
    with connect(database) as connection:
        seed = Seed(connection)
        seed.sync_run(status="complete", exit_code=0, finished_at=T0)
        for number, name in enumerate(("prebid/Prebid.js", "prebid/go-gdpr"), start=1):
            author = seed.user(name.split("/")[1])
            seed.pull_request(seed.repository(name), number, author_id=author)
    return {"repositories": 2, "pull_requests": 2, "github_users": 2, "sync_runs": 1}


def test_snapshot_writes_a_checked_gzipped_copy(migrated_database: Path, tmp_path: Path) -> None:
    counts = _seeded(migrated_database)
    out = tmp_path / "out" / "state-20261108T141700Z.db.gz"
    out.parent.mkdir()
    result = _script("snapshot", migrated_database, out)
    assert (result.returncode, result.stderr) == (0, "")
    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    # The foreign keys the schema declares, counted table by table from the source.
    with closing(sqlite3.connect(migrated_database)) as connection:
        tables = [
            name
            for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        ]
        foreign_keys = sum(
            len(connection.execute(f"PRAGMA foreign_key_list({table})").fetchall())
            for table in tables
        )
    assert foreign_keys > 0
    assert result.stdout.splitlines() == [
        f"sha256={digest}",
        f"user_version={SCHEMA_VERSION}",
        "journal_header=0101",
        "integrity_check=ok",
        f"foreign_keys_checked={foreign_keys}",
        "foreign_key_violations=0",
        *(f"{table}={count}" for table, count in counts.items()),
    ]
    assert sorted(path.name for path in out.parent.iterdir()) == [out.name]
    copy = tmp_path / "copy.db"
    copy.write_bytes(gzip.decompress(out.read_bytes()))
    assert copy.read_bytes()[18:20] == b"\x01\x01"
    with closing(sqlite3.connect(copy)) as connection:
        assert connection.execute("PRAGMA user_version").fetchall() == [(SCHEMA_VERSION,)]
        assert connection.execute("SELECT count(*) FROM pull_requests").fetchall() == [(2,)]


def test_snapshot_gives_the_same_bytes_for_the_same_database(
    migrated_database: Path, tmp_path: Path
) -> None:
    _seeded(migrated_database)
    outs = []
    reports = []
    for folder in ("first", "second"):
        out = tmp_path / folder / "state-20261108T141700Z.db.gz"
        out.parent.mkdir()
        result = _script("snapshot", migrated_database, out)
        assert (result.returncode, result.stderr) == (0, "")
        outs.append(out.read_bytes())
        reports.append(result.stdout)
    assert outs[0] == outs[1]
    assert reports[0] == reports[1]
    assert reports[0].splitlines()[0] == f"sha256={hashlib.sha256(outs[0]).hexdigest()}"
    assert gzip.decompress(outs[0])[:16] == b"SQLite format 3\x00"


def test_snapshot_refuses_a_name_not_ending_in_db_gz(
    migrated_database: Path, tmp_path: Path
) -> None:
    out = tmp_path / "state.gz"
    _refused(
        _script("snapshot", migrated_database, out),
        f"{out}: the snapshot's name must end in .db.gz",
    )
    assert not out.exists()


def test_snapshot_refuses_to_overwrite_and_leaves_the_file(
    migrated_database: Path, tmp_path: Path
) -> None:
    out = tmp_path / "state-20261108T141700Z.db.gz"
    out.write_bytes(b"kept")
    _refused(_script("snapshot", migrated_database, out), f"{out} already exists")
    assert out.read_bytes() == b"kept"


def test_snapshot_refuses_a_missing_database_and_writes_nothing(tmp_path: Path) -> None:
    missing = tmp_path / "activity.db"
    out = tmp_path / "state-20261108T141700Z.db.gz"
    _refused(_script("snapshot", missing, out), f"{missing}: no such database file")
    assert sorted(path.name for path in tmp_path.iterdir()) == []
