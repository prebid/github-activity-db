"""The steps of the scheduled sync that read files (redesign plan D41, ``sync.yml``).

Each subcommand prints ``key=value`` lines, which the workflow appends to ``$GITHUB_OUTPUT``, and
exits 1 with its reason on stderr when it refuses.

- ``public-config --out TOML``: tracking.toml without the ``[[repositories]]`` entries ``--skip``
  names, written to ``--out`` and loaded back, refused unless it holds exactly the other
  repositories, in order, with every other setting unchanged; it prints the file and the
  repositories it lists. The sync runs on it without ``--repo``, so D27 marks a stored repository
  it no longer lists untracked. A ``--skip`` entry tracking.toml does not list is refused, so a
  stale skip list fails the run.
- ``assets RELEASE_JSON``: from GitHub's release response, the newest uploaded state snapshot
  (``state-<UTC time>.db.gz``) and its time. A release without a state snapshot is refused, and
  so is a state snapshot whose name is not a UTC time: no run creates its own empty database. (The
  one empty database D41's rebuild starts from is a state snapshot an operator uploads.) Which
  snapshots to delete is not decided here: the publish job reads that from the release itself.
- ``due``: whether ``--interval-hours`` have passed between the newest snapshot's run start and
  ``--now``, less 30 minutes for GitHub's delays in starting a scheduled run; a snapshot named
  after ``--now`` is refused, since no run would be due until then.
- ``last-run DATABASE``: the highest ``sync_runs`` id, 0 for none.
- ``check DATABASE``: refuses unless exactly one ``sync_runs`` row is newer than ``--after-run``,
  it is closed, and its exit code is ``--sync-exit``; then decides whether the dashboard's copy may
  be replaced: every ``--repo`` a tracked repository the run succeeded for (outcome ``complete``
  and ``last_success_at`` the run's ``finished_at``, so no item failure outside
  ``accepted_failures``), no other tracked repository stored, and ``PRAGMA user_version`` equal to
  ``--dashboard-version``.
- ``snapshot DATABASE OUT``: a copy written with ``VACUUM INTO``, checked (rollback journal,
  ``integrity_check``, ``foreign_key_check``, the source's ``user_version`` and row counts), then
  gzipped to ``OUT`` (``*.db.gz``) with a fixed header time; it prints what each check read: the
  header's journal bytes, ``integrity_check``'s answer, and how many foreign keys it checked.
- ``verify-record``: the record of the full verify (D44), from GitHub's lists of the repository's
  workflow artifacts named ``verified`` (``--passed``) and ``verify-failed`` (``--failed``), each
  one page or every page as ``gh api --paginate --slurp`` gives them. It prints the time of the
  newest artifact of each name that is not expired and comes from a run on this repository's
  ``main`` (a pull request from a fork's ``main`` has that head branch too, and is passed over),
  by ``created_at`` and whatever order GitHub lists them in, empty for none, and how many of each
  it counted. An answer it cannot read that way is refused, and the workflow then takes the full
  verify as due.
- ``verify-due``: whether the full verify is due at ``--now``, the run's start: no passed one is
  on record; a failed one is on record after the last passed one; the last passed one is 28 hours
  old or more; or it is 20 hours old or more and ``--now`` is in the night window, the
  ``--night-hours`` hours from ``--night-start-hour`` UTC, which may pass midnight.
  ``--last-passed`` and ``--last-failed`` are empty for none. A record dated after ``--now`` makes
  it due, never skipped until then. It prints ``verify=true`` or ``verify=false`` and the rule
  that decided as ``reason``.

Usage:
    python scripts/scheduled_sync.py public-config --out TOML [--config TOML] \\
        [--skip OWNER/NAME ...]
    python scripts/scheduled_sync.py assets RELEASE_JSON
    python scripts/scheduled_sync.py due --interval-hours H --last TIME --now TIME
    python scripts/scheduled_sync.py last-run DATABASE
    python scripts/scheduled_sync.py check DATABASE --after-run N --sync-exit C \\
        --dashboard-version V --repo OWNER/NAME [--repo ...]
    python scripts/scheduled_sync.py snapshot DATABASE OUT.db.gz
    python scripts/scheduled_sync.py verify-record --passed ARTIFACTS_JSON --failed ARTIFACTS_JSON
    python scripts/scheduled_sync.py verify-due --last-passed TIME --last-failed TIME --now TIME \\
        --night-start-hour H --night-hours N

TIME is UTC in the form 2026-11-08T14:17:00Z.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import tomllib
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources
from pathlib import Path

from github_activity_db.tracking import TrackingConfigError, load_tracking_config

STATE = re.compile(r"state-(\d{8}T\d{6}Z)\.db\.gz")
STATE_TIME = "%Y%m%dT%H%M%SZ"
TIME = "%Y-%m-%dT%H:%M:%SZ"
# GitHub may start a scheduled run late; a run this much short of the interval still counts.
TOLERANCE = timedelta(minutes=30)
MAX_INTERVAL_HOURS = 168
SQLITE_MAGIC = b"SQLite format 3\x00"
# Header bytes 18-19: 1 and 1 for a rollback journal, 2 and 2 for WAL (as check_db_journal.py).
ROLLBACK_JOURNAL = b"\x01\x01"
# The row counts the snapshot compares with its source, one query per table.
COUNTS = {
    "repositories": "SELECT count(*) FROM repositories",
    "pull_requests": "SELECT count(*) FROM pull_requests",
    "github_users": "SELECT count(*) FROM github_users",
    "sync_runs": "SELECT count(*) FROM sync_runs",
}
# The record of the full verify (D44): workflow artifacts of these names, from runs on this branch.
VERIFIED = "verified"
VERIFY_FAILED = "verify-failed"
RECORD_BRANCH = "main"
# The full verify is due this many hours after the last one that passed: the first when the run
# starts in the night window, the second at any hour.
VERIFY_AT_NIGHT_AFTER_HOURS = 20
VERIFY_AT_ANY_HOUR_AFTER_HOURS = 28


class Refusal(Exception):
    """A subcommand refuses its input; the message says why."""


REPOSITORY_HEADER = "[[repositories]]"


def _without_repositories(text: str, skipped: set[str]) -> str:
    """``text`` without each ``[[repositories]]`` entry whose owner/name, ignoring case, is in
    ``skipped``. An entry runs from its header to the next table header, so a table that follows
    it is kept."""
    kept: list[str] = []
    entry: list[str] | None = None

    def close(lines: list[str] | None) -> None:
        if lines is None:
            return
        fields = tomllib.loads("".join(lines[1:]))
        if f"{fields.get('owner')}/{fields.get('name')}".lower() not in skipped:
            kept.extend(lines)

    for line in text.splitlines(keepends=True):
        if line.strip() == REPOSITORY_HEADER:
            close(entry)
            entry = [line]
        elif entry is not None and line.lstrip().startswith("["):
            close(entry)
            entry = None
            kept.append(line)
        elif entry is not None:
            entry.append(line)
        else:
            kept.append(line)
    close(entry)
    return "".join(kept)


def public_config(config: Path | None, skip: Sequence[str], out: Path) -> list[str]:
    """Write tracking.toml without the skipped repositories to ``out``; return the rest."""
    source = (
        resources.files("github_activity_db").joinpath("tracking.toml")
        if config is None
        else config
    )
    try:
        original = load_tracking_config(config)
        text = source.read_text(encoding="utf-8")
    except (TrackingConfigError, OSError) as e:
        raise Refusal(f"cannot read tracking.toml: {e}") from None
    names = original.full_names
    configured = {name.lower() for name in names}
    unknown = [entry for entry in skip if entry.lower() not in configured]
    if unknown:
        listed = ", ".join(unknown)
        raise Refusal(f"--skip names a repository tracking.toml does not list: {listed}")
    skipped = {entry.lower() for entry in skip}
    kept = [name for name in names if name.lower() not in skipped]
    if not kept:
        raise Refusal("--skip leaves no repository to sync")
    out.write_text(_without_repositories(text, skipped), encoding="utf-8")
    try:
        written = load_tracking_config(out)
    except TrackingConfigError as e:
        out.unlink()
        raise Refusal(
            f"tracking.toml without the skipped repositories does not load: {e}"
        ) from None
    if (
        written.full_names != kept
        or written.model_copy(update={"repositories": original.repositories}) != original
    ):
        out.unlink()
        raise Refusal(
            "tracking.toml without the skipped repositories differs from it in more than those "
            "entries"
        )
    return kept


@dataclass(frozen=True, slots=True)
class ReleaseAssets:
    latest: str
    latest_at: datetime


def release_assets(release: object) -> ReleaseAssets:
    assets = release.get("assets") if isinstance(release, dict) else None
    if not isinstance(assets, list):
        raise Refusal("the release response has no assets list")
    uploaded: dict[str, datetime] = {}
    for asset in assets:
        name = asset.get("name") if isinstance(asset, dict) else None
        match = STATE.fullmatch(name) if isinstance(name, str) else None
        # An upload that failed part way leaves an asset in a state other than "uploaded".
        if match is None or asset.get("state") != "uploaded":
            continue
        try:
            uploaded[match.string] = datetime.strptime(match.group(1), STATE_TIME).replace(
                tzinfo=UTC
            )
        except ValueError:
            raise Refusal(f"{name}: the state snapshot's name is not a UTC time") from None
    if not uploaded:
        raise Refusal("the release holds no uploaded state snapshot (state-<UTC time>.db.gz)")
    latest = max(uploaded)
    return ReleaseAssets(latest, uploaded[latest])


def parse_time(value: str, option: str) -> datetime:
    try:
        return datetime.strptime(value, TIME).replace(tzinfo=UTC)
    except ValueError:
        raise Refusal(f"{option} must be UTC like 2026-11-08T14:17:00Z, not {value!r}") from None


def is_due(interval_hours: str, last: datetime, now: datetime) -> bool:
    if not interval_hours.isdigit() or not 1 <= int(interval_hours) <= MAX_INTERVAL_HOURS:
        raise Refusal(
            f"--interval-hours must be a whole number from 1 to {MAX_INTERVAL_HOURS}, "
            f"not {interval_hours!r}"
        )
    if last > now:
        raise Refusal(
            f"the newest state snapshot is named {last.strftime(TIME)}, after now "
            f"({now.strftime(TIME)}): no run would be due until then"
        )
    return now - last >= timedelta(hours=int(interval_hours)) - TOLERANCE


@dataclass(frozen=True, slots=True)
class VerifyRecord:
    """The newest artifact of one name that counts as a record, and how many count."""

    newest: datetime | None
    counted: int


def verify_record(answer: object, name: str) -> VerifyRecord:
    """The record ``name`` holds in GitHub's list of a repository's artifacts: those of that name
    that are not expired and come from a run on this repository's ``RECORD_BRANCH``. ``answer``
    is one page, or a list of every page; the newest is picked by ``created_at``, not by its
    place in the list."""
    pages = answer if isinstance(answer, list) else [answer]
    if not pages:
        raise Refusal("the artifacts response holds no page")
    times: list[datetime] = []
    for page in pages:
        artifacts = page.get("artifacts") if isinstance(page, dict) else None
        if not isinstance(artifacts, list):
            raise Refusal("the artifacts response has no artifacts list")
        for artifact in artifacts:
            found = artifact.get("name") if isinstance(artifact, dict) else None
            if not isinstance(found, str):
                raise Refusal("the artifacts response lists an artifact without a name")
            if found != name:
                continue
            expired, run = artifact.get("expired"), artifact.get("workflow_run")
            if not isinstance(expired, bool) or not (run is None or isinstance(run, dict)):
                raise Refusal(
                    f"a {name} artifact does not say whether it expired or which run made it"
                )
            if expired or run is None or run.get("head_branch") != RECORD_BRANCH:
                continue
            # A pull request from a fork's own `main` has this head branch too, and its workflow
            # can upload an artifact of any name: its run's head repository is the fork.
            base, head = run.get("repository_id"), run.get("head_repository_id")
            if not isinstance(base, int) or not isinstance(head, int):
                raise Refusal(f"a {name} artifact does not say which repository its run is from")
            if head != base:
                continue
            created = artifact.get("created_at")
            try:
                times.append(datetime.strptime(str(created), TIME).replace(tzinfo=UTC))
            except ValueError:
                raise Refusal(
                    f"a {name} artifact's created_at is not UTC like 2026-11-08T14:17:00Z: "
                    f"{created!r}"
                ) from None
    return VerifyRecord(max(times, default=None), len(times))


def parse_recorded_time(value: str, option: str) -> datetime | None:
    """A time of the record; the empty value is no record."""
    if not value:
        return None
    try:
        return datetime.strptime(value, TIME).replace(tzinfo=UTC)
    except ValueError:
        raise Refusal(
            f"{option} must be empty or UTC like 2026-11-08T14:17:00Z, not {value!r}"
        ) from None


def _whole(value: str, option: str, low: int, high: int) -> int:
    if not re.fullmatch(r"[0-9]{1,2}", value) or not low <= int(value) <= high:
        raise Refusal(f"{option} must be a whole number from {low} to {high}, not {value!r}")
    return int(value)


@dataclass(frozen=True, slots=True)
class VerifyDue:
    due: bool
    # The rule that decided, as one word a log and a test can read.
    reason: str


def is_verify_due(
    last_passed: datetime | None,
    last_failed: datetime | None,
    now: datetime,
    night_start_hour: str,
    night_hours: str,
) -> VerifyDue:
    """Whether the full verify is due at ``now``, the run's start (D44). The night window is the
    ``night_hours`` hours from ``night_start_hour`` UTC, its end excluded; it may pass midnight."""
    start = _whole(night_start_hour, "--night-start-hour", 0, 23)
    hours = _whole(night_hours, "--night-hours", 1, 24)
    if last_passed is None:
        return VerifyDue(True, "no_passed_record")
    if last_passed > now or (last_failed is not None and last_failed > now):
        # A record from after the run's start cannot be aged; the verify is not put off until then.
        return VerifyDue(True, "record_after_now")
    if last_failed is not None and last_failed > last_passed:
        return VerifyDue(True, "failed_since_passed")
    age = now - last_passed
    if age >= timedelta(hours=VERIFY_AT_ANY_HOUR_AFTER_HOURS):
        return VerifyDue(True, f"{VERIFY_AT_ANY_HOUR_AFTER_HOURS}_hours_since_passed")
    if age < timedelta(hours=VERIFY_AT_NIGHT_AFTER_HOURS):
        return VerifyDue(False, f"under_{VERIFY_AT_NIGHT_AFTER_HOURS}_hours_since_passed")
    into_window = (now.hour * 60 + now.minute - start * 60) % (24 * 60)
    if into_window < hours * 60:
        return VerifyDue(True, f"{VERIFY_AT_NIGHT_AFTER_HOURS}_hours_since_passed_at_night")
    return VerifyDue(False, "outside_the_night_window")


def open_read_only(database: Path) -> sqlite3.Connection:
    """A read-only connection; a missing file is refused, never created."""
    if not database.is_file():
        raise Refusal(f"{database}: no such database file")
    return sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)


def last_run(database: Path) -> int:
    with closing(open_read_only(database)) as connection:
        try:
            ((highest,),) = connection.execute("SELECT COALESCE(MAX(id), 0) FROM sync_runs")
        except sqlite3.Error as e:
            raise Refusal(f"{database}: cannot read sync_runs: {e}") from None
    return int(highest)


@dataclass(frozen=True, slots=True)
class Verdict:
    run_id: int
    outcomes: dict[str, str]
    user_version: int
    holds: tuple[str, ...]

    @property
    def publish_dashboard(self) -> bool:
        return not self.holds


def check_run(
    database: Path, after_run: int, sync_exit: int, dashboard_version: int, repos: Sequence[str]
) -> Verdict:
    if not repos:
        raise Refusal("check needs at least one --repo")
    with closing(open_read_only(database)) as connection:
        try:
            runs = connection.execute(
                "SELECT id, status, exit_code, finished_at FROM sync_runs WHERE id > ? ORDER BY id",
                (after_run,),
            ).fetchall()
            stored = connection.execute(
                "SELECT lower(r.full_name), s.last_run_id, s.last_outcome, s.last_success_at "
                "FROM repositories r LEFT JOIN repo_sync_state s ON s.repository_id = r.id "
                "WHERE r.is_tracked"
            ).fetchall()
            ((user_version,),) = connection.execute("PRAGMA user_version")
        except sqlite3.Error as e:
            raise Refusal(f"{database}: cannot read the run records: {e}") from None
    if len(runs) != 1:
        raise Refusal(f"expected exactly one sync run newer than {after_run}, found {len(runs)}")
    ((run_id, status, exit_code, finished_at),) = runs
    if status == "running" or finished_at is None:
        raise Refusal(f"sync run {run_id} is not closed (status {status})")
    if exit_code != sync_exit:
        raise Refusal(
            f"sync run {run_id} closed with exit code {exit_code}, the sync exited {sync_exit}"
        )
    by_name = {name: row for name, *row in stored}
    outcomes: dict[str, str] = {}
    for repo in repos:
        found = by_name.get(repo.lower())
        if found is None:
            outcomes[repo] = "not stored"
            continue
        last_run_id, outcome, last_success_at = found
        if last_run_id is None:
            outcomes[repo] = "never synced"
        elif last_run_id != run_id:
            outcomes[repo] = f"last synced by run {last_run_id}"
        elif outcome == "complete" and last_success_at != finished_at:
            # The engine records success only without an item failure outside accepted_failures.
            outcomes[repo] = "complete, with failed items"
        else:
            outcomes[repo] = str(outcome)
    holds = [f"{repo}: {outcome}" for repo, outcome in outcomes.items() if outcome != "complete"]
    # A tracked repository the run did not sync (dropped from tracking.toml or skipped under
    # --repo, which marks nothing untracked) would carry stale rows into the dashboard's copy.
    synced = {repo.lower() for repo in repos}
    holds += [
        f"{name}: stored and tracked, not synced by this run"
        for name in sorted(by_name)
        if name not in synced
    ]
    if user_version != dashboard_version:
        holds.append(f"schema version {user_version}; the dashboard reads {dashboard_version}")
    return Verdict(int(run_id), outcomes, int(user_version), tuple(holds))


def _counts(connection: sqlite3.Connection) -> dict[str, int]:
    counts = {}
    for table, query in COUNTS.items():
        ((count,),) = connection.execute(query)
        counts[table] = int(count)
    return counts


@dataclass(frozen=True, slots=True)
class Snapshot:
    sha256: str
    user_version: int
    counts: dict[str, int]
    # What the copy's checks found, printed so a reader (and a test) sees each one ran.
    journal_header: str
    integrity: str
    foreign_keys_checked: int
    foreign_key_violations: int


def write_snapshot(database: Path, out: Path) -> Snapshot:
    if not out.name.endswith(".db.gz"):
        raise Refusal(f"{out}: the snapshot's name must end in .db.gz")
    copy = out.with_suffix("")
    for path in (out, copy):
        if path.exists():
            raise Refusal(f"{path} already exists")
    try:
        with closing(open_read_only(database)) as source:
            ((user_version,),) = source.execute("PRAGMA user_version")
            counts = _counts(source)
            source.execute("VACUUM INTO ?", (str(copy),))
        with copy.open("rb") as handle:
            header = handle.read(100)
        if not header.startswith(SQLITE_MAGIC) or header[18:20] != ROLLBACK_JOURNAL:
            raise Refusal(f"{copy}: not an SQLite database in rollback-journal mode")
        with closing(open_read_only(copy)) as written:
            integrity = written.execute("PRAGMA integrity_check").fetchall()
            violations = written.execute("PRAGMA foreign_key_check").fetchall()
            # How many foreign keys foreign_key_check covered, so the output shows it ran on them.
            ((foreign_keys,),) = written.execute(
                "SELECT count(*) FROM sqlite_master AS t, pragma_foreign_key_list(t.name) "
                "WHERE t.type = 'table'"
            )
            ((copied_version,),) = written.execute("PRAGMA user_version")
            copied_counts = _counts(written)
        if integrity != [("ok",)]:
            raise Refusal(f"{copy}: integrity_check answered {integrity[:5]}")
        # Each check found what a sound copy holds; the values are printed below.
        if violations:
            raise Refusal(f"{copy}: foreign_key_check found {len(violations)} violations")
        if (copied_version, copied_counts) != (user_version, counts):
            raise Refusal(
                f"{copy}: user_version {copied_version} and counts {copied_counts} differ from "
                f"the source's {user_version} and {counts}"
            )
        digest = hashlib.sha256()
        with copy.open("rb") as raw, out.open("wb") as target:
            # mtime=0: the gzip header holds no time, so the same copy gives the same bytes.
            with gzip.GzipFile(filename=copy.name, mode="wb", fileobj=target, mtime=0) as packed:
                shutil.copyfileobj(raw, packed)
        with out.open("rb") as written_out:
            for block in iter(lambda: written_out.read(1 << 20), b""):
                digest.update(block)
    except (sqlite3.Error, OSError) as e:
        out.unlink(missing_ok=True)
        raise Refusal(f"{database}: {e}") from None
    except Refusal:
        out.unlink(missing_ok=True)
        raise
    finally:
        copy.unlink(missing_ok=True)
    return Snapshot(
        digest.hexdigest(),
        int(user_version),
        counts,
        journal_header=header[18:20].hex(),
        integrity=str(integrity[0][0]),
        foreign_keys_checked=foreign_keys,
        foreign_key_violations=len(violations),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="The steps of the scheduled sync that read files.")
    commands = parser.add_subparsers(dest="command", required=True)
    public = commands.add_parser("public-config")
    public.add_argument("--config", type=Path)
    public.add_argument("--skip", nargs="*", default=[])
    public.add_argument("--out", type=Path, required=True)
    assets = commands.add_parser("assets")
    assets.add_argument("release", type=Path)
    due = commands.add_parser("due")
    due.add_argument("--interval-hours", required=True)
    due.add_argument("--last", required=True)
    due.add_argument("--now", required=True)
    last = commands.add_parser("last-run")
    last.add_argument("database", type=Path)
    check = commands.add_parser("check")
    check.add_argument("database", type=Path)
    check.add_argument("--after-run", type=int, required=True)
    check.add_argument("--sync-exit", type=int, required=True)
    check.add_argument("--dashboard-version", type=int, required=True)
    check.add_argument("--repo", action="append", default=[])
    snapshot = commands.add_parser("snapshot")
    snapshot.add_argument("database", type=Path)
    snapshot.add_argument("out", type=Path)
    record = commands.add_parser("verify-record")
    record.add_argument("--passed", type=Path, required=True)
    record.add_argument("--failed", type=Path, required=True)
    verify_due = commands.add_parser("verify-due")
    verify_due.add_argument("--last-passed", required=True)
    verify_due.add_argument("--last-failed", required=True)
    verify_due.add_argument("--now", required=True)
    verify_due.add_argument("--night-start-hour", required=True)
    verify_due.add_argument("--night-hours", required=True)
    return parser


def _read_json(path: Path, what: str) -> object:
    try:
        answer: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Refusal(f"cannot read {what}: {e}") from None
    return answer


def _recorded(at: datetime | None) -> str:
    return "" if at is None else at.strftime(TIME)


def run(args: argparse.Namespace) -> list[str]:
    """The ``key=value`` lines a subcommand prints."""
    if args.command == "public-config":
        kept = public_config(args.config, args.skip, args.out)
        return [f"config={args.out}", f"repos={' '.join(kept)}"]
    if args.command == "assets":
        found = release_assets(_read_json(args.release, "the release response"))
        return [f"latest_state={found.latest}", f"latest_state_at={found.latest_at.strftime(TIME)}"]
    if args.command == "due":
        due = is_due(
            args.interval_hours, parse_time(args.last, "--last"), parse_time(args.now, "--now")
        )
        return [f"due={'true' if due else 'false'}"]
    if args.command == "last-run":
        return [f"last_run={last_run(args.database)}"]
    if args.command == "check":
        verdict = check_run(
            args.database, args.after_run, args.sync_exit, args.dashboard_version, args.repo
        )
        for hold in verdict.holds:
            print(f"dashboard copy held: {hold}", file=sys.stderr)
        return [
            f"run_id={verdict.run_id}",
            f"publish_dashboard={'true' if verdict.publish_dashboard else 'false'}",
        ]
    if args.command == "verify-record":
        passed = verify_record(
            _read_json(args.passed, f"the {VERIFIED} artifacts response"), VERIFIED
        )
        failed = verify_record(
            _read_json(args.failed, f"the {VERIFY_FAILED} artifacts response"), VERIFY_FAILED
        )
        return [
            f"last_passed={_recorded(passed.newest)}",
            f"last_failed={_recorded(failed.newest)}",
            f"passed_records={passed.counted}",
            f"failed_records={failed.counted}",
        ]
    if args.command == "verify-due":
        decided = is_verify_due(
            parse_recorded_time(args.last_passed, "--last-passed"),
            parse_recorded_time(args.last_failed, "--last-failed"),
            parse_time(args.now, "--now"),
            args.night_start_hour,
            args.night_hours,
        )
        return [f"verify={'true' if decided.due else 'false'}", f"reason={decided.reason}"]
    found_snapshot = write_snapshot(args.database, args.out)
    return [
        f"sha256={found_snapshot.sha256}",
        f"user_version={found_snapshot.user_version}",
        f"journal_header={found_snapshot.journal_header}",
        f"integrity_check={found_snapshot.integrity}",
        f"foreign_keys_checked={found_snapshot.foreign_keys_checked}",
        f"foreign_key_violations={found_snapshot.foreign_key_violations}",
        *(f"{table}={count}" for table, count in found_snapshot.counts.items()),
    ]


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        lines = run(args)
    except Refusal as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
