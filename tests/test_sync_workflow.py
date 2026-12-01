"""The shell steps of .github/workflows/sync.yml (redesign plan D41), run as GitHub runs them.

Each test takes a step's ``run:`` script from the workflow file and runs it under
``bash --noprofile --norc -eo pipefail`` with the workflow's ``env:``, the variables GitHub sets,
and the step's own inputs. Stand-ins on PATH answer for ``gh``, ``uv``, ``date``, and ``curl``:
``gh`` keeps a release's asset list in a JSON file and changes it as GitHub does on upload,
delete, and rename, and answers the lists of workflow artifacts from files the test writes (D39:
a stub of responses GitHub sends); ``uv`` records its arguments and answers as the test says,
writes the ``--report`` it is told to, or, for the chain of steps that decides the full verify
(D44), runs the real ``scripts/scheduled_sync.py``; ``date`` answers a fixed time (D40); ``curl``
records its arguments. ``jq``, ``awk``, ``grep``, ``tr``, and ``base64`` are the system's own, as
on the runner.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "sync.yml"
SCRIPT = ROOT / "scripts" / "scheduled_sync.py"
REPOSITORY = "prebid/github-activity-db"
NOW = "2026-11-08T14:17:00Z"
# The runner's bash, by its full path.
BASH = shutil.which("bash") or "/bin/bash"

GH = r"""#!/bin/bash
# Stand-in for the GitHub CLI over a release kept in $FAKE_RELEASE; every call is logged.
echo "gh $*" >> "$FAKE_LOG"
release_path="repos/$GITHUB_REPOSITORY/releases/tags/$RELEASE"
mutate() {
  jq "$@" "$FAKE_RELEASE" > "$FAKE_RELEASE.tmp" && mv "$FAKE_RELEASE.tmp" "$FAKE_RELEASE"
}
if [ "$1" = api ] && [ "$2" = "$release_path" ]; then
  if [ "$3" = --jq ]; then jq -r "$4" "$FAKE_RELEASE"; else cat "$FAKE_RELEASE"; fi
  exit 0
fi
artifacts_path="repos/$GITHUB_REPOSITORY/actions/artifacts?name="
if [ "$1" = api ] && [ "$2" = --paginate ] && [ "$3" = --slurp ] \
    && [[ "$4" == "$artifacts_path"*"&per_page=100" ]]; then
  name=${4#"$artifacts_path"}; name=${name%"&per_page=100"}
  if [ ! -f "$FAKE_ARTIFACTS/$name.json" ]; then
    # gh prints GitHub's error body on stdout and exits 1, as for a token without actions: read.
    echo '{"message":"Resource not accessible by integration","status":"403"}'; exit 1
  fi
  cat "$FAKE_ARTIFACTS/$name.json"; exit 0
fi
if [ "$1" = release ] && [ "$2" = upload ]; then
  name=$(basename "$4")
  if [[ " $* " == *" --clobber "* ]]; then
    # gh deletes the asset of that name first, whatever its state.
    mutate --arg n "$name" '.assets |= map(select(.name != $n))'
  elif jq -e --arg n "$name" '.assets[] | select(.name == $n)' "$FAKE_RELEASE" > /dev/null; then
    echo "HTTP 422: an asset named $name already exists" >&2; exit 1
  fi
  if [ -z "$FAKE_UPLOAD_UNLISTED" ]; then
    mutate --arg n "$name" \
      '.assets += [{name: $n, state: "uploaded", id: ((.assets | map(.id) | max // 100) + 1)}]'
  fi
  exit 0
fi
if [ "$1" = release ] && [ "$2" = delete-asset ]; then
  mutate --arg n "$4" '.assets |= map(select(.name != $n))'; exit 0
fi
if [ "$1" = api ] && [ "$2" = -X ] && [ "$3" = DELETE ]; then
  mutate --argjson i "${4##*/}" '.assets |= map(select(.id != $i))'; exit 0
fi
if [ "$1" = api ] && [ "$2" = -X ] && [ "$3" = PATCH ]; then
  mutate --argjson i "${4##*/}" --arg n "${6#name=}" \
    '.assets |= map(if .id == $i then .name = $n else . end)'
  exit 0
fi
if [ "$1" = api ] && [ "$2" = -X ] && [ "$3" = PUT ]; then exit 0; fi
if [ "$1" = api ] && [ "$2" = "repos/$GITHUB_REPOSITORY/commits/main" ]; then
  echo "$FAKE_LAST_COMMIT"; exit 0
fi
if [ "$1" = api ] && [[ "$2" == "repos/$GITHUB_REPOSITORY/contents/"* ]]; then
  if [ -n "$FAKE_CONTENTS_MISSING" ]; then
    # gh prints GitHub's error body on stdout and exits 1, as it does for a 404.
    echo '{"message":"Not Found","status":"404"}'; exit 1
  fi
  echo "$FAKE_CONTENTS_SHA"; exit 0
fi
echo "unhandled gh call: $*" >&2
exit 1
"""

UV = r"""import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_UV_LOG"], "a") as log:
    log.write(json.dumps({"args": args,
                          "config": os.environ.get("TRACKING_CONFIG_PATH")}) + "\n")
script = ["run", "--no-sync", "python", "scripts/scheduled_sync.py"]
if os.environ.get("FAKE_UV_SCRIPT") and args[:4] == script:
    # The real script, for the steps whose outputs the next step reads.
    os.execv(sys.executable, [sys.executable, os.environ["FAKE_UV_SCRIPT"], *args[4:]])
if os.environ.get("FAKE_UV_REPORT") is not None and "--report" in args:
    # What ghactivity verify leaves at --report once it has started.
    with open(args[args.index("--report") + 1], "w") as report:
        report.write(os.environ["FAKE_UV_REPORT"])
sys.stdout.write(os.environ.get("FAKE_UV_STDOUT", ""))
sys.exit(int(os.environ.get("FAKE_UV_EXIT", "0")))
"""

DATE = r"""import os, sys
from datetime import UTC, datetime
args = sys.argv[1:]
when = datetime.strptime(os.environ["FAKE_NOW"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
if "-d" in args:
    when = datetime.fromisoformat(args[args.index("-d") + 1].replace("Z", "+00:00"))
fmt = next(arg for arg in args if arg.startswith("+"))[1:]
print(int(when.timestamp()) if fmt == "%s" else when.strftime(fmt))
"""

CURL = """#!/bin/bash
echo "curl $*" >> "$FAKE_LOG"
"""


def _workflow_env() -> dict[str, str]:
    """The workflow's top-level ``env:``."""
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index("env:")
    env = {}
    for line in lines[start + 1 :]:
        if not line.startswith("  "):
            break
        if line.strip() and not line.strip().startswith("#"):
            key, value = line.strip().split(": ", 1)
            env[key] = value.strip('"')
    return env


def step_script(name: str) -> str:
    """The ``run:`` script of the step named ``name``."""
    lines = WORKFLOW.read_text().splitlines()
    (start,) = [i for i, line in enumerate(lines) if line.strip() == f"- name: {name}"]
    item = len(lines[start]) - len(lines[start].lstrip())
    for i in range(start + 1, len(lines)):
        line = lines[i]
        indent = len(line) - len(line.lstrip())
        if line.strip() and indent <= item:
            break
        if line.strip().startswith("run:"):
            value = line.strip().removeprefix("run:").strip()
            if value != "|":
                return value
            body = []
            for block in lines[i + 1 :]:
                if block.strip() and len(block) - len(block.lstrip()) <= indent:
                    break
                body.append(block)
            return textwrap.dedent("\n".join(body))
    raise AssertionError(f"step {name!r} has no run script")


class Runner:
    """A temporary workspace with the stand-ins on PATH, a release, and the logs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.bin = root / "bin"
        self.bin.mkdir()
        for name, text in (("gh", GH), ("curl", CURL)):
            (self.bin / name).write_text(text)
        for name, text in (("uv", UV), ("date", DATE)):
            (self.bin / f"{name}.py").write_text(text)
            (self.bin / name).write_text(
                f'#!/bin/bash\nexec "{sys.executable}" "$(dirname "$0")/{name}.py" "$@"\n'
            )
        for path in self.bin.iterdir():
            path.chmod(0o755)
        self.release = root / "release.json"
        self.log = root / "calls.log"
        self.uv_log = root / "uv.jsonl"
        self.output = root / "github_output"
        self.temp = root / "runner_temp"
        self.temp.mkdir()
        self.artifacts = root / "artifacts"
        self.artifacts.mkdir()
        self.assets([])

    def assets(self, assets: list[tuple[str, int]], states: dict[str, str] | None = None) -> None:
        """The release's assets as (name, id); ``states`` names those not ``uploaded``, as an
        upload that failed part way leaves them."""
        release = {
            "tag_name": "db",
            "assets": [
                {"name": n, "id": i, "state": (states or {}).get(n, "uploaded")} for n, i in assets
            ],
        }
        self.release.write_text(json.dumps(release))

    def record(self, name: str, *artifacts: dict[str, object]) -> list[dict[str, object]]:
        """GitHub's list of the workflow artifacts named ``name``, as ``gh api --paginate
        --slurp`` gives it: every page in one array. A name with no list makes the request
        fail."""
        pages: list[dict[str, object]] = [
            {"total_count": len(artifacts), "artifacts": list(artifacts)}
        ]
        (self.artifacts / f"{name}.json").write_text(json.dumps(pages))
        return pages

    def names(self) -> list[str]:
        return sorted(asset["name"] for asset in json.loads(self.release.read_text())["assets"])

    def states(self) -> list[tuple[str, str]]:
        return sorted(
            (asset["name"], asset["state"])
            for asset in json.loads(self.release.read_text())["assets"]
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def uv_calls(self) -> list[dict[str, object]]:
        if not self.uv_log.exists():
            return []
        return [json.loads(line) for line in self.uv_log.read_text().splitlines()]

    def outputs(self) -> dict[str, str]:
        if not self.output.exists():
            return {}
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines())

    def run(self, step: str, **env: str) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            **_workflow_env(),
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_OUTPUT": str(self.output),
            "RUNNER_TEMP": str(self.temp),
            "FAKE_RELEASE": str(self.release),
            "FAKE_ARTIFACTS": str(self.artifacts),
            "FAKE_LOG": str(self.log),
            "FAKE_UV_LOG": str(self.uv_log),
            "FAKE_NOW": NOW,
            **env,
        }
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", step_script(step)],
            cwd=self.root,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path)


def _errors(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.startswith("::error::")]


def _warnings(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in result.stdout.splitlines() if line.startswith("::warning::")]


# The sync job --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "enabled", "due"),
    [
        pytest.param("workflow_dispatch", "", "true", id="a manual run always syncs"),
        pytest.param("schedule", "", "false", id="a scheduled run while disabled"),
        pytest.param("schedule", "false", "false", id="a scheduled run while set to false"),
    ],
)
def test_due_without_asking_the_script(runner: Runner, event: str, enabled: str, due: str) -> None:
    result = runner.run("Is a sync due", GITHUB_EVENT_NAME=event, ENABLED=enabled, INTERVAL="2")
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {"due": due}
    assert runner.uv_calls() == []


@pytest.mark.parametrize("enabled", ["true", "True", "TRUE"])
def test_due_asks_the_script_on_an_enabled_schedule(runner: Runner, enabled: str) -> None:
    result = runner.run(
        "Is a sync due",
        GITHUB_EVENT_NAME="schedule",
        ENABLED=enabled,
        INTERVAL="3",
        LAST="2026-11-08T10:17:00Z",
        FAKE_UV_STDOUT="due=true\n",
    )
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {"due": "true"}
    assert [call["args"] for call in runner.uv_calls()] == [
        [
            "run",
            "--no-sync",
            "python",
            "scripts/scheduled_sync.py",
            "due",
            "--interval-hours",
            "3",
            "--last",
            "2026-11-08T10:17:00Z",
            "--now",
            NOW,
        ],
    ]


def test_the_public_configuration_skips_the_workflows_private_repositories(runner: Runner) -> None:
    result = runner.run("Public tracking configuration", FAKE_UV_STDOUT="config=x\nrepos=a b\n")
    assert result.returncode == 0, result.stderr
    skip = _workflow_env()["SKIP"].split()
    assert [call["args"] for call in runner.uv_calls()] == [
        [
            "run",
            "--no-sync",
            "python",
            "scripts/scheduled_sync.py",
            "public-config",
            "--skip",
            *skip,
            "--out",
            f"{runner.temp}/tracking.public.toml",
        ],
    ]
    assert runner.outputs() == {"config": "x", "repos": "a b"}


def _sync(runner: Runner, **env: str) -> subprocess.CompletedProcess[str]:
    config = runner.root / "tracking.public.toml"
    config.write_text("")
    return runner.run(
        "Sync",
        GITHUB_TOKEN="token",
        TRACKING_CONFIG_PATH=str(config),
        **{"DRY_RUN": "", "ALLOW": "", "PRUNE_UNTRACKED": "", **env},
    )


@pytest.mark.parametrize(
    ("inputs", "extra"),
    [
        pytest.param({}, [], id="a scheduled run"),
        pytest.param({"DRY_RUN": "true"}, ["--dry-run"], id="dry run"),
        pytest.param(
            {"ALLOW": "prebid/go-gdpr=3"},
            ["--allow-deletions", "prebid/go-gdpr=3"],
            id="one allow_deletions entry",
        ),
        pytest.param({"PRUNE_UNTRACKED": "true"}, ["--prune-untracked"], id="prune"),
    ],
)
def test_the_sync_runs_on_the_public_configuration_without_repo(
    runner: Runner, inputs: dict[str, str], extra: list[str]
) -> None:
    result = _sync(runner, **inputs)
    assert result.returncode == 0, result.stderr
    assert runner.uv_calls() == [
        {
            "args": ["run", "--no-sync", "ghactivity", "sync", "--max-minutes", "50", *extra],
            "config": str(runner.root / "tracking.public.toml"),
        }
    ]
    assert runner.outputs() == {"sync_exit": "0"}


@pytest.mark.parametrize(
    ("code", "passes"), [("0", True), ("2", True), ("1", False), ("130", False)]
)
def test_the_sync_step_keeps_exits_0_and_2_only(runner: Runner, code: str, passes: bool) -> None:
    result = _sync(runner, FAKE_UV_EXIT=code)
    assert (result.returncode == 0) is passes
    assert runner.outputs() == {"sync_exit": code}


@pytest.mark.parametrize(
    "allow", ["prebid/go-gdpr=3 prebid/openrtb=1", "prebid/go-gdpr=3\nprebid/openrtb=1"]
)
def test_the_sync_step_refuses_more_than_one_allow_deletions_entry(
    runner: Runner, allow: str
) -> None:
    result = _sync(runner, ALLOW=allow)
    assert result.returncode == 1
    assert _errors(result) == ["::error::allow_deletions takes one OWNER/NAME=N, not 2"]
    assert runner.uv_calls() == []


def test_the_sync_step_refuses_a_missing_configuration(runner: Runner) -> None:
    missing = runner.root / "absent.toml"
    result = runner.run("Sync", TRACKING_CONFIG_PATH=str(missing), ALLOW="")
    assert result.returncode == 1
    assert _errors(result) == [f"::error::the public tracking configuration '{missing}' is missing"]
    assert runner.uv_calls() == []


def test_the_snapshot_is_named_after_the_run_start(runner: Runner) -> None:
    result = runner.run("Snapshot", STARTED="20261108T141712Z")
    assert result.returncode == 0, result.stderr
    assert [call["args"] for call in runner.uv_calls()] == [
        [
            "run",
            "--no-sync",
            "python",
            "scripts/scheduled_sync.py",
            "snapshot",
            "work/activity.db",
            "out/state-20261108T141712Z.db.gz",
        ],
    ]
    assert runner.outputs() == {"state": "state-20261108T141712Z.db.gz", "saved": "true"}


def test_the_snapshot_refuses_a_run_start_that_is_not_a_utc_time(runner: Runner) -> None:
    result = runner.run("Snapshot", STARTED="2026-11-08")
    assert result.returncode == 1
    assert _errors(result) == ["::error::the run start '2026-11-08' is not a UTC time"]
    assert (runner.uv_calls(), runner.outputs()) == ([], {})


# Verify: the stored checks, the record, the full verify, and the gate (D44) -------------------


def test_the_stored_checks_run_verify_stored_only_with_a_report(runner: Runner) -> None:
    result = runner.run("Stored checks")
    assert result.returncode == 0, result.stderr
    assert runner.uv_calls() == [
        {
            "args": [
                "run",
                "--no-sync",
                "ghactivity",
                "verify",
                "--stored-only",
                "--report",
                f"{runner.temp}/verify-stored.json",
            ],
            "config": None,
        }
    ]
    assert runner.outputs() == {"stored_passed": "true"}
    assert (_errors(result), runner.calls()) == ([], [])


@pytest.mark.parametrize("code", ["2", "1", "130"])
def test_stored_checks_that_fail_hold_the_copy_and_do_not_fail_the_step(
    runner: Runner, code: str
) -> None:
    """The job goes on to save the state snapshot; the gate step holds the copy."""
    result = runner.run("Stored checks", FAKE_UV_EXIT=code)
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {"stored_passed": "false"}
    assert _errors(result) == [
        f"::error::the stored checks (ghactivity verify --stored-only) exited {code}; "
        "the dashboard copy is held"
    ]


def _artifact(
    name: str, created_at: str, *, branch: str = "main", expired: bool = False
) -> dict[str, object]:
    """One artifact as GitHub's list of a repository's artifacts gives it."""
    return {
        "id": 7,
        "name": name,
        "size_in_bytes": 2048,
        "expired": expired,
        "created_at": created_at,
        "expires_at": "2026-12-08T03:31:00Z",
        "workflow_run": {
            "id": 9,
            "repository_id": 5,
            "head_repository_id": 5,
            "head_branch": branch,
            "head_sha": "0" * 40,
        },
    }


def _artifact_calls() -> list[str]:
    return [
        f"gh api --paginate --slurp repos/{REPOSITORY}/actions/artifacts?name={name}&per_page=100"
        for name in ("verified", "verify-failed")
    ]


UNREADABLE = (
    "::warning::the record of the last full verify could not be read; the full verify is due"
)


def test_the_record_is_read_from_the_lists_of_both_artifact_names(runner: Runner) -> None:
    passed = runner.record("verified", _artifact("verified", "2026-11-07T03:31:00Z"))
    failed = runner.record("verify-failed")
    printed = "last_passed=2026-11-07T03:31:00Z\nlast_failed=\npassed_records=1\nfailed_records=0\n"
    result = runner.run("Last full verify on record", GH_TOKEN="token", FAKE_UV_STDOUT=printed)
    assert result.returncode == 0, result.stderr
    assert runner.calls() == _artifact_calls()
    assert [call["args"] for call in runner.uv_calls()] == [
        [
            "run",
            "--no-sync",
            "python",
            "scripts/scheduled_sync.py",
            "verify-record",
            "--passed",
            f"{runner.temp}/artifacts-verified.json",
            "--failed",
            f"{runner.temp}/artifacts-verify-failed.json",
        ],
    ]
    # The script is given what GitHub answered for each name.
    assert [
        json.loads((runner.temp / f"artifacts-{name}.json").read_text())
        for name in ("verified", "verify-failed")
    ] == [passed, failed]
    assert runner.outputs() == {
        "last_passed": "2026-11-07T03:31:00Z",
        "last_failed": "",
        "passed_records": "1",
        "failed_records": "0",
    }
    assert _warnings(result) == []


@pytest.mark.parametrize(
    ("listed", "asked"),
    [
        pytest.param([], 1, id="the first request fails"),
        pytest.param(["verified"], 2, id="the second request fails"),
    ],
)
def test_a_record_request_that_fails_leaves_no_record(
    runner: Runner, listed: list[str], asked: int
) -> None:
    """Never a skipped verify: with no record, the full verify is due."""
    for name in listed:
        runner.record(name, _artifact(name, "2026-11-08T03:31:00Z"))
    result = runner.run("Last full verify on record", GH_TOKEN="token")
    assert result.returncode == 0, result.stderr
    assert runner.calls() == _artifact_calls()[:asked]
    assert runner.uv_calls() == []
    assert runner.outputs() == {"last_passed": "", "last_failed": ""}
    assert _warnings(result) == [UNREADABLE]


def test_a_record_the_script_refuses_leaves_no_record(runner: Runner) -> None:
    """What the script printed before it refused is not passed on."""
    for name in ("verified", "verify-failed"):
        runner.record(name)
    result = runner.run(
        "Last full verify on record",
        GH_TOKEN="token",
        FAKE_UV_STDOUT="last_passed=2026-11-08T03:31:00Z\n",
        FAKE_UV_EXIT="1",
    )
    assert result.returncode == 0, result.stderr
    assert len(runner.uv_calls()) == 1
    assert runner.outputs() == {"last_passed": "", "last_failed": ""}
    assert _warnings(result) == [UNREADABLE]


def _due_args(passed: str, failed: str, now: str) -> list[str]:
    """The night window is the workflow's own: 02:00 up to 06:00 UTC (D44)."""
    return [
        "run",
        "--no-sync",
        "python",
        "scripts/scheduled_sync.py",
        "verify-due",
        "--last-passed",
        passed,
        "--last-failed",
        failed,
        "--now",
        now,
        "--night-start-hour",
        "2",
        "--night-hours",
        "4",
    ]


@pytest.mark.parametrize(
    ("passed", "failed", "verify"),
    [
        pytest.param("2026-11-07T03:31:00Z", "", "true", id="due"),
        pytest.param("2026-11-08T01:31:00Z", "2026-11-07T21:31:00Z", "false", id="not due"),
        pytest.param("", "", "true", id="no record: empty arguments"),
    ],
)
def test_the_due_step_passes_the_record_the_run_start_and_the_night_window(
    runner: Runner, passed: str, failed: str, verify: str
) -> None:
    result = runner.run(
        "Is the full verify due",
        STARTED="20261108T031712Z",
        PASSED=passed,
        FAILED=failed,
        FAKE_UV_STDOUT=f"verify={verify}\nreason=as_the_script_says\n",
    )
    assert result.returncode == 0, result.stderr
    assert [call["args"] for call in runner.uv_calls()] == [
        _due_args(passed, failed, "2026-11-08T03:17:12Z")
    ]
    assert runner.outputs() == {"verify": verify, "reason": "as_the_script_says"}


def test_the_due_step_refuses_a_run_start_that_is_not_a_utc_time(runner: Runner) -> None:
    result = runner.run("Is the full verify due", STARTED="2026-11-08", PASSED="", FAILED="")
    assert result.returncode == 1
    assert _errors(result) == ["::error::the run start '2026-11-08' is not a UTC time"]
    assert (runner.uv_calls(), runner.outputs()) == ([], {})


def test_the_due_step_fails_when_the_script_refuses(runner: Runner) -> None:
    """A refusal ends the job red; it is never read as 'not due'."""
    result = runner.run(
        "Is the full verify due",
        STARTED="20261108T031712Z",
        PASSED="",
        FAILED="",
        FAKE_UV_EXIT="1",
    )
    assert result.returncode == 1
    assert (len(runner.uv_calls()), runner.outputs()) == (1, {})


def _decide(
    runner: Runner, started: str
) -> tuple[subprocess.CompletedProcess[str], dict[str, str], dict[str, str]]:
    """The record step, then the due step on what it wrote to its outputs, both running the real
    script: the record step's result, its outputs, and the due step's outputs."""
    record = runner.run("Last full verify on record", GH_TOKEN="token", FAKE_UV_SCRIPT=str(SCRIPT))
    assert record.returncode == 0, record.stderr
    read = runner.outputs()
    runner.output.unlink()
    due = runner.run(
        "Is the full verify due",
        STARTED=started,
        PASSED=read["last_passed"],
        FAILED=read["last_failed"],
        FAKE_UV_SCRIPT=str(SCRIPT),
    )
    assert due.returncode == 0, due.stderr
    return record, read, runner.outputs()


NIGHT, DAY = "20261108T031712Z", "20261108T071712Z"


@pytest.mark.parametrize(
    ("passed", "failed", "started", "read", "decided"),
    [
        pytest.param(
            [],
            [],
            DAY,
            ("", "", "0", "0"),
            ("true", "no_passed_record"),
            id="no full verify on record",
        ),
        pytest.param(
            ["2026-11-06T03:31:00Z", "2026-11-07T03:31:00Z"],
            [],
            NIGHT,
            ("2026-11-07T03:31:00Z", "", "2", "0"),
            ("true", "20_hours_since_passed_at_night"),
            id="passed last night, and the run starts at night",
        ),
        pytest.param(
            ["2026-11-08T03:31:00Z", "2026-11-07T03:31:00Z"],
            ["2026-11-07T23:31:00Z"],
            DAY,
            ("2026-11-08T03:31:00Z", "2026-11-07T23:31:00Z", "2", "1"),
            ("false", "under_20_hours_since_passed"),
            id="passed tonight, after the last failure",
        ),
        pytest.param(
            ["2026-11-07T03:31:00Z"],
            ["2026-11-08T03:31:00Z"],
            DAY,
            ("2026-11-07T03:31:00Z", "2026-11-08T03:31:00Z", "1", "1"),
            ("true", "failed_since_passed"),
            id="failed tonight",
        ),
        pytest.param(
            ["2026-11-07T03:31:00Z"],
            [],
            DAY,
            ("2026-11-07T03:31:00Z", "", "1", "0"),
            ("false", "outside_the_night_window"),
            id="passed the night before last, and the run starts by day",
        ),
        pytest.param(
            ["2026-11-07T03:17:12Z"],
            [],
            DAY,
            ("2026-11-07T03:17:12Z", "", "1", "0"),
            ("true", "28_hours_since_passed"),
            id="no run verified last night",
        ),
    ],
)
def test_the_record_decides_whether_the_full_verify_is_due(
    runner: Runner,
    passed: list[str],
    failed: list[str],
    started: str,
    read: tuple[str, str, str, str],
    decided: tuple[str, str],
) -> None:
    runner.record("verified", *(_artifact("verified", at) for at in passed))
    runner.record("verify-failed", *(_artifact("verify-failed", at) for at in failed))
    record, outputs, due = _decide(runner, started)
    keys = ("last_passed", "last_failed", "passed_records", "failed_records")
    assert outputs == dict(zip(keys, read, strict=True))
    assert due == dict(zip(("verify", "reason"), decided, strict=True))
    assert _warnings(record) == []
    now = f"{started[:4]}-{started[4:6]}-{started[6:11]}:{started[11:13]}:{started[13:]}"
    assert [call["args"] for call in runner.uv_calls()][1] == _due_args(read[0], read[1], now)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(None, id="the request fails"),
        pytest.param('{"message": "Not Found", "status": "404"}', id="an error body"),
        pytest.param("<html>", id="not JSON"),
    ],
)
def test_an_unreadable_record_makes_the_full_verify_due(runner: Runner, answer: str | None) -> None:
    """The newest passed verify is minutes old, so a readable record would say 'not due'."""
    runner.record("verified", _artifact("verified", "2026-11-08T07:00:00Z"))
    if answer is not None:
        (runner.artifacts / "verify-failed.json").write_text(answer)
    record, outputs, due = _decide(runner, DAY)
    assert outputs == {"last_passed": "", "last_failed": ""}
    assert due == {"verify": "true", "reason": "no_passed_record"}
    assert _warnings(record) == [UNREADABLE]


def _verify(runner: Runner, **env: str) -> subprocess.CompletedProcess[str]:
    config = runner.root / "tracking.public.toml"
    config.write_text("")
    return runner.run("Verify", GITHUB_TOKEN="token", TRACKING_CONFIG_PATH=str(config), **env)


def _record_files(runner: Runner) -> dict[str, str]:
    """What the step left for the record's artifact."""
    return {path.name: path.read_text() for path in (runner.root / "verify").iterdir()}


REPORT = '{"version": 1, "mode": "full"}\n'


def test_the_full_verify_runs_on_the_syncs_configuration_without_exact(runner: Runner) -> None:
    result = _verify(runner, FAKE_UV_REPORT=REPORT)
    assert result.returncode == 0, result.stderr
    assert runner.uv_calls() == [
        {
            "args": [
                "run",
                "--no-sync",
                "ghactivity",
                "verify",
                "--max-minutes",
                "15",
                "--report",
                "verify/verify.json",
            ],
            "config": str(runner.root / "tracking.public.toml"),
        }
    ]
    assert runner.outputs() == {"verify_passed": "true"}
    assert _errors(result) == []
    assert _record_files(runner) == {"verify.json": REPORT}


@pytest.mark.parametrize("code", ["2", "1"])
def test_a_full_verify_that_fails_holds_the_copy_and_does_not_fail_the_step(
    runner: Runner, code: str
) -> None:
    """Exit 2 is a failing class or an unverified repository; exit 1 a timeout or a fatal error,
    whose report says so."""
    result = _verify(runner, FAKE_UV_EXIT=code, FAKE_UV_REPORT=REPORT)
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {"verify_passed": "false"}
    assert _errors(result) == [
        f"::error::ghactivity verify exited {code}; the dashboard copy is held"
    ]
    assert _record_files(runner) == {"verify.json": REPORT}


@pytest.mark.parametrize(
    ("report", "files"),
    [
        pytest.param(None, ["no-report.txt"], id="it never started: no report"),
        pytest.param("", ["no-report.txt", "verify.json"], id="it opened the report and stopped"),
    ],
)
def test_a_full_verify_that_wrote_no_report_still_leaves_a_record(
    runner: Runner, report: str | None, files: list[str]
) -> None:
    """The failure's artifact needs a file, or the next run would find no failure on record."""
    result = _verify(
        runner, FAKE_UV_EXIT="1", **({} if report is None else {"FAKE_UV_REPORT": report})
    )
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {"verify_passed": "false"}
    left = _record_files(runner)
    assert sorted(left) == files
    assert left["no-report.txt"] == (
        "ghactivity verify exited 1 and wrote no report; see the Verify step's log\n"
    )


@pytest.mark.parametrize(
    ("check", "stored", "due", "verify", "held"),
    [
        pytest.param("true", "true", "false", "", "", id="the full verify was not due"),
        pytest.param("true", "true", "true", "true", "", id="the full verify passed"),
        pytest.param("true", "true", "true", "false", "verify", id="the full verify failed"),
        pytest.param("true", "true", "true", "", "verify", id="due, and no result"),
        pytest.param("true", "true", "", "", "verify", id="no word on whether it was due"),
        pytest.param("true", "true", "false", "true", "verify", id="not due, yet a result"),
        pytest.param("false", "true", "", "", "check", id="the check step held the copy"),
        pytest.param("true", "false", "", "", "stored", id="the stored checks failed"),
        pytest.param("false", "false", "", "", "check stored", id="both held it"),
        pytest.param("", "", "", "", "check stored", id="no gate reported"),
        pytest.param("false", "true", "true", "true", "check", id="a held check is not undone"),
    ],
)
def test_the_gate_replaces_the_copy_only_when_every_gate_passed(
    runner: Runner, check: str, stored: str, due: str, verify: str, held: str
) -> None:
    result = runner.run(
        "Hold or replace the dashboard copy", CHECK=check, STORED=stored, DUE=due, VERIFY=verify
    )
    assert result.returncode == 0, result.stderr
    assert runner.outputs() == {
        "held_by": held,
        "publish_dashboard": "false" if held else "true",
    }
    assert runner.uv_calls() == []


# The publish job ------------------------------------------------------------------------------

# This run's snapshot, named after its start, before the publish job's clock (NOW).
STATE = "state-20261108T131712Z.db.gz"
OLDER, NEWER = "state-20261103T121837Z.db.gz", "state-20261109T000000Z.db.gz"
COPY = "dashboard-v2.db.gz"
# Thirteen earlier snapshots, oldest first: with STATE, one more than KEEP_STATES (12) plus one.
PAST = [f"state-202610{day}T101700Z.db.gz" for day in range(17, 30)]


def _publish(runner: Runner, step: str, **env: str) -> subprocess.CompletedProcess[str]:
    out = runner.root / "out"
    out.mkdir(exist_ok=True)
    (out / STATE).write_bytes(b"snapshot")
    return runner.run(step, **{"GH_TOKEN": "token", "STATE": STATE, **env})


def _deleted(runner: Runner) -> list[str]:
    """The asset ids the step deleted, in order."""
    return [call.rsplit("/", 1)[1] for call in runner.calls() if "-X DELETE" in call]


@pytest.mark.parametrize(
    ("assets", "after", "renamed"),
    [
        pytest.param(
            [(OLDER, 11), (f"{COPY}.new", 13)],
            [COPY, OLDER],
            True,
            id="only the new copy is left: renamed",
        ),
        pytest.param(
            [(OLDER, 11), (COPY, 12), (f"{COPY}.new", 13)],
            [COPY, f"{COPY}.new", OLDER],
            False,
            id="both are there: left for the replacement",
        ),
        pytest.param([(OLDER, 11)], [OLDER], False, id="neither is there"),
    ],
)
def test_finishing_an_interrupted_replacement(
    runner: Runner, assets: list[tuple[str, int]], after: list[str], renamed: bool
) -> None:
    runner.assets(assets)
    result = _publish(runner, "Finish an interrupted dashboard replacement")
    assert result.returncode == 0, result.stderr
    assert runner.names() == after
    patches = [call for call in runner.calls() if "-X PATCH" in call]
    assert patches == (
        [f"gh api -X PATCH repos/{REPOSITORY}/releases/assets/13 -f name={COPY}"] if renamed else []
    )


@pytest.mark.parametrize(
    ("assets", "uploaded", "message"),
    [
        pytest.param([(OLDER, 11), (COPY, 12)], True, None, id="newer than the newest"),
        pytest.param([(COPY, 12)], True, None, id="no state on the release"),
        pytest.param(
            [(OLDER, 11), (STATE, 12)],
            False,
            f"{STATE} is already uploaded",
            id="already uploaded by an earlier attempt",
        ),
    ],
)
def test_uploading_the_state_snapshot(
    runner: Runner, assets: list[tuple[str, int]], uploaded: bool, message: str | None
) -> None:
    runner.assets(assets)
    result = _publish(runner, "Upload the state snapshot")
    assert result.returncode == 0, result.stderr
    uploads = [call for call in runner.calls() if call.startswith("gh release upload")]
    assert uploads == (
        [f"gh release upload db out/{STATE} --repo {REPOSITORY} --clobber"] if uploaded else []
    )
    assert STATE in runner.names()
    assert (message in result.stdout.splitlines()) if message else True


def test_uploading_replaces_an_upload_of_this_state_that_failed_part_way(runner: Runner) -> None:
    """A re-run after an upload that failed part way: the listed but unfinished asset is
    replaced, not refused as already existing."""
    runner.assets([(OLDER, 11), (STATE, 12)], states={STATE: "starter"})
    result = _publish(runner, "Upload the state snapshot")
    assert result.returncode == 0, result.stderr
    assert [call for call in runner.calls() if call.startswith("gh release upload")] == [
        f"gh release upload db out/{STATE} --repo {REPOSITORY} --clobber"
    ]
    assert runner.states() == [(OLDER, "uploaded"), (STATE, "uploaded")]


@pytest.mark.parametrize(
    ("state", "error"),
    [
        pytest.param(
            "state-20261108T141701Z.db.gz",
            "::error::state-20261108T141701Z.db.gz is named after now; nothing was published",
            id="a second after the publish job's clock",
        ),
        pytest.param(
            "state-20261399T999999Z.db.gz",
            "::error::'state-20261399T999999Z.db.gz' does not name a UTC time; "
            "nothing was published",
            id="not a time",
        ),
    ],
)
def test_uploading_refuses_a_state_not_named_for_a_time_up_to_now(
    runner: Runner, state: str, error: str
) -> None:
    """A later name would make every later run's due check refuse; the publish job checks the
    name the sync job sends against its own clock."""
    runner.assets([(OLDER, 11)])
    result = _publish(runner, "Upload the state snapshot", STATE=state)
    assert result.returncode == 1
    assert _errors(result) == [error]
    assert [call for call in runner.calls() if call.startswith("gh ")] == []
    assert runner.names() == [OLDER]


def test_uploading_accepts_a_state_named_for_exactly_now(runner: Runner) -> None:
    state = "state-20261108T141700Z.db.gz"
    runner.assets([(OLDER, 11)])
    (runner.root / "out").mkdir()
    (runner.root / "out" / state).write_bytes(b"snapshot")
    result = runner.run("Upload the state snapshot", GH_TOKEN="token", STATE=state)
    assert result.returncode == 0, result.stderr
    assert runner.names() == [OLDER, state]


def test_uploading_refuses_a_state_older_than_the_newest(runner: Runner) -> None:
    runner.assets([(NEWER, 11), (COPY, 12)])
    result = _publish(runner, "Upload the state snapshot")
    assert result.returncode == 1
    assert _errors(result) == [
        f"::error::{STATE} is older than the published {NEWER}; nothing was published"
    ]
    assert runner.names() == [COPY, NEWER]


def test_replacing_the_dashboard_copy(runner: Runner) -> None:
    runner.assets([(OLDER, 11), (COPY, 12), (STATE, 13)])
    result = _publish(runner, "Replace the dashboard copy")
    assert result.returncode == 0, result.stderr
    assert runner.names() == [COPY, OLDER, STATE]
    copy_id = [
        a["id"] for a in json.loads(runner.release.read_text())["assets"] if a["name"] == COPY
    ]
    assert copy_id == [14]
    writes = [call for call in runner.calls() if not call.startswith("gh api repos/")]
    assert writes == [
        f"gh release upload db out/{COPY}.new --repo {REPOSITORY}",
        f"gh api -X DELETE repos/{REPOSITORY}/releases/assets/12",
        f"gh api -X PATCH repos/{REPOSITORY}/releases/assets/14 -f name={COPY}",
    ]


def test_replacing_keeps_the_old_copy_when_the_new_one_is_not_listed(runner: Runner) -> None:
    runner.assets([(OLDER, 11), (COPY, 12)])
    result = _publish(runner, "Replace the dashboard copy", FAKE_UPLOAD_UNLISTED="1")
    assert result.returncode == 1
    assert _errors(result) == [
        f"::error::{COPY}.new is not listed under one asset id (''); the old copy is kept"
    ]
    assert runner.names() == [COPY, OLDER]


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="read from the release"),
        # The sync job runs the project's code and PyPI packages; a list it sends is not read.
        pytest.param({"PRUNE": " ".join([*PAST, STATE])}, id="a forged list from the sync job"),
    ],
)
def test_pruning_keeps_the_newest_keep_states_snapshots(
    runner: Runner, env: dict[str, str]
) -> None:
    runner.assets([*((name, 11 + i) for i, name in enumerate(PAST)), (COPY, 30), (STATE, 31)])
    result = _publish(runner, "Prune old state snapshots", **env)
    assert result.returncode == 0, result.stderr
    assert _workflow_env()["KEEP_STATES"] == "12"
    # The 14 snapshots less the newest 12 (STATE and PAST[2:]): the two oldest, by id.
    assert _deleted(runner) == ["12", "11"]
    assert result.stdout.splitlines() == [f"deleted {PAST[1]}", f"deleted {PAST[0]}"]
    assert runner.names() == sorted([COPY, STATE, *PAST[2:]])


def test_pruning_removes_only_unfinished_uploads_older_than_this_runs_snapshot(
    runner: Runner,
) -> None:
    unfinished = "state-20261101T000000Z.db.gz"
    runner.assets(
        [(OLDER, 11), (unfinished, 12), (NEWER, 13), (STATE, 14)],
        states={unfinished: "starter", NEWER: "starter"},
    )
    result = _publish(runner, "Prune old state snapshots")
    assert result.returncode == 0, result.stderr
    assert _deleted(runner) == ["12"]
    assert runner.names() == [OLDER, STATE, NEWER]


@pytest.mark.parametrize(
    "states", [pytest.param(None, id="not listed"), pytest.param("starter", id="unfinished")]
)
def test_pruning_deletes_nothing_until_this_runs_snapshot_is_uploaded(
    runner: Runner, states: str | None
) -> None:
    assets = [(name, 11 + i) for i, name in enumerate(PAST)]
    runner.assets([*assets, (STATE, 40)] if states else assets, {STATE: states} if states else None)
    before = runner.names()
    result = _publish(runner, "Prune old state snapshots")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"::warning::{STATE} is not listed as uploaded yet; nothing was pruned"
    ]
    assert (_deleted(runner), runner.names()) == ([], before)
    assert len(before) == 13 + (1 if states else 0)


@pytest.mark.parametrize("keep", ["0", "x", "", "-1", "1.5"])
def test_pruning_refuses_a_keep_states_that_is_not_a_whole_number_from_1(
    runner: Runner, keep: str
) -> None:
    runner.assets([(OLDER, 11), (STATE, 12)])
    result = _publish(runner, "Prune old state snapshots", KEEP_STATES=keep)
    assert result.returncode == 1
    assert _errors(result) == [f"::error::KEEP_STATES must be a whole number from 1, not '{keep}'"]
    assert (runner.calls(), runner.names()) == ([], [OLDER, STATE])


def _puts(runner: Runner) -> list[list[str]]:
    return [call.split()[1:] for call in runner.calls() if "-X PUT" in call]


def test_the_keepalive_waits_for_seven_quiet_days(runner: Runner) -> None:
    result = _publish(runner, "Keep the schedule enabled", FAKE_LAST_COMMIT="2026-11-01T14:17:01Z")
    assert result.returncode == 0, result.stderr
    assert _puts(runner) == []


@pytest.mark.parametrize(("missing", "sha"), [("1", []), ("", ["-f", "sha=abc123"])])
def test_the_keepalive_commits_after_seven_quiet_days(
    runner: Runner, missing: str, sha: list[str]
) -> None:
    result = _publish(
        runner,
        "Keep the schedule enabled",
        FAKE_LAST_COMMIT="2026-11-01T14:17:00Z",
        FAKE_CONTENTS_MISSING=missing,
        FAKE_CONTENTS_SHA="abc123",
    )
    assert result.returncode == 0, result.stderr
    content = base64.b64encode(f'{{\n  "state": "{STATE}"\n}}\n'.encode()).decode()
    path = f"repos/{REPOSITORY}/contents/data/last-sync.json"
    # The commit message is one argument; the log splits it on spaces.
    assert _puts(runner) == [
        [
            "api",
            "-X",
            "PUT",
            path,
            "-f",
            "message=data:",
            "record",
            "the",
            "last",
            "scheduled",
            "sync",
            "-f",
            f"content={content}",
            *sha,
        ],
    ]


def test_the_amplify_build_needs_its_webhook(runner: Runner) -> None:
    result = _publish(runner, "Start the Amplify build", WEBHOOK="")
    assert result.returncode == 1
    assert _errors(result) == [
        "::error::the AMPLIFY_WEBHOOK_URL secret is not set; the dashboard was not rebuilt"
    ]
    assert [call for call in runner.calls() if call.startswith("curl")] == []


def test_the_amplify_build_is_started_through_its_webhook(runner: Runner) -> None:
    hook = "https://webhooks.example.test/build?token=t"
    result = _publish(runner, "Start the Amplify build", WEBHOOK=hook)
    assert result.returncode == 0, result.stderr
    assert [call for call in runner.calls() if call.startswith("curl")] == [
        "curl -fsS --max-time 30 --retry 3 --retry-all-errors -X POST "
        f"-H Content-Type: application/json -d {{}} {hook}"
    ]


# The report job -------------------------------------------------------------------------------

# A run that was due, saved its state, and published it, with the dashboard copy held.
HELD = {"SYNC": "success", "PUBLISH": "success", "DUE": "true", "DASHBOARD": "false"}


@pytest.mark.parametrize(
    ("env", "code", "line"),
    [
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "success",
                "DUE": "true",
                "CODE": "0",
                "DASHBOARD": "true",
            },
            0,
            "synced, saved, and published",
            id="published",
        ),
        pytest.param(
            {"SYNC": "success", "PUBLISH": "skipped", "DUE": "false"},
            0,
            "no sync was due",
            id="not due",
        ),
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "skipped",
                "DUE": "true",
                "CODE": "0",
                "DRY_RUN": "true",
            },
            0,
            "dry run: sync exited 0",
            id="dry run",
        ),
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "success",
                "DUE": "true",
                "CODE": "2",
                "DASHBOARD": "true",
            },
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy replaced",
            id="exit 2, copy replaced",
        ),
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "success",
                "DUE": "true",
                "CODE": "2",
                "DASHBOARD": "false",
            },
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy held",
            id="exit 2, copy held",
        ),
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "success",
                "DUE": "true",
                "CODE": "0",
                "DASHBOARD": "false",
            },
            1,
            "::error::the dashboard copy was held: see the check step",
            id="copy held",
        ),
        pytest.param(
            {
                "SYNC": "success",
                "PUBLISH": "skipped",
                "DUE": "true",
                "CODE": "0",
                "GITHUB_REF": "refs/heads/feature/x",
            },
            1,
            "::error::a run publishes only from main",
            id="a run from a branch",
        ),
        pytest.param(
            {"SYNC": "failure", "PUBLISH": "skipped", "DUE": "true", "CODE": "1"},
            1,
            "::error::the sync job did not succeed (failure)",
            id="the sync failed",
        ),
        pytest.param(
            {"SYNC": "success", "PUBLISH": "success", "DUE": "true", "CODE": ""},
            1,
            "::error::the sync exited nothing; its state was saved and the dashboard copy held",
            id="no exit code",
        ),
        # D44: the sync job names the gates that held the copy.
        pytest.param(
            {**HELD, "CODE": "0", "HELD": "check"},
            1,
            "::error::the dashboard copy was held: see the check step",
            id="held by the check step",
        ),
        pytest.param(
            {**HELD, "CODE": "0", "HELD": "stored"},
            1,
            "::error::the dashboard copy was held: see the stored checks step",
            id="held by the stored checks",
        ),
        pytest.param(
            {**HELD, "CODE": "0", "HELD": "verify"},
            1,
            "::error::the dashboard copy was held: see the verify step",
            id="held by verify",
        ),
        pytest.param(
            {**HELD, "CODE": "0", "HELD": "check stored"},
            1,
            "::error::the dashboard copy was held: see the check step and the stored checks step",
            id="held by the check step and the stored checks",
        ),
        pytest.param(
            {**HELD, "CODE": "0", "HELD": "elsewhere"},
            1,
            "::error::the dashboard copy was held: see the sync job",
            id="held by a gate the report does not know",
        ),
        pytest.param(
            {**HELD, "CODE": "2", "HELD": "check"},
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy held",
            id="exit 2, held by the check step",
        ),
        pytest.param(
            {**HELD, "CODE": "2", "HELD": "stored"},
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy held: "
            "see the stored checks step",
            id="exit 2, held by the stored checks",
        ),
        pytest.param(
            {**HELD, "CODE": "2", "HELD": "verify"},
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy held: "
            "see the verify step",
            id="exit 2, held by verify",
        ),
        pytest.param(
            {**HELD, "CODE": "2", "HELD": "check stored"},
            1,
            "::error::the sync exited 2; its state was saved and the dashboard copy held: "
            "see the check step and the stored checks step",
            id="exit 2, held by the check step and the stored checks",
        ),
        pytest.param(
            {**HELD, "CODE": "0", "DASHBOARD": "true", "HELD": ""},
            0,
            "synced, saved, and published",
            id="every gate passed",
        ),
    ],
)
def test_the_report(runner: Runner, env: dict[str, str], code: int, line: str) -> None:
    defaults = {
        "GITHUB_REF": "refs/heads/main",
        "DRY_RUN": "",
        "DASHBOARD": "",
        "CODE": "",
        "HELD": "",
    }
    result = runner.run(
        "Every step that was due ran, and the dashboard copy was replaced", **{**defaults, **env}
    )
    assert (result.returncode, result.stdout.splitlines()[-1]) == (code, line)
    assert len(_errors(result)) == code


def test_every_shell_step_the_tests_run_is_in_the_workflow() -> None:
    """The steps above, by name: a renamed step fails here, not silently in a test that skips."""
    names = [
        "Is a sync due",
        "Public tracking configuration",
        "Sync",
        "Stored checks",
        "Last full verify on record",
        "Is the full verify due",
        "Verify",
        "Hold or replace the dashboard copy",
        "Snapshot",
        "Finish an interrupted dashboard replacement",
        "Upload the state snapshot",
        "Replace the dashboard copy",
        "Prune old state snapshots",
        "Keep the schedule enabled",
        "Start the Amplify build",
        "Every step that was due ran, and the dashboard copy was replaced",
    ]
    assert [bool(re.search(r"\S", step_script(name))) for name in names] == [True] * len(names)


# The permission split -------------------------------------------------------------------------
#
# The shell steps above never see the jobs' permissions, triggers, or `if:` conditions, which are
# what keep the write token away from the project's code and publishing on main. The contract
# below reads them from the workflow file; the negative cases feed it edited copies.


def _tokens(text: str) -> list[tuple[int, str, str | None]]:
    """The workflow's lines as (indent, content, block): comments and blank lines dropped, a
    ``key: |`` line carrying its block's text, and ``- key: value`` read as a ``-`` at the dash's
    indent followed by ``key: value`` two columns deeper."""
    lines = text.splitlines()
    tokens: list[tuple[int, str, str | None]] = []
    i = 0
    while i < len(lines):
        line, stripped = lines[i], lines[i].strip()
        i += 1
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if stripped.startswith("- "):
            tokens.append((indent, "-", None))
            indent, stripped = indent + 2, stripped[2:].strip()
        block = None
        if stripped.endswith(": |"):
            body = []
            while i < len(lines) and (
                not lines[i].strip() or len(lines[i]) - len(lines[i].lstrip()) > indent
            ):
                body.append(lines[i])
                i += 1
            block, stripped = textwrap.dedent("\n".join(body)), stripped.removesuffix(" |")
        tokens.append((indent, stripped, block))
    return tokens


def _node(tokens: list[tuple[int, str, str | None]], pos: int, indent: int) -> tuple[Any, int]:
    """The block mapping or list at ``indent`` from ``tokens[pos]``: the YAML this workflow
    writes. Anything else (a flow mapping, an anchor, a list at its key's indent) reads as a
    different value, so the contract fails closed."""
    if tokens[pos][1] == "-":
        items: list[Any] = []
        while pos < len(tokens) and tokens[pos][:2] == (indent, "-"):
            item, pos = _node(tokens, pos + 1, indent + 2)
            items.append(item)
        return items, pos
    mapping: dict[str, Any] = {}
    while pos < len(tokens) and tokens[pos][0] == indent and tokens[pos][1] != "-":
        _, content, block = tokens[pos]
        key, colon, rest = content.partition(":")
        assert colon and key not in mapping, f"cannot read {content!r}"
        pos += 1
        if block is not None:
            mapping[key] = block
        elif rest.strip():
            value = rest.strip()
            quoted = value.startswith('"') and value.endswith('"')
            mapping[key] = value[1:-1] if quoted else re.sub(r"\s+#.*$", "", value)
        elif pos < len(tokens) and tokens[pos][0] > indent:
            mapping[key], pos = _node(tokens, pos, tokens[pos][0])
        else:
            mapping[key] = None
    return mapping, pos


def _contract(text: str) -> dict[str, object]:
    """What keeps the write token away from the project's code, read from a workflow file."""
    tokens = _tokens(text)
    tree, end = _node(tokens, 0, 0)
    assert end == len(tokens), f"unread from {tokens[end]!r}"
    jobs = tree["jobs"]
    steps = jobs["publish"]["steps"]
    named = {step.get("name"): step for step in steps}
    runs = "\n".join(str(step.get("run", "")) for step in steps)
    return {
        "triggers": sorted(tree["on"]),
        "permissions": {
            "workflow": tree["permissions"],
            **{job: spec.get("permissions") for job, spec in jobs.items()},
        },
        "publish if": jobs["publish"].get("if"),
        "publish uses": [str(step["uses"]).split("@")[0] for step in steps if "uses" in step],
        "publish runs uv, python, or pip": bool(
            re.search(r"(^|[\s;&|(])(uv|uvx|python3?|pip3?)(\s|$)", runs, re.MULTILINE)
        ),
        "publish runs ghactivity": bool(
            re.search(r"(^|[\s;&|(])ghactivity(\s|$)", runs, re.MULTILINE)
        ),
        **{
            key: {"id": named[name].get("id"), "if": named[name].get("if")}
            for key, name in (
                ("upload", "Upload the state snapshot"),
                ("prune", "Prune old state snapshots"),
                ("keep-alive", "Keep the schedule enabled"),
            )
        },
    }


HOUSEKEEPING = "${{ !cancelled() && steps.upload.outcome == 'success' }}"
PERMISSIONS = {
    "workflow": "{}",
    "sync": {"contents": "read", "actions": "read"},
    "publish": {"contents": "write"},
    "report": "{}",
}
CONTRACT = {
    "triggers": ["schedule", "workflow_dispatch"],
    "permissions": PERMISSIONS,
    "publish if": "needs.sync.outputs.saved == 'true' && github.ref == 'refs/heads/main'",
    "publish uses": ["actions/download-artifact"],
    "publish runs uv, python, or pip": False,
    "publish runs ghactivity": False,
    "upload": {"id": "upload", "if": None},
    "prune": {"id": None, "if": HOUSEKEEPING},
    "keep-alive": {"id": None, "if": HOUSEKEEPING},
}


def test_the_workflow_keeps_its_permission_split() -> None:
    """Only publish can write; it runs from main on the two triggers, executes no project code
    (the stored checks and the full verify run in the sync job, D44), and its housekeeping waits
    for its own upload."""
    found = _contract(WORKFLOW.read_text())
    assert found == CONTRACT
    assert (len(found), len(PERMISSIONS)) == (9, 4)


def _replace(old: str, new: str) -> Callable[[str], str]:
    def edit(text: str) -> str:
        assert text.count(old) == 1, f"{old!r} is in the workflow {text.count(old)} times"
        return text.replace(old, new)

    return edit


def _append(extra: str) -> Callable[[str], str]:
    return lambda text: text + extra


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        pytest.param(
            _replace("      contents: read\n", "      contents: write\n"),
            {"permissions": {**PERMISSIONS, "sync": {"contents": "write", "actions": "read"}}},
            id="the sync job can write",
        ),
        pytest.param(
            _replace("      actions: read\n", "      actions: write\n"),
            {"permissions": {**PERMISSIONS, "sync": {"contents": "read", "actions": "write"}}},
            id="the sync job can change runs and delete artifacts",
        ),
        pytest.param(
            _append(
                "  mirror:\n    runs-on: ubuntu-24.04\n    permissions:\n      contents: write\n"
                "    steps:\n      - run: echo mirrored\n"
            ),
            {"permissions": {**PERMISSIONS, "mirror": {"contents": "write"}}},
            id="another job can write",
        ),
        pytest.param(
            _replace(" && github.ref == 'refs/heads/main'", ""),
            {"publish if": "needs.sync.outputs.saved == 'true'"},
            id="publish runs from any branch",
        ),
        pytest.param(
            _replace("  workflow_dispatch:\n", "  pull_request_target:\n  workflow_dispatch:\n"),
            {"triggers": ["pull_request_target", "schedule", "workflow_dispatch"]},
            id="a trigger whose ref is main for any pull request",
        ),
        pytest.param(
            _replace(
                "      - uses: actions/download-artifact@",
                "      - uses: actions/checkout@v4\n      - uses: actions/download-artifact@",
            ),
            {"publish uses": ["actions/checkout", "actions/download-artifact"]},
            id="publish checks out the project",
        ),
        pytest.param(
            _replace(
                "      - name: Finish an interrupted dashboard replacement\n",
                "      - run: uv run --no-sync python scripts/scheduled_sync.py assets r.json\n"
                "      - name: Finish an interrupted dashboard replacement\n",
            ),
            {"publish runs uv, python, or pip": True},
            id="publish runs the project's code",
        ),
        pytest.param(
            _replace(
                "      - name: Finish an interrupted dashboard replacement\n",
                "      - run: uv run --no-sync ghactivity verify --stored-only --report s.json\n"
                "      - name: Finish an interrupted dashboard replacement\n",
            ),
            {"publish runs uv, python, or pip": True, "publish runs ghactivity": True},
            id="publish runs the stored checks",
        ),
        pytest.param(
            _replace(
                "      - name: Finish an interrupted dashboard replacement\n",
                "      - run: ghactivity verify --max-minutes 15 --report verify.json\n"
                "      - name: Finish an interrupted dashboard replacement\n",
            ),
            {"publish runs ghactivity": True},
            id="publish runs the full verify, installed as a command",
        ),
        pytest.param(
            _replace("        id: upload\n", ""),
            {"upload": {"id": None, "if": None}},
            id="the upload step loses the id housekeeping waits for",
        ),
        pytest.param(
            _replace(
                f"        if: {HOUSEKEEPING}\n        # Read from the release",
                "        if: ${{ always() }}\n        # Read from the release",
            ),
            {"prune": {"id": None, "if": "${{ always() }}"}},
            id="pruning runs after a failed upload",
        ),
    ],
)
def test_the_contract_reads_each_change_to_the_split(
    tmp_path: Path, edit: Callable[[str], str], changed: dict[str, object]
) -> None:
    """D39: an edited copy of the workflow in the test's directory, read by the same contract."""
    copy = tmp_path / "sync.yml"
    copy.write_text(edit(WORKFLOW.read_text()))
    found = _contract(copy.read_text())
    assert {key: value for key, value in found.items() if value != CONTRACT[key]} == changed


# The verify gate's wiring ---------------------------------------------------------------------
#
# The shell steps of the gate (D44) are run above with the values a test gives them. Which step's
# output each one reads, when each runs, and what the publish job is told are in the workflow
# file: the contract below reads them, and the negative cases feed it edited copies.

DUE_AND_NO_DRY_RUN = "steps.due.outputs.due == 'true' && inputs.dry_run != true"
WOULD_REPLACE = (
    "steps.check.outputs.publish_dashboard == 'true' "
    "&& steps.stored.outputs.stored_passed == 'true'"
)
VERIFY_PASSED = "steps.verify.outputs.verify_passed == 'true'"
SHARED = ("GITHUB_TOKEN", "TRACKING_CONFIG_PATH")


def _gate(text: str) -> dict[str, Any]:
    """How verify gates the dashboard copy, read from a workflow file."""
    tokens = _tokens(text)
    tree, end = _node(tokens, 0, 0)
    assert end == len(tokens), f"unread from {tokens[end]!r}"
    jobs = tree["jobs"]
    steps = jobs["sync"]["steps"]
    named = {step["name"]: step for step in steps if "name" in step}
    sync_env, verify_env = (named[name].get("env") or {} for name in ("Sync", "Verify"))
    conditions = [spec["if"] for spec in jobs.values() if "if" in spec]
    conditions += [step["if"] for spec in jobs.values() for step in spec["steps"] if "if" in step]
    return {
        "the publish job is told": {
            key: jobs["sync"]["outputs"].get(key) for key in ("publish_dashboard", "held_by")
        },
        "steps": {
            name: {key: named[name].get(key) for key in ("id", "if", "env")}
            for name in (
                "Stored checks",
                "Last full verify on record",
                "Is the full verify due",
                "Verify",
                "Hold or replace the dashboard copy",
            )
        },
        "uploads": [
            {"if": step.get("if"), **{key: step["with"].get(key) for key in UPLOAD}}
            for step in steps
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ],
        "verify reads as the sync does": [
            key for key in SHARED if key in sync_env and verify_env.get(key) == sync_env[key]
        ],
        "an if: compares a number": any(
            re.search(r"([=!]=|[<>]=?)\s*'?-?[0-9]", condition) for condition in conditions
        ),
    }


UPLOAD = ("name", "path", "retention-days", "if-no-files-found")
GATE: dict[str, Any] = {
    "the publish job is told": {
        "publish_dashboard": "${{ steps.gate.outputs.publish_dashboard }}",
        "held_by": "${{ steps.gate.outputs.held_by }}",
    },
    "steps": {
        "Stored checks": {"id": "stored", "if": DUE_AND_NO_DRY_RUN, "env": None},
        "Last full verify on record": {
            "id": "record",
            "if": WOULD_REPLACE,
            "env": {"GH_TOKEN": "${{ github.token }}"},
        },
        "Is the full verify due": {
            "id": "verify_due",
            "if": WOULD_REPLACE,
            "env": {
                "STARTED": "${{ steps.start.outputs.at }}",
                "PASSED": "${{ steps.record.outputs.last_passed }}",
                "FAILED": "${{ steps.record.outputs.last_failed }}",
            },
        },
        "Verify": {
            "id": "verify",
            "if": "steps.verify_due.outputs.verify == 'true'",
            "env": {
                "GITHUB_TOKEN": "${{ github.token }}",
                "TRACKING_CONFIG_PATH": "${{ steps.repos.outputs.config }}",
            },
        },
        "Hold or replace the dashboard copy": {
            "id": "gate",
            "if": DUE_AND_NO_DRY_RUN,
            "env": {
                "CHECK": "${{ steps.check.outputs.publish_dashboard }}",
                "STORED": "${{ steps.stored.outputs.stored_passed }}",
                "DUE": "${{ steps.verify_due.outputs.verify }}",
                "VERIFY": "${{ steps.verify.outputs.verify_passed }}",
            },
        },
    },
    "uploads": [
        {
            "if": VERIFY_PASSED,
            "name": "verified",
            "path": "verify/",
            "retention-days": "30",
            "if-no-files-found": "error",
        },
        {
            "if": "steps.verify.outputs.verify_passed == 'false'",
            "name": "verify-failed",
            "path": "verify/",
            "retention-days": "30",
            "if-no-files-found": "error",
        },
        {
            "if": "steps.save.outputs.saved == 'true'",
            "name": "snapshot",
            "path": "out/",
            "retention-days": "7",
            "if-no-files-found": "error",
        },
    ],
    "verify reads as the sync does": list(SHARED),
    "an if: compares a number": False,
}


def test_the_workflow_gates_the_dashboard_copy_on_verify() -> None:
    """The stored checks run on every run that is due and no dry run, and no token reaches them;
    the record, the due rule, and the full verify run only when the check step and the stored
    checks would replace the copy; the publish job is told what the gate step decided; and each
    full verify leaves one artifact, named for its result."""
    found = _gate(WORKFLOW.read_text())
    assert found == GATE
    assert (len(found), len(found["steps"]), len(found["uploads"])) == (5, 5, 3)


def _steps(name: str, **changed: object) -> dict[str, object]:
    return {"steps": {**GATE["steps"], name: {**GATE["steps"][name], **changed}}}


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        pytest.param(
            _replace(
                "publish_dashboard: ${{ steps.gate.outputs.publish_dashboard }}",
                "publish_dashboard: ${{ steps.check.outputs.publish_dashboard }}",
            ),
            {
                "the publish job is told": {
                    **GATE["the publish job is told"],
                    "publish_dashboard": "${{ steps.check.outputs.publish_dashboard }}",
                }
            },
            id="the check step alone decides the copy",
        ),
        pytest.param(
            _replace(
                f"        id: stored\n        if: {DUE_AND_NO_DRY_RUN}\n",
                "        id: stored\n        if: steps.due.outputs.due == 'true'\n",
            ),
            _steps("Stored checks", **{"if": "steps.due.outputs.due == 'true'"}),
            id="the stored checks run on a dry run",
        ),
        pytest.param(
            _replace(
                "        id: stored\n",
                "        id: stored\n        env:\n          GITHUB_TOKEN: ${{ github.token }}\n",
            ),
            _steps("Stored checks", env={"GITHUB_TOKEN": "${{ github.token }}"}),
            id="the stored checks are given a token",
        ),
        pytest.param(
            _replace(
                f"        id: verify_due\n        if: {WOULD_REPLACE}\n",
                f"        id: verify_due\n        if: {DUE_AND_NO_DRY_RUN}\n",
            ),
            _steps("Is the full verify due", **{"if": DUE_AND_NO_DRY_RUN}),
            id="the full verify is decided whatever the earlier gates said",
        ),
        pytest.param(
            _replace(
                "          PASSED: ${{ steps.record.outputs.last_passed }}\n"
                "          FAILED: ${{ steps.record.outputs.last_failed }}\n",
                "          PASSED: ${{ steps.record.outputs.last_failed }}\n"
                "          FAILED: ${{ steps.record.outputs.last_passed }}\n",
            ),
            _steps(
                "Is the full verify due",
                env={
                    "STARTED": "${{ steps.start.outputs.at }}",
                    "PASSED": "${{ steps.record.outputs.last_failed }}",
                    "FAILED": "${{ steps.record.outputs.last_passed }}",
                },
            ),
            id="a failed verify is read as the last passed one",
        ),
        pytest.param(
            _replace(
                "          VERIFY: ${{ steps.verify.outputs.verify_passed }}\n",
                "          VERIFY: ${{ steps.verify_due.outputs.verify }}\n",
            ),
            _steps(
                "Hold or replace the dashboard copy",
                env={
                    **GATE["steps"]["Hold or replace the dashboard copy"]["env"],
                    "VERIFY": "${{ steps.verify_due.outputs.verify }}",
                },
            ),
            id="the gate reads 'due' as 'passed'",
        ),
        pytest.param(
            _replace(
                "          TRACKING_CONFIG_PATH: ${{ steps.repos.outputs.config }}\n"
                "        # Without --exact",
                "        # Without --exact",
            ),
            {
                **_steps("Verify", env={"GITHUB_TOKEN": "${{ github.token }}"}),
                "verify reads as the sync does": ["GITHUB_TOKEN"],
            },
            id="the full verify reads the packaged configuration, private repositories included",
        ),
        pytest.param(
            _replace("          name: verify-failed\n", "          name: verified\n"),
            {
                "uploads": [
                    GATE["uploads"][0],
                    {**GATE["uploads"][1], "name": "verified"},
                    GATE["uploads"][2],
                ]
            },
            id="a failed verify is recorded as one that passed",
        ),
        pytest.param(
            _replace(
                f"        if: {VERIFY_PASSED}\n", "        if: steps.verify.outputs.exit == '0'\n"
            ),
            {
                "uploads": [
                    {**GATE["uploads"][0], "if": "steps.verify.outputs.exit == '0'"},
                    *GATE["uploads"][1:],
                ],
                "an if: compares a number": True,
            },
            id="a condition compares an exit code (gap 107)",
        ),
    ],
)
def test_the_gate_contract_reads_each_change_to_the_wiring(
    tmp_path: Path, edit: Callable[[str], str], changed: dict[str, object]
) -> None:
    """D39: an edited copy of the workflow in the test's directory, read by the same contract."""
    copy = tmp_path / "sync.yml"
    copy.write_text(edit(WORKFLOW.read_text()))
    found = _gate(copy.read_text())
    assert {key: value for key, value in found.items() if value != GATE[key]} == changed
