"""The shell steps of .github/workflows/sync.yml (redesign plan D41), run as GitHub runs them.

Each test takes a step's ``run:`` script from the workflow file and runs it under
``bash --noprofile --norc -eo pipefail`` with the workflow's ``env:``, the variables GitHub sets,
and the step's own inputs. Stand-ins on PATH answer for ``gh``, ``uv``, ``date``, and ``curl``:
``gh`` keeps a release's asset list in a JSON file and changes it as GitHub does on upload,
delete, and rename (D39: a stub of responses GitHub sends); ``uv`` records its arguments and
answers as the test says; ``date`` answers a fixed time (D40); ``curl`` records its arguments.
``jq``, ``awk``, ``grep``, ``tr``, and ``base64`` are the system's own, as on the runner.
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
with open(os.environ["FAKE_UV_LOG"], "a") as log:
    log.write(json.dumps({"args": sys.argv[1:],
                          "config": os.environ.get("TRACKING_CONFIG_PATH")}) + "\n")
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


APP_SETTINGS = (
    "::error::the SYNC_APP_CLIENT_ID variable and the SYNC_APP_PRIVATE_KEY secret are not both "
    "set; nothing was synced"
)


@pytest.mark.parametrize(
    ("client_id", "has_key", "errors"),
    [
        pytest.param("Iv23liSyncApp", "true", [], id="both set"),
        pytest.param("", "true", [APP_SETTINGS], id="no client id"),
        pytest.param("Iv23liSyncApp", "false", [APP_SETTINGS], id="no private key"),
        pytest.param("", "false", [APP_SETTINGS], id="neither"),
    ],
)
def test_the_app_settings_must_both_be_set(
    runner: Runner, client_id: str, has_key: str, errors: list[str]
) -> None:
    """The step reads whether the secret is set, never its value."""
    result = runner.run("App settings", CLIENT_ID=client_id, HAS_KEY=has_key)
    assert (result.returncode, _errors(result)) == (1 if errors else 0, errors)
    assert runner.calls() == []


def test_the_tracking_configuration_skips_no_repository(runner: Runner) -> None:
    """D41 Phase 2: the App reads every tracked repository, so the workflow names no skip list."""
    result = runner.run("Tracking configuration", FAKE_UV_STDOUT="config=x\nrepos=a b\n")
    assert result.returncode == 0, result.stderr
    assert "SKIP" not in _workflow_env()
    assert [call["args"] for call in runner.uv_calls()] == [
        [
            "run",
            "--no-sync",
            "python",
            "scripts/scheduled_sync.py",
            "public-config",
            "--out",
            f"{runner.temp}/tracking.sync.toml",
        ],
    ]
    assert runner.outputs() == {"config": "x", "repos": "a b"}


def _sync(runner: Runner, **env: str) -> subprocess.CompletedProcess[str]:
    config = runner.root / "tracking.sync.toml"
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
def test_the_sync_runs_on_the_tracking_configuration_without_repo(
    runner: Runner, inputs: dict[str, str], extra: list[str]
) -> None:
    result = _sync(runner, **inputs)
    assert result.returncode == 0, result.stderr
    assert runner.uv_calls() == [
        {
            "args": ["run", "--no-sync", "ghactivity", "sync", "--max-minutes", "50", *extra],
            "config": str(runner.root / "tracking.sync.toml"),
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
    assert _errors(result) == [f"::error::the tracking configuration '{missing}' is missing"]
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
    ],
)
def test_the_report(runner: Runner, env: dict[str, str], code: int, line: str) -> None:
    result = runner.run(
        "Every step that was due ran, and the dashboard copy was replaced",
        **{"GITHUB_REF": "refs/heads/main", "DRY_RUN": "", "DASHBOARD": "", "CODE": "", **env},
    )
    assert (result.returncode, result.stdout.splitlines()[-1]) == (code, line)


def test_every_shell_step_the_tests_run_is_in_the_workflow() -> None:
    """The steps above, by name: a renamed step fails here, not silently in a test that skips."""
    names = [
        "Is a sync due",
        "App settings",
        "Tracking configuration",
        "Sync",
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
# what keep the write token away from the project's code and publishing on main, nor which steps
# read the App's token, which can read the private repositories (D41 Phase 2). The contract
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
    """What keeps the write token away from the project's code, and the App's token inside the
    Sync step with read access to four permissions, read from a workflow file."""
    tokens = _tokens(text)
    tree, end = _node(tokens, 0, 0)
    assert end == len(tokens), f"unread from {tokens[end]!r}"
    jobs = tree["jobs"]
    steps = jobs["publish"]["steps"]
    named = {step.get("name"): step for step in steps}
    runs = "\n".join(str(step.get("run", "")) for step in steps)
    (app,) = [step for step in jobs["sync"]["steps"] if step.get("id") == "app"]
    return {
        "sync outputs": jobs["sync"]["outputs"],
        "app token readers": [
            f"{job}: {step.get('name')}"
            for job, spec in jobs.items()
            for step in spec["steps"]
            if "steps.app.outputs" in repr(step)
        ],
        "app token": {
            "uses": str(app["uses"]).split("@")[0],
            "permissions": {
                key: value for key, value in app["with"].items() if key.startswith("permission-")
            },
        },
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
    "sync": {"contents": "read"},
    "publish": {"contents": "write"},
    "report": "{}",
}
SYNC_OUTPUTS = {
    "due": "${{ steps.due.outputs.due }}",
    "sync_exit": "${{ steps.sync.outputs.sync_exit }}",
    "publish_dashboard": "${{ steps.check.outputs.publish_dashboard }}",
    "saved": "${{ steps.save.outputs.saved }}",
    "state": "${{ steps.save.outputs.state }}",
}
APP_PERMISSIONS = {
    "permission-contents": "read",
    "permission-issues": "read",
    "permission-metadata": "read",
    "permission-pull-requests": "read",
}
APP_TOKEN = {"uses": "actions/create-github-app-token", "permissions": APP_PERMISSIONS}
CONTRACT = {
    "sync outputs": SYNC_OUTPUTS,
    "app token readers": ["sync: Sync"],
    "app token": APP_TOKEN,
    "triggers": ["schedule", "workflow_dispatch"],
    "permissions": PERMISSIONS,
    "publish if": "needs.sync.outputs.saved == 'true' && github.ref == 'refs/heads/main'",
    "publish uses": ["actions/download-artifact"],
    "publish runs uv, python, or pip": False,
    "upload": {"id": "upload", "if": None},
    "prune": {"id": None, "if": HOUSEKEEPING},
    "keep-alive": {"id": None, "if": HOUSEKEEPING},
}


def test_the_workflow_keeps_its_permission_split() -> None:
    """Only publish can write; it runs from main on the two triggers, executes no project code,
    and its housekeeping waits for its own upload. Only the Sync step reads the App's token,
    which is asked for read access to four permissions and leaves the job in no output."""
    found = _contract(WORKFLOW.read_text())
    assert found == CONTRACT
    assert (len(found), len(PERMISSIONS)) == (11, 4)
    assert (len(SYNC_OUTPUTS), len(APP_PERMISSIONS)) == (5, 4)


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
            {"permissions": {**PERMISSIONS, "sync": {"contents": "write"}}},
            id="the sync job can write",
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
        pytest.param(
            _replace(
                "          STARTED: ${{ steps.start.outputs.at }}\n",
                "          STARTED: ${{ steps.start.outputs.at }}\n"
                "          GITHUB_TOKEN: ${{ steps.app.outputs.token }}\n",
            ),
            {"app token readers": ["sync: Sync", "sync: Snapshot"]},
            id="another step reads the App's token",
        ),
        pytest.param(
            _replace(
                "      state: ${{ steps.save.outputs.state }}\n",
                "      state: ${{ steps.save.outputs.state }}\n"
                "      token: ${{ steps.app.outputs.token }}\n",
            ),
            {"sync outputs": {**SYNC_OUTPUTS, "token": "${{ steps.app.outputs.token }}"}},
            id="the App's token leaves the sync job",
        ),
        pytest.param(
            _replace(
                "          permission-pull-requests: read\n",
                "          permission-pull-requests: read\n          permission-members: read\n",
            ),
            {
                "app token": {
                    **APP_TOKEN,
                    "permissions": {**APP_PERMISSIONS, "permission-members": "read"},
                }
            },
            id="the App's token is asked for Members",
        ),
        pytest.param(
            _replace(
                "          permission-contents: read\n", "          permission-contents: write\n"
            ),
            {
                "app token": {
                    **APP_TOKEN,
                    "permissions": {**APP_PERMISSIONS, "permission-contents": "write"},
                }
            },
            id="the App's token is asked to write",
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
