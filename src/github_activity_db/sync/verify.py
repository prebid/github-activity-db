"""``ghactivity verify``, version 1: the database against a fresh index (redesign plan 5.4, D43).

``verify`` is the function the command calls. It writes nothing to the database and claims no
run. A verify that never starts raises before any request: ``HeadCheckError``, ``SyncRunning``,
a database error, or ``ReportNotWritable``. A verify that starts returns its result, whose
``exit_code`` the command exits with, and writes ``--report`` on every exit its own code handles;
an interrupt writes the report with 130 and is re-raised.

Every read of the database comes before the first request, so the stored side is never newer
than the fresh index: the lock, each repository's ``repo_sync_state`` row with its
``sync_pending`` rows, the planner's snapshot, and the child-count checks, each one statement.
GitHub's side is the engine's dry run (``plan_run``): its resolve, index, planner, and step 7
candidates, so verify compares as the sync plans.

Version 1 leaves out 5.4's timeline lookup: an ``is_draft`` or closing-link difference whose
fresh ``updatedAt`` is before the boundary is ``unchecked``.

With ``stored_only`` verify reads the lock, the repositories' names, and the child-count checks,
and stops there: it opens no source and sends no request, so it compares nothing with GitHub.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import IO, Any, Final

from sqlalchemy import ColumnElement, Select, func, null, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.orm import InstrumentedAttribute

from github_activity_db.db.models import (
    Base,
    PullRequest,
    PullRequestAssignee,
    PullRequestClosingIssue,
    PullRequestComment,
    PullRequestCommit,
    PullRequestFile,
    PullRequestLabel,
    PullRequestReview,
    PullRequestReviewRequest,
    Repository,
    RepositoryLabel,
    RepoSyncState,
    SyncPending,
    SyncRun,
)
from github_activity_db.source import (
    PULL_REQUEST_KIND,
    Clock,
    DeadlineReached,
    Failed,
    GitHubSource,
    Gone,
    IndexedPullRequest,
    PullRequestOutcome,
    RepositoryError,
    Usage,
)
from github_activity_db.source.errors import ItemRequestFailed, RequestTooHeavy, ServerError
from github_activity_db.sync.connection import LocalDatabaseError, open_reader
from github_activity_db.sync.engine import (
    EXIT_ATTENTION,
    EXIT_COMPLETE,
    EXIT_FATAL,
    EXIT_INTERRUPTED,
    OpenSource,
    PlannedRepository,
    PlannedRun,
    SyncOptions,
    plan_run,
)
from github_activity_db.sync.plan import Plan, Reason, in_place_differences
from github_activity_db.sync.runs import check_head, database_path, running_runs
from github_activity_db.sync.snapshot import Snapshot, read_snapshot
from github_activity_db.sync.writer import error_text
from github_activity_db.tracking import TrackedRepository, TrackingConfigFile

# The report's format; a change a reader must know about takes a new number. Version 2 adds
# ``mode``: in a ``stored_only`` report the classes are empty because nothing was compared with
# GitHub, which a reader of version 1 would take for a comparison that found nothing.
REPORT_VERSION: Final = 2
MODE_FULL: Final = "full"
MODE_STORED_ONLY: Final = "stored_only"

# A repository whose last sync left one of these has not been synced (5.4).
_NOT_SYNCED_OUTCOMES: Final = frozenset({"failed", "incomplete_index", "untracked"})


class DifferenceClass(StrEnum):
    """What a difference is, in 5.4's order: each difference takes the first that matches.

    ``association_drift`` is drift's own count for an ``author_association`` difference, which
    GitHub changes without moving ``updatedAt`` (D38).
    """

    NOT_SYNCED = "not_synced"
    KNOWN_FAILURE = "known_failure"
    PENDING = "pending"
    HALTED_DELETION = "halted_deletion"
    DRIFT = "drift"
    ASSOCIATION_DRIFT = "association_drift"
    REMOVED_SINCE_SYNC = "removed_since_sync"
    UNCHECKED = "unchecked"
    ERROR = "error"


# What verify could not check is a failure in both modes, never a pass (D37).
ALWAYS_FAILING: Final = frozenset({DifferenceClass.UNCHECKED, DifferenceClass.ERROR})
# --exact also fails on these, and on a known failure no accepted_failures entry accepts.
EXACT_FAILING: Final = frozenset(
    {
        DifferenceClass.NOT_SYNCED,
        DifferenceClass.PENDING,
        DifferenceClass.HALTED_DELETION,
        DifferenceClass.REMOVED_SINCE_SYNC,
    }
)
# What ``Verification.failing`` names beside the classes.
CHILD_COUNTS: Final = "child_counts"
UNVERIFIED: Final = "unverified"


class What(StrEnum):
    """What differs between the stored rows and the fresh index (5.4).

    ``missing``: in the fresh in-coverage set, not stored. ``extra``: stored, not in the fresh
    in-coverage set. The stored columns are those of a stale item. ``index_entry``: an entry
    the planner fails (a state its dates contradict, a number stored under another
    ``github_id``), so it compares nothing for a stored item.
    """

    MISSING = "missing"
    EXTRA = "extra"
    GITHUB_UPDATED_AT = "github_updated_at"
    STATE = "state"
    IS_DRAFT = "is_draft"
    AUTHOR_ASSOCIATION = "author_association"
    CLOSING_LINKS = "closing_links"
    INDEX_ENTRY = "index_entry"


# The planner's hydration conditions that are a stored value differing from the fresh index.
STALE_REASONS: Final[Mapping[Reason, What]] = {
    Reason.UPDATED_AT: What.GITHUB_UPDATED_AT,
    Reason.STATE: What.STATE,
    Reason.LINK_TOTAL: What.CLOSING_LINKS,
    Reason.LINK_NOT_STORED: What.CLOSING_LINKS,
    Reason.LINK_NOT_INDEXED: What.CLOSING_LINKS,
}
# Its other conditions: ``not stored`` is a missing item, read from the stored rows, and the
# rest re-read an item whose compared values may all be equal.
OTHER_REASONS: Final = frozenset(
    {
        Reason.NOT_STORED,
        Reason.HYDRATION_VERSION,
        Reason.UNSETTLED,
        Reason.LABEL_GONE,
        Reason.LINK_REPEATED,
        Reason.FAILED,
    }
)


class SyncRunning(Exception):
    """A sync run holds the lock, or claimed it while verify read the database (5.4, D36)."""

    def __init__(self, runs: tuple[int, ...], *, during_the_read: bool = False) -> None:
        shown = ", ".join(str(run_id) for run_id in runs)
        super().__init__(
            f"sync run {shown} started while verify read the database; run verify again"
            if during_the_read
            else f"sync run {shown} is running; verify reads a database no sync is writing"
        )
        self.runs = runs


class ReportNotWritable(Exception):
    """``--report PATH`` cannot be opened for writing, or names the database file."""

    def __init__(self, path: Path, why: str) -> None:
        super().__init__(f"cannot open the report {path} for writing: {why}")
        self.path = path


@dataclass(frozen=True, slots=True)
class VerifyOptions:
    """A verify's options (plan 5.4); ``ghactivity verify`` validates them first."""

    database_url: str
    config: TrackingConfigFile
    # --repo: the configured repositories verify covers; None covers every one.
    repositories: tuple[TrackedRepository, ...] | None = None
    exact: bool = False
    max_minutes: float | None = None
    report: Path | None = None
    # --stored-only: the child-count checks alone, with no request to GitHub.
    stored_only: bool = False

    def __post_init__(self) -> None:
        """Refuse the options a ``stored_only`` verify has no use for.

        Raises:
            ValueError: ``stored_only`` with ``exact`` or ``max_minutes``, which apply to the
                comparison with GitHub and to its requests.
        """
        if self.stored_only and self.exact:
            raise ValueError("stored_only compares nothing with GitHub, so exact does not apply")
        if self.stored_only and self.max_minutes is not None:
            raise ValueError("stored_only sends no request, so max_minutes does not apply")


@dataclass(frozen=True, slots=True)
class SyncState:
    """A stored repository's ``repo_sync_state`` row and the pull requests pending from the run
    it names: the sync verify follows. A repository without the row has every field None."""

    last_run_id: int | None
    last_outcome: str | None
    # last_index_started_at: a change at or after it is drift.
    boundary: datetime | None
    pending: frozenset[int]

    @property
    def synced(self) -> bool:
        return self.boundary is not None and self.last_outcome not in _NOT_SYNCED_OUTCOMES


_NEVER_SYNCED: Final = SyncState(None, None, None, frozenset())


@dataclass(frozen=True, slots=True)
class Difference:
    """One difference of one pull request, under its configured repository's name.

    ``accepted`` marks a known failure a ``[sync].accepted_failures`` entry accepts.
    """

    repository: str
    number: int
    what: What
    difference_class: DifferenceClass
    accepted: bool = False


@dataclass(frozen=True, slots=True)
class VerifiedRepository:
    """A repository verify covers: a configured one it attempted, or a stored untracked one,
    which it reports as not synced without a request.

    ``unverified`` says why verify could not resolve, index, or look it up; ``not_synced`` that
    the sync it follows did not sync it, whatever differences it has.
    """

    repository: str
    github_id: int | None
    state: SyncState
    not_synced: bool
    unverified: str | None = None


@dataclass(frozen=True, slots=True)
class Mismatch:
    """A stored total that differs from its stored child rows; ``number`` is None for a
    repository's own total."""

    repository: str
    number: int | None
    total: int
    rows: int


@dataclass(frozen=True, slots=True)
class ChildCount:
    """One child-count check over the stored repositories verify covers: the parent rows whose
    total it compared, the child rows it counted, and the parents whose total differs."""

    check: str
    total: str
    parents: int
    rows: int
    mismatches: tuple[Mismatch, ...]


@dataclass(frozen=True, slots=True)
class Verification:
    """What a verify that started found.

    ``complete`` is False when it stopped before its comparisons finished, and ``reason`` says
    why the exit code is 1 or 130. ``failing`` names what makes the exit code 2: classes,
    ``child_counts``, and ``unverified``. ``seconds`` runs from the start to the report's write.

    With ``stored_only`` only the child-count checks ran: there are no differences, and
    ``repositories`` holds only a ``--repo`` entry no stored repository is named like, which is
    unverified.
    """

    exit_code: int
    exact: bool
    complete: bool
    reason: str | None
    failing: tuple[str, ...]
    repositories: tuple[VerifiedRepository, ...]
    differences: tuple[Difference, ...]
    child_counts: tuple[ChildCount, ...]
    graphql_points: int
    rest_calls: int
    seconds: float
    # Why --report could not be written at exit, which turns an exit 0 or 2 into 1.
    report_error: str | None = None
    stored_only: bool = False

    def items(self, difference_class: DifferenceClass) -> dict[str, list[int]]:
        """The class's pull requests by repository, numbers ascending. A repository that is not
        synced is listed under ``not_synced`` even with no difference."""
        return _items(self.repositories, self.differences, difference_class)

    def count(self, difference_class: DifferenceClass) -> int:
        """The class's pull requests; one whose differences take two classes counts in each."""
        return sum(len(numbers) for numbers in self.items(difference_class).values())

    def unverified(self) -> list[tuple[str, str]]:
        return [(r.repository, r.unverified) for r in self.repositories if r.unverified is not None]

    def document(self) -> dict[str, Any]:
        """The report ``--report`` writes, as JSON values."""
        accepted: dict[str, set[int]] = {}
        for difference in self.differences:
            if difference.accepted:
                accepted.setdefault(difference.repository, set()).add(difference.number)
        return {
            "version": REPORT_VERSION,
            "mode": MODE_STORED_ONLY if self.stored_only else MODE_FULL,
            "exit_code": self.exit_code,
            "exact": self.exact,
            "complete": self.complete,
            "reason": self.reason,
            "failing": list(self.failing),
            "classes": {
                each.value: {"count": self.count(each), "items": self.items(each)}
                for each in DifferenceClass
            },
            "accepted_failures": {name: sorted(numbers) for name, numbers in accepted.items()},
            "repositories": [
                {
                    "repository": repository.repository,
                    "github_id": repository.github_id,
                    "last_run_id": repository.state.last_run_id,
                    "last_outcome": repository.state.last_outcome,
                    "boundary": (
                        None
                        if repository.state.boundary is None
                        else repository.state.boundary.isoformat()
                    ),
                    "classes": {
                        each.value: len(self.items(each).get(repository.repository, []))
                        for each in DifferenceClass
                    },
                }
                for repository in self.repositories
            ],
            "child_counts": {
                check.check: {
                    "total": check.total,
                    "parents": check.parents,
                    "rows": check.rows,
                    "mismatches": [
                        {
                            "repository": mismatch.repository,
                            "number": mismatch.number,
                            "total": mismatch.total,
                            "rows": mismatch.rows,
                        }
                        for mismatch in check.mismatches
                    ],
                }
                for check in self.child_counts
            },
            "unverified": [
                {"repository": name, "reason": reason} for name, reason in self.unverified()
            ],
            "graphql_points": self.graphql_points,
            "rest_calls": self.rest_calls,
            "seconds": self.seconds,
        }


def _items(
    repositories: tuple[VerifiedRepository, ...],
    differences: tuple[Difference, ...],
    difference_class: DifferenceClass,
) -> dict[str, list[int]]:
    found: dict[str, set[int]] = {}
    if difference_class is DifferenceClass.NOT_SYNCED:
        found = {r.repository: set() for r in repositories if r.not_synced}
    for difference in differences:
        if difference.difference_class is difference_class:
            found.setdefault(difference.repository, set()).add(difference.number)
    return {name: sorted(numbers) for name, numbers in found.items()}


# --------------------------------------------------------------------------------------------
# The stored side: every read of the database
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TotalCheck:
    """A stored total and the statement that reads it beside its child rows: one row for each
    parent, holding its repository's ``github_id``, its number (null for a repository), the
    total, and the count of its child rows."""

    name: str
    total: str
    statement: Select[tuple[int, int | None, int, int]]


def _child_rows(
    child: type[Base], key: InstrumentedAttribute[int], parent: InstrumentedAttribute[int]
) -> Select[tuple[int]]:
    return select(func.count()).select_from(child).where(key == parent)


def _pull_request_check(
    name: str,
    total: InstrumentedAttribute[int],
    child: type[Base],
    key: InstrumentedAttribute[int],
    *only: ColumnElement[bool],
) -> TotalCheck:
    rows = _child_rows(child, key, PullRequest.id).where(*only).scalar_subquery()
    return TotalCheck(
        name=name,
        total=f"pull_requests.{total.key}",
        statement=select(Repository.github_id, PullRequest.number, total, rows)
        .join_from(PullRequest, Repository, Repository.id == PullRequest.repository_id)
        .order_by(Repository.id, PullRequest.number),
    )


# Stored child rows must equal stored totals (5.4): each total is GitHub's ``totalCount`` of a
# connection whose every entry the writer stores, checked before the write (5.3 step 5), so
# fewer rows than the total is never legitimate. Each check is one statement.
TOTAL_CHECKS: Final = (
    _pull_request_check(
        "pr_files", PullRequest.files_total, PullRequestFile, PullRequestFile.pr_id
    ),
    _pull_request_check(
        "pr_commits", PullRequest.commits_total, PullRequestCommit, PullRequestCommit.pr_id
    ),
    _pull_request_check(
        "pr_reviews", PullRequest.reviews_total, PullRequestReview, PullRequestReview.pr_id
    ),
    _pull_request_check(
        "pr_labels", PullRequest.labels_total, PullRequestLabel, PullRequestLabel.pr_id
    ),
    _pull_request_check(
        "pr_closing_issues",
        PullRequest.closing_issues_total,
        PullRequestClosingIssue,
        PullRequestClosingIssue.pr_id,
    ),
    _pull_request_check(
        "pr_closing_issues_user_linked",
        PullRequest.user_linked_closing_issues_total,
        PullRequestClosingIssue,
        PullRequestClosingIssue.pr_id,
        PullRequestClosingIssue.user_linked.is_(True),
    ),
    _pull_request_check(
        "pr_comments", PullRequest.comments_total, PullRequestComment, PullRequestComment.pr_id
    ),
    _pull_request_check(
        "pr_review_requests",
        PullRequest.review_requests_total,
        PullRequestReviewRequest,
        PullRequestReviewRequest.pr_id,
    ),
    _pull_request_check(
        "pr_assignees",
        PullRequest.assignees_total,
        PullRequestAssignee,
        PullRequestAssignee.pr_id,
    ),
    TotalCheck(
        name="repo_labels",
        total="repositories.labels_total",
        statement=select(
            Repository.github_id,
            null(),
            Repository.labels_total,
            _child_rows(
                RepositoryLabel, RepositoryLabel.repository_id, Repository.id
            ).scalar_subquery(),
        ).order_by(Repository.id),
    ),
)


@dataclass(slots=True)
class _Counted:
    """One check's reading of one repository."""

    parents: int = 0
    rows: int = 0
    # (number, total, rows) of each parent whose total differs from its child rows.
    mismatches: list[tuple[int | None, int, int]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Named:
    """A stored repository's name and whether it is tracked."""

    full_name: str
    is_tracked: bool


@dataclass(frozen=True, slots=True)
class _Stored:
    """The database as verify read it before its first request.

    A ``stored_only`` verify reads the names and the checks; the sync states and the planner's
    snapshot are the comparison's, and it leaves them empty.
    """

    # Each stored repository's name, by its github_id.
    names: Mapping[int, _Named]
    # Each check's reading, by repository github_id, in TOTAL_CHECKS order.
    totals: tuple[Mapping[int, _Counted], ...]
    # Each stored repository's sync state, by its github_id.
    states: Mapping[int, SyncState]
    snapshot: Snapshot


async def _read_stored(database_url: str, at: datetime, *, stored_only: bool) -> _Stored:
    """Read the lock, what the mode compares, and the lock again. The full verify reads each
    repository's sync state, the planner's snapshot, which holds the names, and the child-count
    checks; a ``stored_only`` one reads the names and the checks. The reads are several
    statements, so a sync that claims between the two lock reads could show them two states,
    and verify does not start.

    Raises:
        SyncRunning: a run holds the lock by the claim's rule, or one claimed during the reads.
        LocalDatabaseError: a read failed on the database (the busy timeout included).
    """
    states: dict[int, SyncState] = {}
    snapshot = Snapshot(repositories=())
    try:
        async with open_reader(database_url) as connection:
            newest = await _read_lock(connection, at)
            if stored_only:
                names = await _read_names(connection)
            else:
                states = await _read_states(connection)
                snapshot = await read_snapshot(connection)
                names = {
                    stored.github_id: _Named(stored.full_name, stored.is_tracked)
                    for stored in snapshot.repositories
                }
            totals = tuple([await _read_total(connection, check) for check in TOTAL_CHECKS])
            later = await _read_lock(connection, at)
    except DBAPIError as error:
        raise LocalDatabaseError(f"{type(error.orig).__name__}: {error.orig}") from error
    if later != newest:
        raise SyncRunning((later,), during_the_read=True)
    return _Stored(names=names, totals=totals, states=states, snapshot=snapshot)


async def _read_names(connection: AsyncConnection) -> dict[int, _Named]:
    """Each stored repository's name and tracking, in one statement: what a ``stored_only``
    verify needs of the repositories, to name a mismatch and to find the rows ``--repo`` names."""
    rows = (
        await connection.execute(
            select(Repository.github_id, Repository.full_name, Repository.is_tracked).order_by(
                Repository.id
            )
        )
    ).all()
    return {row.github_id: _Named(row.full_name, row.is_tracked) for row in rows}


async def _read_lock(connection: AsyncConnection, at: datetime) -> int:
    """Refuse while a run holds the lock, by the claim's rule; return the newest run's id (0
    when there is none), which a claim after this read raises."""
    running = await running_runs(connection, at)
    if running.blocking:
        raise SyncRunning(running.blocking)
    return (await connection.execute(select(func.max(SyncRun.id)))).scalar_one() or 0


async def _read_states(connection: AsyncConnection) -> dict[int, SyncState]:
    """Each repository's ``repo_sync_state`` row with its ``sync_pending`` rows, in one
    statement, so the pending rows are those of the run the state names."""
    rows = (
        await connection.execute(
            select(
                Repository.github_id,
                RepoSyncState.last_run_id,
                RepoSyncState.last_outcome,
                RepoSyncState.last_index_started_at,
                SyncPending.item_kind,
                SyncPending.number,
                SyncPending.run_id,
            )
            .select_from(Repository)
            .outerjoin(RepoSyncState, RepoSyncState.repository_id == Repository.id)
            .outerjoin(SyncPending, SyncPending.repository_id == Repository.id)
            .order_by(Repository.id, SyncPending.number)
        )
    ).all()
    states: dict[int, SyncState] = {}
    for row in rows:
        state = states.get(row.github_id) or SyncState(
            last_run_id=row.last_run_id,
            last_outcome=row.last_outcome,
            boundary=row.last_index_started_at,
            pending=frozenset(),
        )
        # Pending: a sync_pending row from that run (5.4).
        if row.item_kind == PULL_REQUEST_KIND and row.run_id == row.last_run_id:
            state = replace(state, pending=state.pending | {row.number})
        states[row.github_id] = state
    return states


async def _read_total(connection: AsyncConnection, check: TotalCheck) -> dict[int, _Counted]:
    counted: dict[int, _Counted] = {}
    for github_id, number, total, rows in (await connection.execute(check.statement)).all():
        reading = counted.setdefault(github_id, _Counted())
        reading.parents += 1
        reading.rows += rows
        if total != rows:
            reading.mismatches.append((number, total, rows))
    return counted


# --------------------------------------------------------------------------------------------
# The comparison
# --------------------------------------------------------------------------------------------
@dataclass(slots=True)
class _Found:
    """A difference and its class; None until the lookup by number answers."""

    number: int
    what: What
    difference_class: DifferenceClass | None
    accepted: bool = False


@dataclass(slots=True)
class _Attempt:
    """A configured repository verify attempts, and what it found."""

    planned: PlannedRepository
    state: SyncState
    found: list[_Found] = field(default_factory=list)
    # Why verify could not resolve, index, or look it up.
    unverified: str | None = None

    @property
    def github_id(self) -> int | None:
        if self.planned.record is not None:
            return self.planned.record.github_id
        return self.planned.stored.github_id if self.planned.stored is not None else None


def first_class(
    what: What,
    entry: IndexedPullRequest | None,
    state: SyncState,
    *,
    failed: bool,
    pending: bool,
) -> DifferenceClass | None:
    """The first class of 5.4's order that a difference takes without a request.

    ``entry`` is the pull request in the fresh index, None for a stored item it no longer
    lists; ``failed`` and ``pending`` say whether the item has a ``sync_failures`` row and a
    ``sync_pending`` row from the run the state names. None: a stored item the index no longer
    lists, which the lookup by number classes.
    """
    if not state.synced:
        return DifferenceClass.NOT_SYNCED
    if failed:
        return DifferenceClass.KNOWN_FAILURE
    if pending:
        return DifferenceClass.PENDING
    if what is What.EXTRA and state.last_outcome == "halted":
        return DifferenceClass.HALTED_DELETION
    if what is What.AUTHOR_ASSOCIATION:
        return DifferenceClass.ASSOCIATION_DRIFT
    boundary = state.boundary
    assert boundary is not None  # a synced repository has one
    if entry is not None and (entry.created_at >= boundary or entry.updated_at >= boundary):
        return DifferenceClass.DRIFT
    if what is What.EXTRA and entry is None:
        return None
    if what in (What.IS_DRAFT, What.CLOSING_LINKS):
        # 5.4 looks the matching timeline event up; version 1 does not (D43).
        return DifferenceClass.UNCHECKED
    return DifferenceClass.ERROR


def lookup_class(outcome: PullRequestOutcome) -> DifferenceClass:
    """The class of a stored item the fresh index no longer lists, from its lookup by number
    (5.4): gone is removed since sync; a hydrated pull request is an error, since the index
    omitted a live one; a request GitHub did not answer leaves it unchecked; and any other
    answer is one verify cannot accept."""
    if isinstance(outcome, Gone):
        return DifferenceClass.REMOVED_SINCE_SYNC
    if (
        isinstance(outcome, Failed)
        and isinstance(outcome.error, ItemRequestFailed)
        and isinstance(outcome.error.cause, ServerError | RequestTooHeavy)
    ):
        return DifferenceClass.UNCHECKED
    return DifferenceClass.ERROR


class _Verify:
    """One verify, from its stored reads to its result."""

    def __init__(
        self, options: VerifyOptions, stored: _Stored, clock: Clock, started: datetime
    ) -> None:
        self.options = options
        self.config = options.config.config
        self.stored = stored
        self.clock = clock
        self.started = started
        self.usage = Usage()
        self.planned: PlannedRun | None = None
        self.attempts: list[_Attempt] = []
        self.timed_out = False
        # A fatal error's class and message.
        self.fatal: str | None = None

    async def compare(self, source: GitHubSource, deadline: datetime | None) -> None:
        """Read GitHub's side as a dry run does, class every difference, and look up by number
        the stored items the fresh index no longer lists."""
        self.usage = source.usage
        planned = await plan_run(
            SyncOptions(
                database_url=self.options.database_url,
                config=self.options.config,
                # A dry run claims no run, so it records neither.
                trigger="manual",
                code_version="",
                repositories=self.options.repositories,
                max_minutes=self.options.max_minutes,
                dry_run=True,
            ),
            source,
            clock=self.clock,
            deadline=deadline,
            snapshot=self.stored.snapshot,
        )
        self.planned = planned
        self.timed_out = planned.deadline_reached
        for repository in planned.repositories:
            stored = repository.stored
            attempt = _Attempt(
                planned=repository,
                state=(
                    self.stored.states.get(stored.github_id, _NEVER_SYNCED)
                    if stored is not None
                    else _NEVER_SYNCED
                ),
                unverified=None if repository.index is not None else repository.reason,
            )
            self.attempts.append(attempt)
            self._differences(attempt, planned.plan)
        for attempt in self.attempts:
            if self.timed_out:
                break
            await self._look_up(source, attempt)

    def _differences(self, attempt: _Attempt, plan: Plan) -> None:
        """Every difference of a completely indexed repository (5.4): by ``github_id``, the
        fresh in-coverage set against the stored rows, and for items in both the planner's
        value conditions and the columns it updates in place."""
        repository = attempt.planned
        record, index, stored = repository.record, repository.index, repository.stored
        if record is None or index is None:
            return
        coverage = plan.coverage_of(record.github_id, PULL_REQUEST_KIND)
        deletions = repository.deletions
        assert coverage is not None and deletions is not None  # the index completed
        rows = {row.github_id: row for row in stored.pull_requests} if stored is not None else {}
        failures = stored.failures if stored is not None else frozenset()
        reasons = {
            item.number: item.reasons
            for item in plan.queue
            if item.repository_github_id == record.github_id
        }
        failed_entries = {
            failure.number
            for failure in plan.failures
            if failure.repository_github_id == record.github_id
        }
        entries = {entry.github_id: entry for entry in index.entries}

        def add(number: int, what: What, entry: IndexedPullRequest | None) -> None:
            failed = (PULL_REQUEST_KIND, number) in failures
            difference_class = first_class(
                what, entry, attempt.state, failed=failed, pending=number in attempt.state.pending
            )
            attempt.found.append(
                _Found(
                    number=number,
                    what=what,
                    difference_class=difference_class,
                    accepted=difference_class is DifferenceClass.KNOWN_FAILURE
                    and self.config.accepted_failure(repository.configured, number) is not None,
                )
            )

        for entry in index.entries:
            if entry.github_id not in coverage.github_ids:
                continue
            row = rows.get(entry.github_id)
            if row is None:
                add(entry.number, What.MISSING, entry)
                continue
            differing = {
                STALE_REASONS[reason]
                for reason in reasons.get(entry.number, frozenset())
                if reason in STALE_REASONS
            }
            differing.update(What(column) for column in in_place_differences(entry, row))
            if entry.number in failed_entries:
                differing.add(What.INDEX_ENTRY)
            for what in sorted(differing):
                add(entry.number, what, entry)
        for candidate in deletions.candidates:
            add(candidate.number, What.EXTRA, entries.get(candidate.github_id))

    async def _look_up(self, source: GitHubSource, attempt: _Attempt) -> None:
        """The lookup by number of the stored items the fresh index no longer lists: a hydration
        batch (5.4). A repository error makes the repository unverified, and the deadline ends
        verify; either leaves the items no lookup answered unchecked."""
        numbers = sorted(
            {found.number for found in attempt.found if found.difference_class is None}
        )
        record = attempt.planned.record
        if not numbers or record is None:
            return
        answers: dict[int, DifferenceClass] = {}
        try:
            async for outcomes in source.hydrate_pull_requests(record, numbers):
                for outcome in outcomes:
                    answers[outcome.number] = lookup_class(outcome)
        except DeadlineReached:
            self.timed_out = True
        except RepositoryError as error:
            attempt.unverified = error_text(error)
        for found in attempt.found:
            if found.difference_class is None and found.number in answers:
                found.difference_class = answers[found.number]

    # ----------------------------------------------------------------------------------------
    # The result
    # ----------------------------------------------------------------------------------------
    def result(self, *, interrupted: bool = False) -> Verification:
        """What verify found so far; a stored item no lookup answered is unchecked."""
        repositories = [
            VerifiedRepository(
                repository=attempt.planned.configured.full_name,
                github_id=attempt.github_id,
                state=attempt.state,
                not_synced=attempt.unverified is None and not attempt.state.synced,
                unverified=attempt.unverified,
            )
            for attempt in self.attempts
        ]
        # A stored untracked repository is not synced, without a request (5.4).
        repositories.extend(
            VerifiedRepository(
                repository=stored.full_name,
                github_id=stored.github_id,
                state=self.stored.states.get(stored.github_id, _NEVER_SYNCED),
                not_synced=True,
            )
            for stored in (self.planned.untracked if self.planned is not None else ())
        )
        differences = tuple(
            Difference(
                repository=attempt.planned.configured.full_name,
                number=found.number,
                what=found.what,
                difference_class=found.difference_class or DifferenceClass.UNCHECKED,
                accepted=found.accepted,
            )
            for attempt in self.attempts
            for found in attempt.found
        )
        child_counts = _child_counts(self.stored, self._covered())
        verified = tuple(repositories)
        failing = _failing(self.options.exact, verified, differences, child_counts)
        complete = not (interrupted or self.fatal is not None or self.timed_out)
        reason: str | None = None
        if interrupted:
            exit_code, reason = EXIT_INTERRUPTED, "interrupted"
        elif self.fatal is not None:
            exit_code, reason = EXIT_FATAL, self.fatal
        elif self.timed_out:
            exit_code, reason = EXIT_FATAL, "timeout: the --max-minutes deadline was reached"
        elif all(attempt.unverified is not None for attempt in self.attempts):
            exit_code, reason = EXIT_FATAL, "every repository verify attempted is unverified"
        else:
            exit_code = EXIT_ATTENTION if failing else EXIT_COMPLETE
        return Verification(
            exit_code=exit_code,
            exact=self.options.exact,
            complete=complete,
            reason=reason,
            failing=failing,
            repositories=verified,
            differences=differences,
            child_counts=child_counts,
            graphql_points=self.usage.graphql_points,
            rest_calls=self.usage.rest_calls,
            seconds=(self.clock.now() - self.started).total_seconds(),
        )

    def _covered(self) -> set[int] | None:
        """The stored repositories the child-count checks cover: every one (None), or under
        ``--repo`` those its entries resolved to or are named like."""
        if self.options.repositories is None:
            return None
        return {attempt.github_id for attempt in self.attempts if attempt.github_id is not None}


def _child_counts(stored: _Stored, covered: set[int] | None) -> tuple[ChildCount, ...]:
    """Each check over the stored repositories ``covered`` holds, by ``github_id``; None covers
    every stored repository."""
    result: list[ChildCount] = []
    for check, counted in zip(TOTAL_CHECKS, stored.totals, strict=True):
        readings = [
            (stored.names[github_id].full_name, reading)
            for github_id, reading in counted.items()
            if covered is None or github_id in covered
        ]
        result.append(
            ChildCount(
                check=check.name,
                total=check.total,
                parents=sum(reading.parents for _, reading in readings),
                rows=sum(reading.rows for _, reading in readings),
                mismatches=tuple(
                    Mismatch(repository=name, number=number, total=total, rows=rows)
                    for name, reading in readings
                    for number, total, rows in reading.mismatches
                ),
            )
        )
    return tuple(result)


# A --repo entry a stored_only verify finds no rows for: it resolves nothing, so it knows a
# repository only by the name it is stored under.
NOT_STORED_UNDER_THIS_NAME: Final = (
    "no tracked stored repository has this name, and --stored-only resolves none"
)


def _stored_only(
    options: VerifyOptions, stored: _Stored, clock: Clock, started: datetime
) -> Verification:
    """The result of a ``stored_only`` verify: the child-count checks over every stored
    repository, or under ``--repo`` over the tracked stored repository each entry names,
    ignoring case, as step 1 pairs an entry with its stored row before it resolves (5.3). An
    entry that names none is unverified: its rows, if a rename stored them under another name,
    were not checked."""
    covered: set[int] | None = None
    unverified: list[VerifiedRepository] = []
    if options.repositories is not None:
        tracked = {
            named.full_name.lower(): github_id
            for github_id, named in stored.names.items()
            if named.is_tracked
        }
        covered = set()
        for entry in options.repositories:
            github_id = tracked.get(entry.full_name.lower())
            if github_id is not None:
                covered.add(github_id)
            else:
                unverified.append(
                    VerifiedRepository(
                        repository=entry.full_name,
                        github_id=None,
                        state=_NEVER_SYNCED,
                        not_synced=False,
                        unverified=NOT_STORED_UNDER_THIS_NAME,
                    )
                )
    repositories = tuple(unverified)
    child_counts = _child_counts(stored, covered)
    failing = _failing(False, repositories, (), child_counts)
    return Verification(
        exit_code=EXIT_ATTENTION if failing else EXIT_COMPLETE,
        exact=False,
        complete=True,
        reason=None,
        failing=failing,
        repositories=repositories,
        differences=(),
        child_counts=child_counts,
        graphql_points=0,
        rest_calls=0,
        seconds=(clock.now() - started).total_seconds(),
        stored_only=True,
    )


def _failing(
    exact: bool,
    repositories: tuple[VerifiedRepository, ...],
    differences: tuple[Difference, ...],
    child_counts: tuple[ChildCount, ...],
) -> tuple[str, ...]:
    """What fails verify: an error, an unchecked item, a child-count mismatch (an error), and an
    unverified repository in both modes; under ``--exact`` also not synced, pending, halted
    deletion, removed since sync, and a known failure no entry accepts. Drift never fails."""
    failing: list[str] = []
    for each in DifferenceClass:
        if not _items(repositories, differences, each):
            continue
        unaccepted = each is DifferenceClass.KNOWN_FAILURE and any(
            difference.difference_class is each and not difference.accepted
            for difference in differences
        )
        if each in ALWAYS_FAILING or (exact and (each in EXACT_FAILING or unaccepted)):
            failing.append(each.value)
    if any(check.mismatches for check in child_counts):
        failing.append(CHILD_COUNTS)
    if any(repository.unverified is not None for repository in repositories):
        failing.append(UNVERIFIED)
    return tuple(failing)


# --------------------------------------------------------------------------------------------
# The report file
# --------------------------------------------------------------------------------------------
def _open_report(path: Path | None, database: Path) -> IO[str] | None:
    """Open the report for writing, which empties a file the path names; verify writes nothing
    to the database, so a path that names the database file is refused first."""
    if path is None:
        return None
    try:
        if path.exists() and path.samefile(database):
            raise ReportNotWritable(path, "it is the database file")
        return path.open("w", encoding="utf-8")
    except OSError as error:
        raise ReportNotWritable(path, error.strerror or str(error)) from error


def _write_report(file: IO[str], result: Verification) -> None:
    with file:
        json.dump(result.document(), file, indent=2, allow_nan=False)
        file.write("\n")


def _finish(file: IO[str] | None, result: Verification) -> Verification:
    """Write the report; one that cannot be written turns an exit 0 or 2 into 1, because a
    later step reads it (5.4, D36)."""
    if file is None:
        return result
    try:
        _write_report(file, result)
    except (OSError, ValueError) as error:
        return replace(
            result,
            exit_code=(
                EXIT_FATAL
                if result.exit_code in (EXIT_COMPLETE, EXIT_ATTENTION)
                else result.exit_code
            ),
            report_error=f"{type(error).__name__}: {error}",
        )
    return result


async def verify(options: VerifyOptions, *, open_source: OpenSource, clock: Clock) -> Verification:
    """Verify the database against GitHub (plan 5.4, version 1), writing nothing to it. With
    ``options.stored_only`` it runs the child-count checks alone: ``open_source`` is not called.

    Raises:
        HeadCheckError: the database file is missing or not at head.
        SyncRunning: a sync run holds the lock.
        LocalDatabaseError: a read failed before the first request (the busy timeout included).
        ReportNotWritable: ``options.report`` cannot be opened or names the database file;
            the open comes last before the first request, and until it the path is left as it
            was.
        KeyboardInterrupt, asyncio.CancelledError: re-raised after the report is written.
    """
    await check_head(options.database_url)
    started = clock.now()
    deadline = (
        None if options.max_minutes is None else started + timedelta(minutes=options.max_minutes)
    )
    stored = await _read_stored(options.database_url, started, stored_only=options.stored_only)
    file = _open_report(options.report, database_path(options.database_url))
    if options.stored_only:
        try:
            checked = _stored_only(options, stored, clock, started)
        except BaseException:
            if file is not None:
                file.close()
            raise
        return _finish(file, checked)
    run = _Verify(options, stored, clock, started)
    try:
        try:
            async with open_source(deadline) as source:
                await run.compare(source, deadline)
        except Exception as error:
            run.fatal = error_text(error)
        result = run.result()
    except (KeyboardInterrupt, asyncio.CancelledError):
        # The interrupt exits 130 whether or not the report can be written.
        if file is not None:
            with contextlib.suppress(Exception):
                _write_report(file, run.result(interrupted=True))
        raise
    except BaseException:
        if file is not None:
            file.close()
        raise
    return _finish(file, result)
