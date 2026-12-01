"""`ghactivity sync` (redesign plan 5.3, 5.7): a run of the engine, or with --dry-run its plan;
and `ghactivity verify` (5.4, version 1, D43): the database against a fresh index.

Every usage error exits 1, as a run that never starts does (gap 69): ``ExitCodeGroup`` turns a
``click.UsageError`` into that, and a failure before the claim (a missing or unmigrated database
file, a refused claim, a database error) is printed and exits 1. A run that starts prints its
report and exits with the engine's code: 0, 2, or 1 (5.3 step 8). A verify that never starts (the
same causes, a sync run holding the lock, a report path that cannot be opened) exits 1 before any
request; one that starts prints its summary and exits with its own code: 0, 2, or 1 (5.4). With
``--stored-only`` verify sends no request and needs no token.
"""

from __future__ import annotations

import contextlib
import errno
import os
import sys
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Annotated, NoReturn, TextIO

import click
import typer
from rich.console import Console

import github_activity_db
from github_activity_db.cli import common
from github_activity_db.cli.common import run_async_command
from github_activity_db.config import get_settings
from github_activity_db.source import Clock, RepositoryRecord
from github_activity_db.sync import engine, runs
from github_activity_db.sync import verify as verification
from github_activity_db.sync.deletions import AllowDeletionsError, parse_allow_deletions
from github_activity_db.sync.engine import RepositoryReport, SyncOptions, SyncReport
from github_activity_db.sync.verify import DifferenceClass, Verification, VerifyOptions
from github_activity_db.tracking import TrackedRepository, TrackingConfig


def sync(
    repo: Annotated[
        list[str] | None,
        typer.Option(
            "--repo",
            "-r",
            metavar="OWNER/NAME",
            help="Sync only this configured repository; give it once per repository.",
        ),
    ] = None,
    max_minutes: Annotated[
        list[int] | None,
        typer.Option(
            "--max-minutes",
            min=1,
            metavar="N",
            help="Issue no request after N minutes; the run records what it did not reach.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Resolve, index, and plan; write nothing and take no lock."),
    ] = False,
    allow_deletions: Annotated[
        list[str] | None,
        typer.Option(
            "--allow-deletions",
            metavar="OWNER/NAME=N",
            help="Delete all of this configured repository's deletion candidates when there "
            "are at most N, past the delete guard.",
        ),
    ] = None,
    prune_untracked: Annotated[
        bool,
        typer.Option(
            "--prune-untracked",
            help="Delete the repositories already untracked when the run starts.",
        ),
    ] = False,
    break_lock: Annotated[
        bool,
        typer.Option("--break-lock", help="Mark a running sync aborted and claim the run."),
    ] = False,
) -> None:
    """Sync the tracked repositories into the database (redesign plan 5.3)."""
    minutes = _once("--max-minutes", max_minutes)
    approval_value = _once("--allow-deletions", allow_deletions)
    if dry_run and break_lock:
        raise click.UsageError("--dry-run takes no lock, so --break-lock does not apply")
    settings = get_settings()
    file = settings.tracking_config()
    config = file.config
    repositories = _configured(repo, config) if repo else None
    try:
        approval = (
            parse_allow_deletions(approval_value, config) if approval_value is not None else None
        )
    except AllowDeletionsError as e:
        raise click.UsageError(str(e)) from None
    token = common.github_token()
    clock = common.clock()
    options = SyncOptions(
        database_url=settings.database_url,
        config=file,
        trigger=runs.trigger(os.environ),
        code_version=runs.code_version(Path(github_activity_db.__file__).parent, os.environ),
        repositories=repositories,
        max_minutes=minutes,
        break_lock=break_lock,
        allow_deletions=approval,
        prune_untracked=prune_untracked,
        dry_run=dry_run,
    )
    started = clock.now()
    report = run_async_command(
        engine.sync(
            options,
            open_source=lambda deadline: common.open_source(token, deadline=deadline, clock=clock),
            clock=clock,
        ),
        error_prefix="Sync did not start",
    )
    try:
        seconds = (clock.now() - started).total_seconds()
        print_report(console, report, seconds=seconds, break_lock=break_lock)
    except (UnicodeEncodeError, OSError) as e:
        # The run is recorded; an output that cannot take the report (an encoding without one of
        # its characters, a closed pipe, a full disk) never changes the exit code.
        if isinstance(e, OSError):
            _discard(sys.stdout)
        _note(f"The report could not be printed: {type(e).__name__}")
    raise typer.Exit(report.exit_code)


def verify(
    repo: Annotated[
        list[str] | None,
        typer.Option(
            "--repo",
            "-r",
            metavar="OWNER/NAME",
            help="Verify only this configured repository; give it once per repository.",
        ),
    ] = None,
    exact: Annotated[
        bool,
        typer.Option(
            "--exact",
            help="Also fail on not synced, pending, halted deletion, removed since sync, and "
            "known failures no accepted_failures entry accepts.",
        ),
    ] = False,
    max_minutes: Annotated[
        list[int] | None,
        typer.Option(
            "--max-minutes",
            min=1,
            metavar="N",
            help="Issue no request after N minutes; verify then stops with a timeout.",
        ),
    ] = None,
    report: Annotated[
        list[Path] | None,
        typer.Option("--report", metavar="PATH", help="Write the JSON report to PATH."),
    ] = None,
    stored_only: Annotated[
        bool,
        typer.Option(
            "--stored-only",
            help="Check only that stored child rows equal stored totals; send no request to "
            "GitHub and need no token.",
        ),
    ] = False,
) -> None:
    """Check the database against a fresh index of GitHub, writing nothing to it (redesign plan
    5.4, version 1). With --stored-only, check the stored rows alone, without GitHub."""
    minutes = _once("--max-minutes", max_minutes)
    report_path = _once("--report", report)
    if stored_only and exact:
        raise click.UsageError(
            "--stored-only compares nothing with GitHub, so --exact does not apply"
        )
    if stored_only and minutes is not None:
        raise click.UsageError("--stored-only sends no request, so --max-minutes does not apply")
    settings = get_settings()
    file = settings.tracking_config()
    repositories = _configured(repo, file.config) if repo else None
    # Only a verify that reads GitHub needs the token.
    token = None if stored_only else common.github_token()
    clock = common.clock()
    options = VerifyOptions(
        database_url=settings.database_url,
        config=file,
        repositories=repositories,
        exact=exact,
        max_minutes=minutes,
        report=report_path,
        stored_only=stored_only,
    )
    result = run_async_command(
        verification.verify(
            options,
            open_source=_no_source if token is None else _source_with(token, clock),
            clock=clock,
        ),
        error_prefix="Verify did not start",
    )
    try:
        _print_lines(console, verify_lines(result))
    except (UnicodeEncodeError, OSError) as e:
        # As for sync: an output that cannot take the summary never changes the exit code.
        if isinstance(e, OSError):
            _discard(sys.stdout)
        _note(f"The summary could not be printed: {type(e).__name__}")
    raise typer.Exit(result.exit_code)


def _source_with(token: str, clock: Clock) -> engine.OpenSource:
    return lambda deadline: common.open_source(token, deadline=deadline, clock=clock)


def _no_source(deadline: datetime | None) -> NoReturn:
    """``verify --stored-only`` opens no source: it holds no token to open one with."""
    raise RuntimeError("verify --stored-only opens no GitHub source")


def _once[T](option: str, values: list[T] | None) -> T | None:
    """A single-valued option's value; click keeps the last of two silently (5.3 step 8)."""
    if not values:
        return None
    if len(values) > 1:
        raise click.UsageError(f"{option} is given more than once")
    return values[0]


def _configured(names: list[str], config: TrackingConfig) -> tuple[TrackedRepository, ...]:
    """The configured repositories ``--repo`` names, ignoring ASCII case, in tracking.toml order.

    GitHub names are ASCII, and ``str.lower()`` folds some other characters into ASCII letters,
    so a name with any other character is refused.
    """
    wanted: set[str] = set()
    for name in names:
        if not name.isascii():
            raise click.UsageError(f"--repo takes an ASCII owner/name, not {name!r}")
        lowered = name.lower()
        if not any(entry.full_name.lower() == lowered for entry in config.repositories):
            raise click.UsageError(f"--repo names {name!r}, which tracking.toml does not list")
        wanted.add(lowered)
    return tuple(entry for entry in config.repositories if entry.full_name.lower() in wanted)


# --------------------------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------------------------
class _ReportConsole(Console):
    """The report's console, on stdout. Rich's ``on_broken_pipe`` exits 1 when stdout is a
    closed pipe; this one raises the ``BrokenPipeError`` instead, so ``sync`` still exits with
    the run's code."""

    def on_broken_pipe(self) -> None:
        self.quiet = True
        raise BrokenPipeError(errno.EPIPE, os.strerror(errno.EPIPE))


console = _ReportConsole()


def _note(text: str) -> None:
    """``text`` on stderr, discarded when stderr cannot take it (the closed pipe stdout is on, as
    with ``2>&1 | head``)."""
    try:
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        _discard(sys.stderr)


def _discard(stream: TextIO) -> None:
    """Point ``stream``'s descriptor at /dev/null, dropping what a failed write left buffered:
    the interpreter flushes stdout and stderr again at exit, and a failure there would exit 120
    instead of the run's code. Rich's own ``on_broken_pipe`` does this for stdout."""
    with contextlib.suppress(OSError, ValueError):
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fd)
        finally:
            os.close(devnull)


def print_report(
    console: Console, report: SyncReport, *, seconds: float, break_lock: bool = False
) -> None:
    """Print the report as plain text, one line per entry: no markup, emoji, highlighting, or
    wrapping, and every character that does not print (a newline in an HTML error page, an escape
    sequence) shown as its escape, so text from GitHub can neither split an entry nor reach the
    terminal as a control."""
    _print_lines(console, report_lines(report, seconds=seconds, break_lock=break_lock))


def _print_lines(console: Console, lines: Iterable[str]) -> None:
    for line in lines:
        style = "red" if line.startswith("Error: ") else None
        console.print(
            _printable(line),
            style=style,
            markup=False,
            emoji=False,
            highlight=False,
            soft_wrap=True,
        )


def _printable(text: str) -> str:
    """``text`` with each character that does not print replaced by its escape (``\\n``)."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def report_lines(report: SyncReport, *, seconds: float, break_lock: bool = False) -> Iterator[str]:
    """The report's lines. Each repository's line names step 1's updates to it (new, renamed,
    tracked again, group, archived, default branch, labels); a dry run also lists each planned
    hydration with its reasons, each in-place update, and each delete candidate (5.3 step 8).
    Other repository fields the resolve reads are written without being listed."""
    if report.dry_run:
        yield f"Dry run: the run would exit {report.exit_code}"
    else:
        yield f"Run {report.run_id}: {report.status}, exit {report.exit_code}"
    for run_id in report.reclaimed:
        yield f"Reclaimed stale run {run_id} (marked aborted)"
    for run_id in report.broken:
        yield f"--break-lock marked run {run_id} aborted"
    if break_lock and report.run_id is not None and not report.broken:
        # 5.3: --break-lock with no blocking row proceeds and says so.
        yield "--break-lock found no blocking run"
    deletions = {d.repository_github_id: d for d in report.deletions}
    for repository in report.repositories:
        yield _repository_line(repository)
        if repository.record is None:
            continue
        github_id = repository.record.github_id
        planned = [item for item in report.planned if item.repository_github_id == github_id]
        updates = [u for u in report.in_place_updates if u.repository_github_id == github_id]
        decision = deletions.get(github_id)
        candidates = len(decision.candidates) if decision is not None else 0
        yield (
            f"  planned {len(planned)}, in-place updates {len(updates)}, "
            f"delete candidates {candidates}"
        )
        if decision is not None and decision.decision.halt_reason is not None:
            yield f"  deletions halted: {decision.decision.halt_reason}"
        if not report.dry_run:
            continue
        for item in planned:
            reasons = ", ".join(sorted(reason.value for reason in item.reasons))
            pending = " (pending)" if item.pending else ""
            yield f"  hydrate #{item.number}{pending}: {reasons}"
        for update in updates:
            yield (
                f"  update #{update.number}: is_draft {update.is_draft}, "
                f"author_association {update.author_association}"
            )
        if decision is not None:
            for candidate in decision.candidates:
                yield f"  delete #{candidate.number} (github_id {candidate.github_id})"
    for full_name in report.untracked:
        yield f"Untracked: {full_name}"
    for pruned in report.pruned:
        verb = "Would prune" if report.dry_run else "Pruned"
        yield f"{verb}: {pruned.full_name} ({pruned.items_deleted} items)"
    if report.prune_refused is not None:
        yield f"Prune refused: {report.prune_refused}"
    for failure in report.failures:
        accepted = f" (accepted: {failure.accepted.reason})" if failure.accepted is not None else ""
        yield f"Failed: {failure.repository}#{failure.number}: {failure.error}{accepted}"
    for entry in report.accepted_not_failed:
        yield (f"Accepted failure did not fail: {entry.repository}#{entry.number} ({entry.reason})")
    for message in report.refresh_failures:
        yield f"Refresh failed: {message}"
    for second in report.second_node_ids:
        yield (
            f"Account {second.github_id} reported as node {second.reported_node_id}, "
            f"stored as {second.stored_node_id}"
        )
    yield (
        f"Hydrated {report.items_hydrated} items; GraphQL points {report.graphql_points}, "
        f"REST calls {report.rest_calls}, {seconds:.0f} s"
    )
    if report.error is not None:
        yield f"Error: {report.error}"


def _repository_line(repository: RepositoryReport) -> str:
    name = repository.configured.full_name
    record, stored = repository.record, repository.stored
    if record is None:
        outcome = repository.outcome or "no outcome"
        return f"{name}: {outcome}: {repository.reason or 'not resolved'}"
    notes: list[str] = []
    if stored is None:
        notes.append("new")
    else:
        if stored.full_name != record.full_name:
            notes.append(f"renamed from {stored.full_name}")
        if not stored.is_tracked:
            notes.append("tracked again")
        if stored.repo_group != repository.configured.group:
            notes.append(f"group {stored.repo_group} -> {repository.configured.group}")
        if stored.is_archived != record.is_archived:
            notes.append("archived" if record.is_archived else "no longer archived")
        if stored.default_branch != record.default_branch:
            notes.append(f"default branch {stored.default_branch} -> {record.default_branch}")
        notes.extend(_label_changes(dict(stored.labels), record))
    if record.full_name.lower() != repository.configured.full_name.lower():
        notes.append(f"GitHub name {record.full_name}")
    shown = f" ({', '.join(notes)})" if notes else ""
    reason = f": {repository.reason}" if repository.reason else ""
    return f"{name}: {repository.outcome or 'no outcome'}{shown}{reason}"


def _label_changes(stored: dict[str, str], record: RepositoryRecord) -> Iterator[str]:
    """The labels step 1 adds, removes, and renames, by node id (D8)."""
    resolved = {label.node_id: label.name for label in record.labels}
    for name in sorted(resolved[node] for node in resolved.keys() - stored.keys()):
        yield f"label added {name}"
    for name in sorted(stored[node] for node in stored.keys() - resolved.keys()):
        yield f"label removed {name}"
    for node in sorted(stored.keys() & resolved.keys(), key=lambda node: stored[node]):
        if stored[node] != resolved[node]:
            yield f"label renamed {stored[node]} -> {resolved[node]}"


# --------------------------------------------------------------------------------------------
# Verify's summary
# --------------------------------------------------------------------------------------------
_CLASS_LABELS = {
    DifferenceClass.NOT_SYNCED: "not synced",
    DifferenceClass.KNOWN_FAILURE: "known failure",
    DifferenceClass.PENDING: "pending",
    DifferenceClass.HALTED_DELETION: "halted deletion",
    DifferenceClass.DRIFT: "drift",
    DifferenceClass.ASSOCIATION_DRIFT: "association drift",
    DifferenceClass.REMOVED_SINCE_SYNC: "removed since sync",
    DifferenceClass.UNCHECKED: "unchecked",
    DifferenceClass.ERROR: "error",
}


def verify_lines(result: Verification) -> Iterator[str]:
    """Verify's summary: its exit code and what fails it, each class's count, the child-count
    checks, one line for each repository that is not clean (its classes with their pull
    requests, or why it is not synced or unverified), each child-count mismatch, and what
    verify spent. ``--report`` holds the same as JSON. A ``--stored-only`` verify says that it
    compared nothing with GitHub in place of the classes, which it does not compute."""
    mode = " (--stored-only)" if result.stored_only else " (--exact)" if result.exact else ""
    failing = f": fails on {', '.join(result.failing)}" if result.failing else ""
    yield f"Verify{mode}: exit {result.exit_code}{failing}"
    if result.stored_only:
        yield "Stored checks only: no request was sent, and nothing was compared with GitHub"
    else:
        yield "Classes: " + ", ".join(
            f"{label} {result.count(each)}" for each, label in _CLASS_LABELS.items()
        )
    mismatches = sum(len(check.mismatches) for check in result.child_counts)
    yield f"Child counts: {len(result.child_counts)} checks, {mismatches} mismatched"
    items = {each: result.items(each) for each in _CLASS_LABELS}
    for repository in result.repositories:
        name = repository.repository
        notes: list[str] = []
        if repository.unverified is not None:
            notes.append(f"unverified: {repository.unverified}")
        for each, label in _CLASS_LABELS.items():
            numbers = items[each].get(name)
            if numbers:
                notes.append(f"{label} {' '.join(f'#{number}' for number in numbers)}")
            elif numbers is not None:
                # Not synced, with no difference: the repository itself is what is reported.
                notes.append(f"{label} (last outcome {repository.state.last_outcome or 'none'})")
        if notes:
            yield f"{name}: {'; '.join(notes)}"
    for check in result.child_counts:
        for mismatch in check.mismatches:
            item = "" if mismatch.number is None else f"#{mismatch.number}"
            yield (
                f"Child count {check.check}: {mismatch.repository}{item}: rows {mismatch.rows}, "
                f"{check.total} {mismatch.total}"
            )
    yield (
        f"GraphQL points {result.graphql_points}, REST calls {result.rest_calls}, "
        f"{result.seconds:.0f} s"
    )
    if result.report_error is not None:
        yield f"Error: the report could not be written: {result.report_error}"
    if result.reason is not None:
        yield f"Error: {result.reason}"
