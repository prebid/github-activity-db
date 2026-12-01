"""``verify`` over the scenario model and a migrated database (redesign plan 5.4, version 1, D43).

Each case builds what GitHub holds through the model, syncs with the engine, changes GitHub or
the stored rows, and checks verify's classes, exit code, and requests. ``verify`` here fails a
case whose database file changed, so every case also shows that verify writes nothing; with
``stored_only`` it gives verify a source that fails the case when it is opened, and fails a case
that sent a request.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from github_activity_db.db.models import Base
from github_activity_db.db.schema import HEAD_REVISION
from github_activity_db.source.errors import (
    AliasError,
    ItemRequestFailed,
    RequestTooHeavy,
    ServerError,
    UnattributedErrors,
)
from github_activity_db.source.limits import INDEX_BOUNDARY_MARGIN
from github_activity_db.source.records import Failed, Gone, Hydrated, PullRequestOutcome
from github_activity_db.sync import verify as verification
from github_activity_db.sync.connection import LocalDatabaseError
from github_activity_db.sync.plan import Reason
from github_activity_db.sync.runs import HeadCheckError
from github_activity_db.sync.verify import (
    OTHER_REASONS,
    STALE_REASONS,
    TOTAL_CHECKS,
    ChildCount,
    DifferenceClass,
    Mismatch,
    ReportNotWritable,
    SyncRunning,
    SyncState,
    Verification,
    VerifiedRepository,
    VerifyOptions,
    What,
    first_class,
    lookup_class,
)
from tests.source.replay import synthetic
from tests.source.scenario import Repository, Scenario
from tests.support import listening
from tests.sync.engine_support import World, ended, project
from tests.sync.records import pull_request, ts
from tests.sync.support import entry

JS = "prebid/Prebid.js"
SECOND = timedelta(seconds=1)


@pytest.fixture
def world(scenario: Scenario, migrated_database: Path) -> Iterator[World]:
    yield World(scenario, migrated_database)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def options(world: World, **given: Any) -> VerifyOptions:
    return VerifyOptions(database_url=world.url, config=world.config(), **given)


def no_source(deadline: datetime | None = None) -> Any:
    """The source of a verify that must open none."""
    pytest.fail("a stored-only verify opened a source")


def source_of(world: World, given: dict[str, Any]) -> Any:
    return no_source if given.get("stored_only") else world.scenario.source


async def verify(world: World, **given: Any) -> Verification:
    """Run verify over the world; the database file's bytes are the same afterwards. A
    ``stored_only`` verify gets a source that fails the case if it is opened, and has sent no
    request afterwards."""
    before = (digest(world.database), requests(world))
    try:
        return await verification.verify(
            options(world, **given), open_source=source_of(world, given), clock=world.scenario.clock
        )
    finally:
        assert digest(world.database) == before[0]
        if given.get("stored_only"):
            assert requests(world) == before[1]


@pytest.fixture(params=[False, True], ids=["full", "stored only"])
def stored_only(request: pytest.FixtureRequest) -> bool:
    """Both modes, for what they share: every read of the database and the report file."""
    return bool(request.param)


def found(result: Verification) -> dict[str, dict[str, list[int]]]:
    """Each class that occurred, with its pull requests by repository."""
    return {each.value: result.items(each) for each in DifferenceClass if result.items(each) != {}}


def differences(result: Verification) -> list[tuple[int, str, str]]:
    return [
        (difference.number, difference.what.value, difference.difference_class.value)
        for difference in result.differences
    ]


def sent(world: World, since: int = 0) -> list[str]:
    """The operations of the requests sent after the first ``since``."""
    return [seen.operation for seen in world.scenario.replay.seen[since:]]


def requests(world: World) -> int:
    return len(world.scenario.replay.seen)


def boundary(world: World) -> datetime:
    """The boundary of a sync that just ran: the index's ``Date`` less the margin."""
    return world.scenario.clock.now() - INDEX_BOUNDARY_MARGIN


def held(world: World, name: str) -> Repository:
    """The model's repository ``prebid/<name>``."""
    repository = world.scenario.repository("prebid", name)
    assert repository is not None
    return repository


def is_index(seen: Any) -> bool:
    return bool(seen.operation == "PullRequestIndex")


def is_batch(seen: Any) -> bool:
    return bool(seen.operation == "PullRequestBatch")


def alias_error(body: dict[str, Any]) -> None:
    """The first pull request of a batch answers an error of its own."""
    body["data"]["repository"]["p0"] = None
    body["errors"] = [
        {
            "type": "FORBIDDEN",
            "message": "Resource not accessible by integration",
            "path": ["repository", "p0"],
        }
    ]


def miscounted(body: dict[str, Any]) -> None:
    body["data"]["repository"]["pullRequests"]["totalCount"] += 1


def accept(world: World, *entries: tuple[str, int]) -> None:
    world.sync_settings["accepted_failures"] = [
        {"repository": repository, "number": number, "reason": f"known #{number}"}
        for repository, number in entries
    ]


# --------------------------------------------------------------------------------------------
# A database its sync just wrote
# --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("exact", [False, True])
async def test_a_database_its_sync_just_wrote_verifies_clean(world: World, exact: bool) -> None:
    repository, _ = project(world, pulls=2)
    report = await world.sync()
    before = requests(world)

    result = await verify(world, exact=exact)

    assert (result.exit_code, result.exact, result.complete, result.reason) == (
        0,
        exact,
        True,
        None,
    )
    assert (result.failing, result.differences, found(result)) == ((), (), {})
    assert result.repositories == (
        VerifiedRepository(
            repository=JS,
            github_id=repository.data["databaseId"],
            state=SyncState(
                last_run_id=report.run_id,
                last_outcome="complete",
                boundary=boundary(world),
                pending=frozenset(),
            ),
            not_synced=False,
        ),
    )
    assert result.unverified() == []
    # The resolve and one index page, at the replay's cost of 1 each; no lookup.
    assert sent(world, before) == ["Resolve", "PullRequestIndex"]
    assert (result.graphql_points, result.rest_calls, result.seconds) == (2, 0, 0.0)


async def test_verify_writes_nothing_and_claims_no_run(world: World, tmp_path: Path) -> None:
    """Over differences of several classes and a lookup by number: the database file's bytes
    and its rows are what they were, no run is claimed, and no file appears beside it."""
    scenario = world.scenario
    repository, author = project(world, pulls=4)
    await world.sync()
    repository.pulls[1].touch()
    repository.pulls[2].set(authorAssociation="MEMBER")
    repository.pulls[3].gone = True
    scenario.open_pull_request(repository, author)
    tables = [
        row["name"]
        for row in world.rows("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    ]
    rows = {table: world.rows(f"SELECT * FROM {table}") for table in tables}
    before = (digest(world.database), sorted(path.name for path in tmp_path.iterdir()))

    result = await verify(world, exact=True)

    assert found(result) == {
        "drift": {JS: [1, 5]},
        "association_drift": {JS: [2]},
        "removed_since_sync": {JS: [3]},
    }
    assert (digest(world.database), sorted(path.name for path in tmp_path.iterdir())) == before
    assert {table: world.rows(f"SELECT * FROM {table}") for table in tables} == rows
    # Every table of the models and alembic's own, with the four pull requests and the one run.
    assert set(tables) == {*Base.metadata.tables, "alembic_version"}
    assert (len(rows["pull_requests"]), len(rows["sync_runs"])) == (4, 1)


async def unsettled(world: World) -> None:
    project(world)
    await world.sync(settle=False)


async def older_hydration_version(world: World) -> None:
    project(world)
    await world.sync()
    world.execute("UPDATE pull_requests SET hydration_version = 1")


async def label_gone(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world)
    label = scenario.add_label(repository, "bug")
    repository.pulls[1].add("labels", label)
    await world.sync()
    scenario.rename_label(repository, label["id"], "defect")


async def failure_row(world: World) -> None:
    project(world)
    await world.sync()
    world.execute(
        "INSERT INTO sync_failures (repository_id, item_kind, number, attempts, last_error, "
        "first_failed_at, last_failed_at, last_run_id) SELECT id, 'pull_request', 1, 1, "
        "'ItemError: #1', '2026-10-17 12:00:00', '2026-10-17 12:00:00', 1 FROM repositories"
    )


async def link_listed_twice(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world)
    issues = scenario.add_repository("prebid", "issues")
    repository.pulls[1].link(5, issues)
    repository.pulls[1].link(6, issues)
    await world.sync()

    def listed_twice(body: dict[str, Any]) -> None:
        links = body["data"]["repository"]["pullRequests"]["nodes"][0]["closingIssuesReferences"]
        links["nodes"][1] = dict(links["nodes"][0])

    # The dry run's index and verify's.
    scenario.replay.modify(listed_twice, when=is_index, times=2)


@pytest.mark.parametrize(
    ("condition", "reason"),
    [
        (unsettled, Reason.UNSETTLED),
        (older_hydration_version, Reason.HYDRATION_VERSION),
        (label_gone, Reason.LABEL_GONE),
        (failure_row, Reason.FAILED),
        (link_listed_twice, Reason.LINK_REPEATED),
    ],
)
async def test_a_condition_that_only_re_reads_an_item_is_not_a_difference(
    world: World, condition: Callable[[World], Any], reason: Reason
) -> None:
    """The sync plans the item for this reason alone, as its dry run shows, and no compared
    value differs, so verify reports nothing, under --exact too."""
    await condition(world)

    dry = await world.sync(dry_run=True, settle=False)
    result = await verify(world, exact=True)

    assert [(item.number, item.reasons) for item in dry.planned] == [(1, frozenset({reason}))]
    assert (result.exit_code, result.failing, result.differences) == (0, (), ())


def test_every_planner_reason_is_a_stale_value_or_named_as_none() -> None:
    """A reason the planner gains is in neither set until verify says what it is."""
    assert set(STALE_REASONS) | OTHER_REASONS == set(Reason)
    assert set(STALE_REASONS) & OTHER_REASONS == set()
    assert (len(STALE_REASONS), len(OTHER_REASONS), len(Reason)) == (5, 6, 11)


# --------------------------------------------------------------------------------------------
# Drift and error: on each side of the boundary
# --------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("seconds", "expected", "code", "failing"),
    [(0, "drift", 0, ()), (-1, "error", 2, ("error",))],
    ids=["at the boundary", "a second before it"],
)
async def test_a_stale_item_is_drift_from_the_boundary_on_and_an_error_before_it(
    world: World, seconds: int, expected: str, code: int, failing: tuple[str, ...]
) -> None:
    repository, _ = project(world, pulls=2)
    await world.sync()
    repository.pulls[2].touch(at=boundary(world) + seconds * SECOND)

    default = await verify(world)
    exact = await verify(world, exact=True)

    assert differences(default) == [(2, "github_updated_at", expected)]
    assert found(default) == {expected: {JS: [2]}}
    assert default.count(DifferenceClass(expected)) == 1
    assert (default.exit_code, default.failing) == (code, failing)
    # Drift never fails; an error fails both modes.
    assert (exact.exit_code, exact.failing, found(exact)) == (code, failing, found(default))


async def opened_since(world: World, repository: Repository, author: str) -> None:
    world.scenario.open_pull_request(repository, author)


async def row_deleted(world: World, repository: Repository, author: str) -> None:
    world.execute("DELETE FROM pull_requests WHERE number = 3")


@pytest.mark.parametrize(
    ("change", "expected", "code"),
    [(opened_since, "drift", 0), (row_deleted, "error", 2)],
    ids=["opened since the sync", "listed by the sync's index"],
)
async def test_a_missing_item_is_drift_when_created_since_and_an_error_otherwise(
    world: World, change: Callable[..., Any], expected: str, code: int
) -> None:
    repository, author = project(world, pulls=3)
    await world.sync()
    await change(world, repository, author)
    number = 4 if expected == "drift" else 3

    result = await verify(world)

    assert differences(result) == [(number, "missing", expected)]
    assert (result.exit_code, found(result)) == (code, {expected: {JS: [number]}})


@pytest.mark.parametrize(
    ("seconds", "expected", "code"), [(0, "drift", 0), (-1, "error", 2)], ids=["since", "before"]
)
async def test_a_state_difference_takes_its_class_from_the_fresh_dates(
    world: World, seconds: int, expected: str, code: int
) -> None:
    repository, _ = project(world)
    await world.sync()
    repository.pulls[1].close(at=boundary(world) + seconds * SECOND)

    result = await verify(world)

    # Two differences of one pull request in one class count once.
    assert differences(result) == [(1, "github_updated_at", expected), (1, "state", expected)]
    assert (result.exit_code, found(result)) == (code, {expected: {JS: [1]}})
    assert result.count(DifferenceClass(expected)) == 1


async def test_an_author_association_difference_is_drift_with_its_own_count(
    world: World,
) -> None:
    repository, _ = project(world, pulls=3)
    await world.sync()
    # #1 changes its association alone, which moves no updatedAt; #2 also changes otherwise.
    repository.pulls[1].set(authorAssociation="MEMBER")
    repository.pulls[2].set(authorAssociation="MEMBER")
    repository.pulls[2].touch()

    default = await verify(world)
    exact = await verify(world, exact=True)

    assert differences(default) == [
        (1, "author_association", "association_drift"),
        (2, "author_association", "association_drift"),
        (2, "github_updated_at", "drift"),
    ]
    # #2 counts in both classes.
    assert found(default) == {"drift": {JS: [2]}, "association_drift": {JS: [1, 2]}}
    assert (default.exit_code, exact.exit_code, exact.failing) == (0, 0, ())


# --------------------------------------------------------------------------------------------
# Unchecked: what the timeline lookup would class (not built in version 1)
# --------------------------------------------------------------------------------------------
async def marked_ready(world: World, repository: Repository) -> str:
    repository.pulls[1].set(isDraft=False)
    return "is_draft"


async def linked(world: World, repository: Repository) -> str:
    repository.pulls[1].link(5, world.scenario.add_repository("prebid", "issues"))
    return "closing_links"


async def unlinked(world: World, repository: Repository) -> str:
    repository.pulls[1].unlink(7, held(world, "linked"))
    return "closing_links"


@pytest.mark.parametrize("change", [marked_ready, linked, unlinked])
@pytest.mark.parametrize("moved", [False, True], ids=["updatedAt unmoved", "updatedAt moved"])
async def test_a_draft_or_link_difference_is_unchecked_unless_updated_at_moved(
    world: World, change: Callable[..., Any], moved: bool
) -> None:
    """A closing link changes without moving ``updatedAt`` (D23), and marking a draft ready is
    not proven to move it (5.3 step 3); 5.4 classes such a difference by its timeline event,
    which version 1 does not read."""
    scenario = world.scenario
    repository, _ = project(world)
    repository.pulls[1].set(isDraft=True)
    repository.pulls[1].link(7, scenario.add_repository("prebid", "linked"))
    await world.sync()
    what = await change(world, repository)
    if moved:
        repository.pulls[1].touch()

    default = await verify(world)
    exact = await verify(world, exact=True)

    if moved:
        assert differences(default) == sorted(
            [(1, "github_updated_at", "drift"), (1, what, "drift")]
        )
        assert (default.exit_code, default.failing, exact.exit_code) == (0, (), 0)
    else:
        assert differences(default) == [(1, what, "unchecked")]
        assert found(default) == {"unchecked": {JS: [1]}}
        # What verify could not check fails both modes (D37).
        assert (default.exit_code, default.failing) == (2, ("unchecked",))
        assert (exact.exit_code, exact.failing) == (2, ("unchecked",))


# --------------------------------------------------------------------------------------------
# Not synced
# --------------------------------------------------------------------------------------------
async def test_a_repository_never_synced_is_not_synced(world: World) -> None:
    repository, _ = project(world, pulls=2)

    default = await verify(world)
    exact = await verify(world, exact=True)

    assert differences(default) == [(1, "missing", "not_synced"), (2, "missing", "not_synced")]
    assert found(default) == {"not_synced": {JS: [1, 2]}}
    assert default.repositories == (
        VerifiedRepository(
            repository=JS,
            github_id=repository.data["databaseId"],
            state=SyncState(None, None, None, frozenset()),
            not_synced=True,
        ),
    )
    assert (default.exit_code, default.failing) == (0, ())
    assert (exact.exit_code, exact.failing) == (2, ("not_synced",))


async def test_a_repository_whose_last_sync_did_not_index_it_is_not_synced(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world)
    first = await world.sync()
    started = boundary(world)
    repository.pulls[1].touch()
    scenario.replay.modify(miscounted, when=is_index, times=2)
    second = await world.sync()
    assert ended(world, second) == ("complete", 2, {JS: "incomplete_index"})

    default = await verify(world)
    exact = await verify(world, exact=True)

    # The change since the first sync's index would be drift; the repository is not synced.
    assert differences(default) == [(1, "github_updated_at", "not_synced")]
    (verified,) = default.repositories
    assert verified.state == SyncState(second.run_id, "incomplete_index", started, frozenset())
    assert (first.run_id, second.run_id, verified.not_synced) == (1, 2, True)
    assert (default.exit_code, exact.exit_code, exact.failing) == (0, 2, ("not_synced",))


async def test_a_stored_untracked_repository_is_not_synced_without_a_request(
    world: World,
) -> None:
    project(world)
    dropped, _ = project(world, name="dropped")
    await world.sync()
    world.untrack("prebid/dropped")
    kept = world.config().config.repositories
    before = requests(world)

    default = await verify(world)
    exact = await verify(world, exact=True)
    named = await verify(world, exact=True, repositories=kept)

    assert found(default) == {"not_synced": {"prebid/dropped": []}}
    assert [(r.repository, r.github_id, r.not_synced) for r in default.repositories] == [
        (JS, world.value("SELECT github_id FROM repositories WHERE name = 'Prebid.js'"), False),
        ("prebid/dropped", dropped.data["databaseId"], True),
    ]
    assert default.count(DifferenceClass.NOT_SYNCED) == 0
    assert (default.exit_code, exact.exit_code, exact.failing) == (0, 2, ("not_synced",))
    # Under --repo verify neither reports it nor fails on it (D27).
    assert (named.exit_code, found(named)) == (0, {})
    assert [r.repository for r in named.repositories] == [JS]
    seen = world.scenario.replay.seen[before:]
    assert [s.operation for s in seen] == ["Resolve", "PullRequestIndex"] * 3
    assert {s.variables["name"] for s in seen} == {"Prebid.js"}


# --------------------------------------------------------------------------------------------
# Known failure and pending
# --------------------------------------------------------------------------------------------
async def test_an_item_with_a_sync_failures_row_is_a_known_failure(world: World) -> None:
    scenario = world.scenario
    project(world, pulls=2)
    scenario.replay.modify(alias_error, when=is_batch, times=2)
    report = await world.sync()
    assert world.failures() == [(JS, 1, "AliasError")]
    assert (report.exit_code, world.rows("SELECT number FROM pull_requests")) == (
        2,
        [{"number": 2}],
    )

    default = await verify(world)
    exact = await verify(world, exact=True)
    accept(world, (JS, 1))
    accepted = await verify(world, exact=True)
    accept(world, (JS, 2))
    another = await verify(world, exact=True)

    # #1 is missing and its dates are before the boundary: an error, but for its failure row.
    assert differences(default) == [(1, "missing", "known_failure")]
    assert found(default) == found(exact) == found(accepted) == {"known_failure": {JS: [1]}}
    assert (default.exit_code, default.failing) == (0, ())
    assert (exact.exit_code, exact.failing) == (2, ("known_failure",))
    assert (accepted.exit_code, accepted.failing) == (0, ())
    assert accepted.document()["accepted_failures"] == {JS: [1]}
    # An entry for another item accepts nothing here.
    assert (another.exit_code, another.failing) == (2, ("known_failure",))
    assert exact.document()["accepted_failures"] == another.document()["accepted_failures"] == {}


async def test_an_item_the_sync_left_pending_is_pending(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world, pulls=30)
    scenario.after("PullRequestBatch", lambda: scenario.clock.advance(120))
    limited = await world.sync(max_minutes=1)
    assert ended(world, limited) == ("time_limited", 0, {JS: "time_limited"})
    assert world.pending(repository) == [26, 27, 28, 29, 30]

    default = await verify(world)
    exact = await verify(world, exact=True)

    assert found(default) == {"pending": {JS: [26, 27, 28, 29, 30]}}
    assert default.count(DifferenceClass.PENDING) == 5
    assert default.repositories[0].state.pending == frozenset({26, 27, 28, 29, 30})
    assert (default.exit_code, default.failing) == (0, ())
    assert (exact.exit_code, exact.failing) == (2, ("pending",))


@pytest.mark.parametrize(("run", "expected"), [(2, "pending"), (1, "error")])
async def test_a_pending_row_counts_only_from_the_run_the_repository_last_synced_in(
    world: World, run: int, expected: str
) -> None:
    project(world)
    await world.sync()
    second = await world.sync()
    assert second.run_id == 2
    world.execute(
        "INSERT INTO sync_pending (repository_id, item_kind, number, run_id) "
        "SELECT id, 'pull_request', 1, ? FROM repositories",
        run,
    )
    world.execute("DELETE FROM pull_requests")

    result = await verify(world)

    assert differences(result) == [(1, "missing", expected)]
    assert result.repositories[0].state.pending == (frozenset({1}) if run == 2 else frozenset())


# --------------------------------------------------------------------------------------------
# Stored items the fresh in-coverage set no longer holds
# --------------------------------------------------------------------------------------------
async def test_the_extra_items_of_a_halted_repository_are_halted_deletions(world: World) -> None:
    repository, _ = project(world, pulls=30)
    await world.sync()
    for number in range(1, 28):
        repository.pulls[number].gone = True
    halted = await world.sync()
    assert ended(world, halted) == ("complete", 2, {JS: "halted"})
    before = requests(world)

    default = await verify(world)
    exact = await verify(world, exact=True)

    assert found(default) == {"halted_deletion": {JS: list(range(1, 28))}}
    assert {difference.what for difference in default.differences} == {What.EXTRA}
    assert (default.exit_code, default.failing) == (0, ())
    assert (exact.exit_code, exact.failing) == (2, ("halted_deletion",))
    # No lookup by number: the class comes first.
    assert sent(world, before) == ["Resolve", "PullRequestIndex"] * 2


async def test_an_item_gone_from_github_is_removed_since_sync(world: World) -> None:
    repository, _ = project(world, pulls=3)
    await world.sync()
    repository.pulls[2].gone = True
    repository.pulls[3].gone = True
    before = requests(world)

    default = await verify(world)
    after = requests(world)
    exact = await verify(world, exact=True)

    assert differences(default) == [
        (2, "extra", "removed_since_sync"),
        (3, "extra", "removed_since_sync"),
    ]
    assert found(default) == {"removed_since_sync": {JS: [2, 3]}}
    assert (default.exit_code, default.failing) == (0, ())
    assert (exact.exit_code, exact.failing) == (2, ("removed_since_sync",))
    # The lookup by number is one hydration batch of the two numbers.
    assert sent(world, before)[: after - before] == [
        "Resolve",
        "PullRequestIndex",
        "PullRequestBatch",
    ]
    assert world.scenario.replay.seen[after - 1].numbers == [2, 3]
    assert (default.graphql_points, default.rest_calls) == (3, 0)


async def test_a_live_item_the_index_omits_is_an_error(world: World) -> None:
    """The index that omits a live pull request is the read step 7 deletes by."""
    scenario = world.scenario
    project(world, pulls=2)
    await world.sync()

    def omitted(body: dict[str, Any]) -> None:
        listed = body["data"]["repository"]["pullRequests"]
        listed["nodes"] = [node for node in listed["nodes"] if node["number"] != 2]
        listed["totalCount"] -= 1

    scenario.replay.modify(omitted, when=is_index)
    before = requests(world)

    result = await verify(world)

    assert differences(result) == [(2, "extra", "error")]
    assert (result.exit_code, result.failing) == (2, ("error",))
    assert sent(world, before) == ["Resolve", "PullRequestIndex", "PullRequestBatch"]


@pytest.mark.parametrize("fault", ["server_error", "gateway_timeout"])
async def test_a_lookup_github_does_not_answer_leaves_the_item_unchecked(
    world: World, fault: str
) -> None:
    scenario = world.scenario
    repository, _ = project(world, pulls=2)
    await world.sync()
    repository.pulls[2].gone = True
    # The request and its three retries.
    scenario.replay.fault(lambda request: synthetic(fault), when=is_batch, times=4)

    result = await verify(world)

    assert differences(result) == [(2, "extra", "unchecked")]
    assert (result.exit_code, result.failing) == (2, ("unchecked",))
    assert scenario.clock.sleeps == [2.0, 4.0, 8.0]


async def test_a_lookup_answer_verify_cannot_accept_is_an_error(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world, pulls=2)
    await world.sync()
    repository.pulls[2].gone = True
    # The batch and the item's solo retry.
    scenario.replay.modify(alias_error, when=is_batch, times=2)

    result = await verify(world)

    assert differences(result) == [(2, "extra", "error")]
    assert (result.exit_code, result.failing) == (2, ("error",))


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (Gone(7), "removed_since_sync"),
        (Hydrated(pull_request(7, 700)), "error"),
        (Failed(7, ItemRequestFailed(7, ServerError("502"))), "unchecked"),
        (Failed(7, ItemRequestFailed(7, RequestTooHeavy("timeout"))), "unchecked"),
        (
            Failed(7, ItemRequestFailed(7, UnattributedErrors("an error outside every item"))),
            "error",
        ),
        (Failed(7, AliasError(7, "FORBIDDEN", "no access")), "error"),
    ],
    ids=["gone", "hydrated", "server error", "too heavy", "unattributed", "alias error"],
)
def test_each_lookup_outcome_has_its_class(outcome: PullRequestOutcome, expected: str) -> None:
    assert lookup_class(outcome) == expected


async def test_a_repository_error_during_the_lookup_makes_the_repository_unverified(
    world: World,
) -> None:
    scenario = world.scenario
    repository, _ = project(world, pulls=3)
    project(world, name="other")
    await world.sync()
    repository.pulls[1].touch()
    repository.pulls[3].gone = True
    scenario.after(
        "PullRequestIndex",
        lambda: setattr(repository, "gone", True),
        when=lambda seen: seen.variables["name"] == "Prebid.js",
    )

    result = await verify(world)

    # It keeps the class its comparison gave #1, and #3, which no lookup answered, is unchecked.
    assert differences(result) == [(1, "github_updated_at", "drift"), (3, "extra", "unchecked")]
    assert result.unverified() == [
        (JS, "RepositoryNotFound: prebid/Prebid.js: repository not found")
    ]
    assert (result.exit_code, result.failing) == (2, ("unchecked", "unverified"))
    assert [(r.repository, r.unverified is None) for r in result.repositories] == [
        (JS, False),
        ("prebid/other", True),
    ]


@pytest.mark.parametrize(
    ("days", "expected", "code"), [(0, "drift", 0), (-2, "error", 2)], ids=["since", "before"]
)
async def test_a_stored_item_the_index_lists_outside_coverage(
    world: World, days: int, expected: str, code: int
) -> None:
    """The floor moved past a closed pull request: the index still lists it, so no lookup by
    number is made, and its dates class it."""
    repository, _ = project(world, pulls=2)
    now = world.scenario.clock.now()
    if days:
        repository.pulls[1].close(at=now + timedelta(days=days))
    await world.sync()
    if not days:
        repository.pulls[1].close()
    world.floor = world.scenario.clock.now() + timedelta(days=1)
    before = requests(world)

    result = await verify(world)

    assert differences(result) == [(1, "extra", expected)]
    assert (result.exit_code, found(result)) == (code, {expected: {JS: [1]}})
    assert sent(world, before) == ["Resolve", "PullRequestIndex"]


# --------------------------------------------------------------------------------------------
# Index entries the planner fails
# --------------------------------------------------------------------------------------------
def contradicted(body: dict[str, Any]) -> None:
    body["data"]["repository"]["pullRequests"]["nodes"][0]["state"] = "MERGED"


async def test_an_index_entry_whose_state_contradicts_its_dates_is_an_error(
    world: World,
) -> None:
    """The planner compares nothing for the entry, so verify cannot pass the item."""
    project(world)
    await world.sync()
    world.scenario.replay.modify(contradicted, when=is_index)

    result = await verify(world)

    assert differences(result) == [(1, "index_entry", "error")]
    assert (result.exit_code, result.failing) == (2, ("error",))


async def test_an_index_entry_the_sync_already_failed_is_a_known_failure(world: World) -> None:
    project(world)
    await world.sync()
    # The second sync's index and verify's.
    world.scenario.replay.modify(contradicted, when=is_index, times=2)
    failed = await world.sync()
    assert (failed.exit_code, world.failures()) == (2, [(JS, 1, "StateContradictsDates")])

    result = await verify(world)

    assert differences(result) == [(1, "index_entry", "known_failure")]
    assert result.exit_code == 0


async def test_a_number_stored_under_another_id_is_missing_and_extra(world: World) -> None:
    scenario = world.scenario
    repository, author = project(world)
    await world.sync()
    scenario.open_pull_request(repository, author, number=1)
    before = requests(world)

    result = await verify(world)

    # The new pull request was created since the sync; the stored one is not in the index, and
    # its number answers with a live pull request.
    assert differences(result) == [(1, "missing", "drift"), (1, "extra", "error")]
    assert found(result) == {"drift": {JS: [1]}, "error": {JS: [1]}}
    assert (result.exit_code, result.failing) == (2, ("error",))
    assert sent(world, before) == ["Resolve", "PullRequestIndex", "PullRequestBatch"]


# --------------------------------------------------------------------------------------------
# The first class that matches
# --------------------------------------------------------------------------------------------
AT = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
SYNCED = SyncState(last_run_id=4, last_outcome="complete", boundary=AT, pending=frozenset())
HALTED = SyncState(last_run_id=4, last_outcome="halted", boundary=AT, pending=frozenset())
BEFORE = entry(1, 101, created_at=AT - 2 * SECOND, updated_at=AT - SECOND)
UPDATED_SINCE = entry(1, 101, created_at=AT - 2 * SECOND, updated_at=AT)
# Dates GitHub does not give together; only createdAt is at the boundary.
CREATED_SINCE = entry(1, 101, created_at=AT, updated_at=AT - SECOND)


@pytest.mark.parametrize(
    ("what", "fresh", "state", "failed", "pending", "expected"),
    [
        # Not synced comes first, whatever else holds.
        (
            What.EXTRA,
            UPDATED_SINCE,
            SyncState(4, "failed", AT, frozenset()),
            True,
            True,
            "not_synced",
        ),
        (
            What.MISSING,
            BEFORE,
            SyncState(4, "incomplete_index", AT, frozenset()),
            False,
            False,
            "not_synced",
        ),
        (
            What.MISSING,
            BEFORE,
            SyncState(4, "untracked", AT, frozenset()),
            False,
            False,
            "not_synced",
        ),
        (
            What.MISSING,
            BEFORE,
            SyncState(4, "complete", None, frozenset()),
            False,
            False,
            "not_synced",
        ),
        (
            What.MISSING,
            BEFORE,
            SyncState(None, None, None, frozenset()),
            False,
            False,
            "not_synced",
        ),
        # A known failure before pending, a halted deletion, and drift.
        (What.EXTRA, UPDATED_SINCE, HALTED, True, True, "known_failure"),
        (What.AUTHOR_ASSOCIATION, UPDATED_SINCE, SYNCED, True, False, "known_failure"),
        # Pending before a halted deletion and drift.
        (What.EXTRA, UPDATED_SINCE, HALTED, False, True, "pending"),
        (What.MISSING, UPDATED_SINCE, SYNCED, False, True, "pending"),
        # A halted deletion before drift, and only for a stored item outside the fresh set.
        (What.EXTRA, UPDATED_SINCE, HALTED, False, False, "halted_deletion"),
        (What.EXTRA, None, HALTED, False, False, "halted_deletion"),
        (What.MISSING, BEFORE, HALTED, False, False, "error"),
        # An association difference is drift's own count on either side of the boundary.
        (What.AUTHOR_ASSOCIATION, BEFORE, SYNCED, False, False, "association_drift"),
        (What.AUTHOR_ASSOCIATION, UPDATED_SINCE, SYNCED, False, False, "association_drift"),
        # Drift: createdAt or updatedAt at or after the boundary.
        (What.STATE, UPDATED_SINCE, SYNCED, False, False, "drift"),
        (What.MISSING, CREATED_SINCE, SYNCED, False, False, "drift"),
        (What.IS_DRAFT, UPDATED_SINCE, SYNCED, False, False, "drift"),
        (What.CLOSING_LINKS, UPDATED_SINCE, SYNCED, False, False, "drift"),
        (What.EXTRA, UPDATED_SINCE, SYNCED, False, False, "drift"),
        # A stored item the index no longer lists waits for its lookup by number.
        (What.EXTRA, None, SYNCED, False, False, None),
        # Before the boundary: what the timeline lookup would class is unchecked.
        (What.IS_DRAFT, BEFORE, SYNCED, False, False, "unchecked"),
        (What.CLOSING_LINKS, BEFORE, SYNCED, False, False, "unchecked"),
        # Anything else is an error.
        (What.MISSING, BEFORE, SYNCED, False, False, "error"),
        (What.GITHUB_UPDATED_AT, BEFORE, SYNCED, False, False, "error"),
        (What.STATE, BEFORE, SYNCED, False, False, "error"),
        (What.INDEX_ENTRY, BEFORE, SYNCED, False, False, "error"),
        (What.EXTRA, BEFORE, SYNCED, False, False, "error"),
    ],
)
def test_a_difference_takes_the_first_class_that_matches(
    what: What, fresh: Any, state: SyncState, failed: bool, pending: bool, expected: str | None
) -> None:
    assert first_class(what, fresh, state, failed=failed, pending=pending) == expected


# --------------------------------------------------------------------------------------------
# Unverified repositories
# --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("exact", [False, True])
async def test_a_repository_that_does_not_resolve_is_unverified(world: World, exact: bool) -> None:
    project(world)
    world.track("prebid/missing")
    await world.sync()

    result = await verify(world, exact=exact)

    assert result.unverified() == [
        ("prebid/missing", "RepositoryNotFound: prebid/missing: repository not found")
    ]
    assert [(r.repository, r.github_id, r.not_synced) for r in result.repositories][1] == (
        "prebid/missing",
        None,
        False,
    )
    assert (result.exit_code, result.failing, found(result)) == (2, ("unverified",), {})
    assert (result.complete, result.reason) == (True, None)


async def test_a_repository_whose_index_fails_is_unverified(world: World) -> None:
    scenario = world.scenario
    project(world)
    other, _ = project(world, name="other")
    await world.sync()
    other.pulls[1].touch()
    # Both scans of the first repository's index miscount.
    scenario.replay.modify(miscounted, when=is_index, times=2)

    result = await verify(world)

    assert result.unverified() == [
        (
            JS,
            "IndexCountMismatch: prebid/Prebid.js: pullRequests index enumerated 1 items, "
            "totalCount 2",
        )
    ]
    # The other repository is compared as usual.
    assert found(result) == {"drift": {"prebid/other": [1]}}
    assert (result.exit_code, result.failing) == (2, ("unverified",))


async def test_a_verify_with_every_repository_unverified_is_fatal(world: World) -> None:
    world.track("prebid/missing")
    world.track("prebid/absent")

    result = await verify(world)

    assert (result.exit_code, result.complete, result.reason) == (
        1,
        True,
        "every repository verify attempted is unverified",
    )
    assert result.unverified() == [
        ("prebid/missing", "RepositoryNotFound: prebid/missing: repository not found"),
        ("prebid/absent", "RepositoryNotFound: prebid/absent: repository not found"),
    ]
    assert result.failing == ("unverified",)


# --------------------------------------------------------------------------------------------
# --repo
# --------------------------------------------------------------------------------------------
async def test_repo_limits_verify_to_the_repositories_it_names(world: World) -> None:
    first, _ = project(world, pulls=2)
    other, _ = project(world, pulls=3, name="other")
    first.pulls[1].set(isDraft=True)
    other.pulls[1].set(isDraft=True)
    await world.sync()
    # Each repository's draft is marked ready, which is unchecked (no timeline lookup).
    first.pulls[1].set(isDraft=False)
    other.pulls[1].set(isDraft=False)
    named = tuple(e for e in world.config().config.repositories if e.name == "other")
    before = requests(world)

    result = await verify(world, repositories=named)
    every = await verify(world)

    assert found(result) == {"unchecked": {"prebid/other": [1]}}
    assert [r.repository for r in result.repositories] == ["prebid/other"]
    seen = world.scenario.replay.seen[before : before + 2]
    assert [(s.operation, s.variables["name"]) for s in seen] == [
        ("Resolve", "other"),
        ("PullRequestIndex", "other"),
    ]
    # The child-count checks cover the named repository's rows alone.
    assert {check.check: check.parents for check in result.child_counts} == {
        **{check.name: 3 for check in TOTAL_CHECKS},
        "repo_labels": 1,
    }
    assert found(every) == {"unchecked": {JS: [1], "prebid/other": [1]}}
    assert {check.check: check.parents for check in every.child_counts} == {
        **{check.name: 5 for check in TOTAL_CHECKS},
        "repo_labels": 2,
    }


# --------------------------------------------------------------------------------------------
# A verify that never starts
# --------------------------------------------------------------------------------------------
def running_run(world: World, deadline_at: datetime | None) -> None:
    world.execute(
        "INSERT INTO sync_runs (started_at, deadline_at, status, trigger, code_version, "
        "config_source, config_sha256, graphql_points, rest_calls, items_planned, "
        "items_hydrated, items_deleted, failures) VALUES ('2026-10-17 11:00:00.000000', ?, "
        "'running', 'manual', 'x', 'test', '0', 0, 0, 0, 0, 0, 0)",
        ts(deadline_at),
    )


def untouched(tmp_path: Path) -> tuple[Path, Path]:
    """A report path that holds an earlier report, and one that names no file."""
    earlier = tmp_path / "earlier.json"
    earlier.write_text("an earlier report\n")
    return earlier, tmp_path / "none.json"


def assert_untouched(earlier: Path, none: Path) -> None:
    assert earlier.read_text() == "an earlier report\n"
    assert not none.exists()


@pytest.mark.parametrize(
    "past",
    [None, timedelta(hours=-1), timedelta(minutes=9, seconds=59)],
    ids=["no deadline", "a deadline not yet reached", "a deadline 9:59 past"],
)
async def test_a_running_sync_refuses_verify_before_any_request(
    world: World, tmp_path: Path, past: timedelta | None, stored_only: bool
) -> None:
    project(world)
    await world.sync()
    running_run(world, None if past is None else world.scenario.clock.now() - past)
    before = requests(world)
    earlier, none = untouched(tmp_path)

    for report in (earlier, none):
        with pytest.raises(SyncRunning) as refused:
            await verify(world, report=report, stored_only=stored_only)
        assert refused.value.runs == (2,)
        assert str(refused.value) == (
            "sync run 2 is running; verify reads a database no sync is writing"
        )

    assert requests(world) == before
    assert_untouched(earlier, none)


async def test_a_running_row_ten_minutes_past_its_deadline_does_not_stop_verify(
    world: World, stored_only: bool
) -> None:
    project(world)
    await world.sync()
    running_run(world, world.scenario.clock.now() - timedelta(minutes=10))

    result = await verify(world, stored_only=stored_only)

    assert result.exit_code == 0
    # Verify claims nothing, so the stale row stays for the next claim to reclaim.
    assert world.rows("SELECT id, status FROM sync_runs ORDER BY id") == [
        {"id": 1, "status": "complete"},
        {"id": 2, "status": "running"},
    ]


@pytest.mark.parametrize(
    ("status", "finished_at", "exit_code", "message"),
    [
        (
            "running",
            None,
            None,
            "sync run 2 is running; verify reads a database no sync is writing",
        ),
        (
            "complete",
            "2026-10-17 12:11:01.000000",
            0,
            "sync run 2 started while verify read the database; run verify again",
        ),
    ],
    ids=["still running", "already closed"],
)
async def test_a_sync_that_claims_while_verify_reads_the_database_refuses_it(
    world: World,
    tmp_path: Path,
    status: str,
    finished_at: str | None,
    exit_code: int | None,
    message: str,
    stored_only: bool,
) -> None:
    """Another process claims a run between verify's reads, at its first read of the pull
    requests; in the second case it has closed the run again before verify's last read."""
    project(world)
    await world.sync()
    claimed: list[str] = []

    def claim(connection: Any, cursor: Any, statement: str, *rest: Any) -> None:
        if "FROM pull_requests" in statement and not claimed:
            claimed.append(statement)
            other = sqlite3.connect(world.database, timeout=0)
            try:
                with other:
                    other.execute(
                        "INSERT INTO sync_runs (started_at, finished_at, status, exit_code, "
                        "trigger, code_version, config_source, config_sha256, graphql_points, "
                        "rest_calls, items_planned, items_hydrated, items_deleted, failures) "
                        "VALUES ('2026-10-17 12:11:00.000000', ?, ?, ?, 'manual', 'x', 'test', "
                        "'0', 0, 0, 0, 0, 0, 0)",
                        (finished_at, status, exit_code),
                    )
            finally:
                other.close()

    before = requests(world)
    earlier, none = untouched(tmp_path)

    with listening("before_cursor_execute", claim), pytest.raises(SyncRunning) as refused:
        await verification.verify(
            options(world, report=earlier, stored_only=stored_only),
            open_source=no_source if stored_only else world.scenario.source,
            clock=world.scenario.clock,
        )

    assert len(claimed) == 1
    assert (str(refused.value), refused.value.runs) == (message, (2,))
    assert requests(world) == before
    assert_untouched(earlier, none)


async def test_the_head_check_refuses_an_older_revision_before_any_request(
    world: World, tmp_path: Path, stored_only: bool
) -> None:
    project(world)
    await world.sync()
    world.execute("UPDATE alembic_version SET version_num = 'older'")
    before = requests(world)
    earlier, none = untouched(tmp_path)

    for report in (earlier, none):
        with pytest.raises(HeadCheckError) as refused:
            await verify(world, report=report, stored_only=stored_only)
        assert str(refused.value) == (
            f"the database is at revision older, not the code's head {HEAD_REVISION}; "
            "run `alembic upgrade head`"
        )

    assert requests(world) == before
    assert_untouched(earlier, none)


async def test_the_head_check_refuses_a_missing_file_and_creates_none(
    world: World, tmp_path: Path, stored_only: bool
) -> None:
    project(world)
    missing = tmp_path / "missing.db"
    earlier, none = untouched(tmp_path)

    with pytest.raises(HeadCheckError):
        await verification.verify(
            VerifyOptions(
                database_url=f"sqlite+aiosqlite:///{missing}",
                config=world.config(),
                report=earlier,
                stored_only=stored_only,
            ),
            open_source=no_source if stored_only else world.scenario.source,
            clock=world.scenario.clock,
        )

    assert not missing.exists()
    assert requests(world) == 0
    assert_untouched(earlier, none)


async def test_a_database_error_before_the_first_request_starts_nothing(
    world: World, tmp_path: Path, stored_only: bool
) -> None:
    """A table verify reads in either mode is gone from this copy of the database."""
    project(world)
    await world.sync()
    world.execute("DROP TABLE pr_labels")
    before = requests(world)
    earlier, none = untouched(tmp_path)

    for report in (earlier, none):
        with pytest.raises(LocalDatabaseError) as refused:
            await verify(world, report=report, stored_only=stored_only)
        assert str(refused.value) == "OperationalError: no such table: pr_labels"

    assert requests(world) == before
    assert_untouched(earlier, none)


async def test_a_report_path_that_cannot_be_opened_starts_nothing(
    world: World, tmp_path: Path, stored_only: bool
) -> None:
    project(world)
    await world.sync()
    before = requests(world)
    folder = tmp_path / "folder"
    folder.mkdir()

    for report in (tmp_path / "absent" / "report.json", folder):
        with pytest.raises(ReportNotWritable) as refused:
            await verify(world, report=report, stored_only=stored_only)
        assert refused.value.path == report

    assert requests(world) == before
    assert list(folder.iterdir()) == []
    assert not (tmp_path / "absent").exists()


async def test_a_report_path_that_names_the_database_is_refused(
    world: World, tmp_path: Path, stored_only: bool
) -> None:
    """Opening the report empties the file it names; the database file is never that file,
    under its own name or a link to it."""
    repository, _ = project(world)
    await world.sync()
    before = requests(world)
    link = tmp_path / "report.json"
    link.symlink_to(world.database)

    for report in (world.database, link):
        with pytest.raises(ReportNotWritable) as refused:
            await verify(world, report=report, stored_only=stored_only)
        assert str(refused.value) == (
            f"cannot open the report {report} for writing: it is the database file"
        )

    assert requests(world) == before
    assert world.numbers(repository) == [1]


# --------------------------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------------------------
def no_differences() -> dict[str, dict[str, Any]]:
    return {each.value: {"count": 0, "items": {}} for each in DifferenceClass}


def no_class_counts() -> dict[str, int]:
    return {each.value: 0 for each in DifferenceClass}


async def test_the_report_of_a_small_verify(world: World, tmp_path: Path) -> None:
    scenario = world.scenario
    repository, author = project(world, pulls=3)
    repository.pulls[1].add("comments", scenario.node("comments", by=author))
    repository.pulls[2].set(isDraft=True)
    project(world, name="never")
    await world.sync(repositories=world.config().config.repositories[:1])
    # Since the sync: #1 changed, the draft #2 was marked ready, and #3 is gone.
    repository.pulls[1].touch()
    repository.pulls[2].set(isDraft=False)
    repository.pulls[3].gone = True
    scenario.after("PullRequestIndex", lambda: scenario.clock.advance(7), when=lambda seen: True)
    path = tmp_path / "report.json"

    result = await verify(world, report=path)

    text = path.read_text()
    assert text.endswith("}\n")
    assert json.loads(text) == result.document()
    zero = {"parents": 3, "rows": 0, "mismatches": []}
    assert json.loads(text) == {
        "version": 1,
        "mode": "full",
        "exit_code": 2,
        "exact": False,
        "complete": True,
        "reason": None,
        "failing": ["unchecked"],
        "classes": {
            **no_differences(),
            "not_synced": {"count": 1, "items": {"prebid/never": [1]}},
            "drift": {"count": 1, "items": {JS: [1]}},
            "removed_since_sync": {"count": 1, "items": {JS: [3]}},
            "unchecked": {"count": 1, "items": {JS: [2]}},
        },
        "accepted_failures": {},
        "repositories": [
            {
                "repository": JS,
                "github_id": repository.data["databaseId"],
                "last_run_id": 1,
                "last_outcome": "complete",
                "boundary": "2026-10-17T12:10:00+00:00",
                "classes": {
                    **no_class_counts(),
                    "drift": 1,
                    "removed_since_sync": 1,
                    "unchecked": 1,
                },
            },
            {
                "repository": "prebid/never",
                "github_id": held(world, "never").data["databaseId"],
                "last_run_id": None,
                "last_outcome": None,
                "boundary": None,
                "classes": {**no_class_counts(), "not_synced": 1},
            },
        ],
        "child_counts": {
            "pr_files": {"total": "pull_requests.files_total", **zero},
            "pr_commits": {"total": "pull_requests.commits_total", **zero},
            "pr_reviews": {"total": "pull_requests.reviews_total", **zero},
            "pr_labels": {"total": "pull_requests.labels_total", **zero},
            "pr_closing_issues": {"total": "pull_requests.closing_issues_total", **zero},
            "pr_closing_issues_user_linked": {
                "total": "pull_requests.user_linked_closing_issues_total",
                **zero,
            },
            "pr_comments": {"total": "pull_requests.comments_total", **zero, "rows": 1},
            "pr_review_requests": {"total": "pull_requests.review_requests_total", **zero},
            "pr_assignees": {"total": "pull_requests.assignees_total", **zero},
            "repo_labels": {
                "total": "repositories.labels_total",
                "parents": 1,
                "rows": 0,
                "mismatches": [],
            },
        },
        "unverified": [],
        "graphql_points": 5,
        "rest_calls": 0,
        "seconds": 7.0,
    }


async def test_a_fatal_error_after_the_start_exits_1_with_an_incomplete_report(
    world: World, tmp_path: Path
) -> None:
    scenario = world.scenario
    project(world)
    other, _ = project(world, name="other")
    await world.sync()
    # GitHub refuses the second repository's index, which ends verify's read of GitHub's side.
    scenario.replay.fault(
        lambda request: synthetic("unauthorized"),
        when=lambda seen: is_index(seen) and seen.variables["name"] == "other",
    )
    other.pulls[1].touch()
    path = tmp_path / "report.json"

    result = await verify(world, report=path)

    assert (result.exit_code, result.complete) == (1, False)
    assert result.reason is not None and result.reason.split(":")[0] == "Unauthorized"
    assert result.report_error is None
    document = json.loads(path.read_text())
    assert document == result.document()
    assert (document["exit_code"], document["complete"], document["reason"]) == (
        1,
        False,
        result.reason,
    )
    # Two resolves and one index were answered before the refusal; no comparison was made.
    assert (document["graphql_points"], document["repositories"]) == (3, [])
    assert result.differences == ()


def past_the_deadline(scenario: Scenario, operation: str) -> None:
    """Move the clock past a one-minute deadline right after the next ``operation`` request."""
    scenario.after(operation, lambda: scenario.clock.advance(120))


async def test_a_verify_that_reaches_its_deadline_while_indexing_exits_1(
    world: World, tmp_path: Path
) -> None:
    scenario = world.scenario
    project(world)
    other, _ = project(world, name="other")
    await world.sync()
    other.pulls[1].touch()
    past_the_deadline(scenario, "Resolve")
    before = requests(world)
    path = tmp_path / "report.json"

    result = await verify(world, max_minutes=1, report=path)

    assert (result.exit_code, result.complete, result.reason) == (
        1,
        False,
        "timeout: the --max-minutes deadline was reached",
    )
    # No request after the deadline: the second resolve and both indexes are not sent.
    assert sent(world, before) == ["Resolve"]
    assert result.unverified() == [
        (JS, "the deadline came before its index finished"),
        ("prebid/other", "the deadline came before its resolve"),
    ]
    assert result.differences == ()
    assert json.loads(path.read_text()) == result.document()
    assert result.seconds == 120.0


async def test_a_verify_that_reaches_its_deadline_at_a_lookup_exits_1(world: World) -> None:
    scenario = world.scenario
    repository, _ = project(world, pulls=2)
    await world.sync()
    repository.pulls[1].touch()
    repository.pulls[2].gone = True
    past_the_deadline(scenario, "PullRequestIndex")
    before = requests(world)

    result = await verify(world, max_minutes=1)

    assert (result.exit_code, result.complete, result.reason) == (
        1,
        False,
        "timeout: the --max-minutes deadline was reached",
    )
    assert sent(world, before) == ["Resolve", "PullRequestIndex"]
    # What it compared before the deadline stays; the item no lookup answered is unchecked.
    assert differences(result) == [(1, "github_updated_at", "drift"), (2, "extra", "unchecked")]
    assert result.unverified() == []


@pytest.mark.parametrize("minutes", [1, 3], ids=["reached", "not reached"])
async def test_max_minutes_is_a_deadline_on_the_clock(world: World, minutes: int) -> None:
    """Two minutes pass after the resolve: a one-minute deadline is reached, a three-minute one
    is not."""
    scenario = world.scenario
    project(world)
    await world.sync()
    past_the_deadline(scenario, "Resolve")

    result = await verify(world, max_minutes=minutes)

    assert (result.exit_code, result.complete, result.seconds) == (
        (1, False, 120.0) if minutes == 1 else (0, True, 120.0)
    )


def interrupting(request: Any) -> Any:
    raise KeyboardInterrupt


async def test_an_interrupt_writes_the_report_with_130_and_is_re_raised(
    world: World, tmp_path: Path
) -> None:
    scenario = world.scenario
    project(world)
    await world.sync()
    scenario.replay.fault(interrupting, when=is_index)
    path = tmp_path / "report.json"

    with pytest.raises(KeyboardInterrupt):
        await verify(world, report=path)

    document = json.loads(path.read_text())
    assert (document["exit_code"], document["complete"], document["reason"]) == (
        130,
        False,
        "interrupted",
    )
    assert (document["version"], document["mode"], document["graphql_points"]) == (1, "full", 1)


@pytest.mark.parametrize(("ready", "code"), [(False, 0), (True, 2)], ids=["exit 0", "exit 2"])
async def test_a_report_that_cannot_be_written_at_exit_turns_the_exit_code_into_1(
    world: World, tmp_path: Path, ready: bool, code: int
) -> None:
    """The report path is a pipe whose reader goes away during the run, so verify opens it and
    cannot write to it. A draft marked ready since the sync is what makes the exit 2."""
    scenario = world.scenario
    repository, _ = project(world)
    repository.pulls[1].set(isDraft=True)
    await world.sync()
    repository.pulls[1].set(isDraft=not ready)
    path = tmp_path / "report.fifo"
    os.mkfifo(path)
    reader = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    closed: list[int] = []

    def close_reader() -> None:
        os.close(reader)
        closed.append(reader)

    scenario.after("Resolve", close_reader)
    try:
        result = await verify(world, report=path)
        without = await verify(world)
    finally:
        if not closed:
            os.close(reader)

    assert (result.exit_code, result.report_error) == (1, "BrokenPipeError: [Errno 32] Broken pipe")
    # The same verify without a report exits with its own code, and nothing else differs.
    assert without.exit_code == code
    assert (result.complete, result.reason, result.failing) == (
        True,
        None,
        without.failing,
    )
    assert differences(result) == differences(without)


# --------------------------------------------------------------------------------------------
# Stored child rows equal stored totals
# --------------------------------------------------------------------------------------------
async def with_children(world: World) -> Repository:
    """Two pull requests, the first with entries in every connection, and two labels."""
    scenario = world.scenario
    repository, author = project(world, pulls=2)
    reviewer = scenario.add_account()
    issues = scenario.add_repository("prebid", "issues")
    bug = scenario.add_label(repository, "bug")
    scenario.add_label(repository, "feature")
    pull = repository.pulls[1]
    pull.add("labels", bug)
    pull.add(
        "reviews", scenario.node("reviews", by=reviewer), scenario.node("reviews", by=reviewer)
    )
    pull.add("comments", *(scenario.node("comments", by=author) for _ in range(3)))
    pull.add("commits", *(scenario.node("commits", by=author) for _ in range(4)))
    # Each push of a file comes with a commit.
    pull.add("files", scenario.node("files"), scenario.node("files"))
    pull.add("reviewRequests", scenario.node("reviewRequests", by=reviewer))
    pull.add("assignedActors", scenario.node("assignedActors", by=author))
    pull.link(5, issues)
    pull.link(6, issues, user_linked=True)
    await world.sync()
    return repository


# Each check: the parents whose total it compares, and the child rows the model gives them.
COMPARED = {
    "pr_files": ("pull_requests.files_total", 2, 2),
    "pr_commits": ("pull_requests.commits_total", 2, 5),
    "pr_reviews": ("pull_requests.reviews_total", 2, 2),
    "pr_labels": ("pull_requests.labels_total", 2, 1),
    "pr_closing_issues": ("pull_requests.closing_issues_total", 2, 2),
    "pr_closing_issues_user_linked": ("pull_requests.user_linked_closing_issues_total", 2, 1),
    "pr_comments": ("pull_requests.comments_total", 2, 3),
    "pr_review_requests": ("pull_requests.review_requests_total", 2, 1),
    "pr_assignees": ("pull_requests.assignees_total", 2, 1),
    "repo_labels": ("repositories.labels_total", 1, 2),
}


def compared(*mismatched: tuple[str, Mismatch]) -> tuple[ChildCount, ...]:
    """The checks over ``with_children`` after one of its rows is gone from each check named."""
    gone = dict(mismatched)
    return tuple(
        ChildCount(
            check=check,
            total=total,
            parents=parents,
            rows=rows - (check in gone),
            mismatches=(gone[check],) if check in gone else (),
        )
        for check, (total, parents, rows) in COMPARED.items()
    )


async def test_each_child_count_check_states_the_rows_it_compared(world: World) -> None:
    repository = await with_children(world)

    result = await verify(world, exact=True)

    assert result.child_counts == compared()
    assert [check.name for check in TOTAL_CHECKS] == list(COMPARED)
    # The rows are those the model holds for the first pull request, and its two labels.
    node = repository.pulls[1].node
    assert {
        "pr_files": node["files"]["totalCount"],
        "pr_commits": node["commits"]["totalCount"],
        "pr_reviews": node["reviews"]["totalCount"],
        "pr_labels": node["labels"]["totalCount"],
        "pr_closing_issues": node["closingIssuesReferences"]["totalCount"],
        "pr_closing_issues_user_linked": node["userLinkedClosingIssues"]["totalCount"],
        "pr_comments": node["comments"]["totalCount"],
        "pr_review_requests": node["reviewRequests"]["totalCount"],
        "pr_assignees": node["assignedActors"]["totalCount"],
        "repo_labels": repository.data["labels"]["totalCount"],
    } == {check.check: check.rows for check in result.child_counts}
    assert (result.exit_code, result.failing, result.differences) == (0, (), ())


# One child row gone from the copy of the database ``with_children`` wrote, or for the
# user-linked check no longer marked: the check, the change, and the parent whose total is then
# one above its rows.
ROW_GONE = [
    ("pr_files", "DELETE FROM pr_files WHERE ordinal = 0", 1, 2),
    ("pr_commits", "DELETE FROM pr_commits WHERE sha = (SELECT min(sha) FROM pr_commits)", 1, 5),
    ("pr_reviews", "DELETE FROM pr_reviews WHERE id = (SELECT min(id) FROM pr_reviews)", 1, 2),
    ("pr_labels", "DELETE FROM pr_labels WHERE name = 'bug'", 1, 1),
    (
        "pr_closing_issues_user_linked",
        "UPDATE pr_closing_issues SET user_linked = 0 WHERE issue_number = 6",
        1,
        1,
    ),
    ("pr_comments", "DELETE FROM pr_comments WHERE id = (SELECT min(id) FROM pr_comments)", 1, 3),
    ("pr_review_requests", "DELETE FROM pr_review_requests WHERE ordinal = 0", 1, 1),
    ("pr_assignees", "DELETE FROM pr_assignees", 1, 1),
    ("repo_labels", "DELETE FROM repo_labels WHERE name = 'feature'", None, 2),
]
# The same for a closing link, which the full verify also compares with the index.
LINK_GONE = ("pr_closing_issues", "DELETE FROM pr_closing_issues WHERE issue_number = 5", 1, 2)


@pytest.mark.parametrize(("check", "change", "number", "total"), ROW_GONE)
async def test_a_total_that_differs_from_its_child_rows_fails_verify(
    world: World, check: str, change: str, number: int | None, total: int
) -> None:
    """One check alone finds its total one above its rows."""
    await with_children(world)
    world.execute(change)

    default = await verify(world)
    exact = await verify(world, exact=True)

    mismatch = Mismatch(repository=JS, number=number, total=total, rows=total - 1)
    assert default.child_counts == compared((check, mismatch))
    assert (default.exit_code, default.failing, default.differences) == (2, ("child_counts",), ())
    assert (exact.exit_code, exact.failing) == (2, ("child_counts",))
    assert default.document()["child_counts"][check]["mismatches"] == [
        {"repository": JS, "number": number, "total": total, "rows": total - 1}
    ]


async def test_a_closing_link_row_gone_fails_its_check_and_differs_from_the_index(
    world: World,
) -> None:
    await with_children(world)
    world.execute(LINK_GONE[1])

    result = await verify(world)

    assert result.child_counts == compared(("pr_closing_issues", Mismatch(JS, 1, 2, 1)))
    # The index still lists the link, and the pull request's updatedAt is before the boundary.
    assert differences(result) == [(1, "closing_links", "unchecked")]
    assert (result.exit_code, result.failing) == (2, ("unchecked", "child_counts"))


# --------------------------------------------------------------------------------------------
# --stored-only: the child-count checks alone, with no request
# --------------------------------------------------------------------------------------------
async def test_stored_only_states_the_rows_each_check_compared_and_sends_no_request(
    world: World,
) -> None:
    await with_children(world)
    before = requests(world)

    result = await verify(world, stored_only=True)
    full = await verify(world)

    # The same parents and child rows as the full verify compares, which the model gives.
    assert result.child_counts == full.child_counts == compared()
    assert (result.exit_code, result.failing, result.complete, result.reason) == (0, (), True, None)
    assert (result.stored_only, result.exact, full.stored_only) == (True, False, False)
    # Nothing is compared with GitHub: no difference, no repository, nothing spent.
    assert (result.differences, result.repositories, found(result)) == ((), (), {})
    assert (result.graphql_points, result.rest_calls, result.seconds) == (0, 0, 0.0)
    # Only the full verify sent requests: its resolve and its index.
    assert sent(world, before) == ["Resolve", "PullRequestIndex"]


@pytest.mark.parametrize(("check", "change", "number", "total"), [*ROW_GONE, LINK_GONE])
async def test_stored_only_fails_on_a_total_that_differs_from_its_child_rows(
    world: World, check: str, change: str, number: int | None, total: int
) -> None:
    await with_children(world)
    world.execute(change)

    result = await verify(world, stored_only=True)

    mismatch = Mismatch(repository=JS, number=number, total=total, rows=total - 1)
    assert result.child_counts == compared((check, mismatch))
    assert (result.exit_code, result.failing) == (2, ("child_counts",))
    assert (result.differences, result.repositories) == ((), ())


async def test_stored_only_compares_nothing_with_github(world: World) -> None:
    """GitHub differs from the stored rows in ways the full verify fails on; the stored rows
    still equal their totals, so the stored checks pass."""
    scenario = world.scenario
    repository, author = project(world, pulls=4)
    repository.pulls[2].set(isDraft=True)
    await world.sync()
    repository.pulls[1].touch()
    repository.pulls[2].set(isDraft=False)
    repository.pulls[3].gone = True
    world.execute("DELETE FROM pull_requests WHERE number = 4")
    scenario.open_pull_request(repository, author)

    full = await verify(world)
    result = await verify(world, stored_only=True)

    assert found(full) == {
        "drift": {JS: [1, 5]},
        "removed_since_sync": {JS: [3]},
        "unchecked": {JS: [2]},
        "error": {JS: [4]},
    }
    assert (full.exit_code, full.failing) == (2, ("unchecked", "error"))
    assert (result.exit_code, result.failing, found(result)) == (0, (), {})
    # The three stored pull requests, by each of their nine checks.
    assert {check.check: check.parents for check in result.child_counts} == {
        **{check.name: 3 for check in TOTAL_CHECKS},
        "repo_labels": 1,
    }


async def test_stored_only_with_repo_checks_the_stored_repositories_it_names(
    world: World,
) -> None:
    """A mismatch in a repository ``--repo`` does not name is not reported, and a name matches
    its stored repository ignoring case."""
    scenario = world.scenario
    first, author = project(world, pulls=2)
    first.pulls[1].add("comments", scenario.node("comments", by=author))
    project(world, pulls=3, name="other")
    await world.sync()
    world.execute("DELETE FROM pr_comments")
    # tracking.toml spells the second repository in another case than GitHub does.
    world.tracked[1]["name"] = "OTHER"
    named = tuple(e for e in world.config().config.repositories if e.name == "OTHER")

    result = await verify(world, stored_only=True, repositories=named)
    every = await verify(world, stored_only=True)

    assert (result.exit_code, result.failing, result.repositories) == (0, (), ())
    assert {check.check: (check.parents, check.mismatches) for check in result.child_counts} == {
        **{check.name: (3, ()) for check in TOTAL_CHECKS},
        "repo_labels": (1, ()),
    }
    assert (every.exit_code, every.failing) == (2, ("child_counts",))
    assert {check.check: check.parents for check in every.child_counts} == {
        **{check.name: 5 for check in TOTAL_CHECKS},
        "repo_labels": 2,
    }
    assert [
        (check.check, check.mismatches) for check in every.child_counts if check.mismatches
    ] == [("pr_comments", (Mismatch(repository=JS, number=1, total=1, rows=0),))]


async def test_stored_only_reports_a_repo_no_stored_repository_is_named_like(
    world: World,
) -> None:
    """Without a request verify knows a repository only by its stored name. An entry that
    names no tracked stored repository is unverified: one never synced, and one whose stored
    row a sync marked untracked, which the full verify would resolve."""
    project(world, pulls=2)
    project(world, name="dropped")
    await world.sync()
    world.untrack("prebid/dropped")
    marked = await world.sync()
    assert world.rows("SELECT full_name, is_tracked FROM repositories ORDER BY id") == [
        {"full_name": JS, "is_tracked": 1},
        {"full_name": "prebid/dropped", "is_tracked": 0},
    ]
    world.track("prebid/dropped")
    world.track("prebid/never")
    entries = world.config().config.repositories

    result = await verify(world, stored_only=True, repositories=entries)
    unstored = await verify(world, stored_only=True, repositories=entries[1:])

    reason = "no tracked stored repository has this name, and --stored-only resolves none"
    assert marked.untracked == ("prebid/dropped",)
    assert result.unverified() == [("prebid/dropped", reason), ("prebid/never", reason)]
    assert result.repositories == tuple(
        VerifiedRepository(
            repository=name,
            github_id=None,
            state=SyncState(None, None, None, frozenset()),
            not_synced=False,
            unverified=reason,
        )
        for name in ("prebid/dropped", "prebid/never")
    )
    # The first entry's two pull requests are checked; an unverified entry fails verify.
    assert (result.exit_code, result.failing, result.complete) == (2, ("unverified",), True)
    assert {check.check: check.parents for check in result.child_counts} == {
        **{check.name: 2 for check in TOTAL_CHECKS},
        "repo_labels": 1,
    }
    # With no entry stored under its name, no row is compared, and verify still exits 2.
    assert (unstored.exit_code, unstored.failing) == (2, ("unverified",))
    assert {check.parents for check in unstored.child_counts} == {0}


async def test_stored_only_does_not_find_a_renamed_repository_by_its_configured_name(
    world: World,
) -> None:
    """GitHub renamed the repository, a sync stored its new name, and ``tracking.toml`` still
    lists the old one: the full verify resolves it, and a stored-only one reports it unverified,
    never as checked."""
    scenario = world.scenario
    repository, _ = project(world, pulls=2)
    await world.sync()
    scenario.rename_repository(repository, "Prebid2.js")
    await world.sync()
    assert world.rows("SELECT full_name FROM repositories") == [{"full_name": "prebid/Prebid2.js"}]
    named = world.config().config.repositories

    full = await verify(world, repositories=named)
    result = await verify(world, stored_only=True, repositories=named)
    every = await verify(world, stored_only=True)

    assert (full.exit_code, full.unverified()) == (0, [])
    assert {check.parents for check in full.child_counts} == {2, 1}
    assert result.unverified() == [
        (JS, "no tracked stored repository has this name, and --stored-only resolves none")
    ]
    assert (result.exit_code, result.failing) == (2, ("unverified",))
    assert {check.parents for check in result.child_counts} == {0}
    # Without --repo the mode checks every stored repository, whatever its name.
    assert (every.exit_code, every.repositories) == (0, ())
    assert {check.parents for check in every.child_counts} == {2, 1}


async def test_the_report_of_a_stored_only_verify(world: World, tmp_path: Path) -> None:
    scenario = world.scenario
    repository, author = project(world, pulls=2)
    repository.pulls[1].add("comments", scenario.node("comments", by=author))
    scenario.add_label(repository, "bug")
    await world.sync()
    # A difference the full verify reports: the report of this mode holds none.
    repository.pulls[2].touch()
    path = tmp_path / "report.json"

    result = await verify(world, stored_only=True, report=path)

    text = path.read_text()
    assert text.endswith("}\n")
    assert json.loads(text) == result.document()
    zero = {"parents": 2, "rows": 0, "mismatches": []}
    assert json.loads(text) == {
        "version": 1,
        "mode": "stored_only",
        "exit_code": 0,
        "exact": False,
        "complete": True,
        "reason": None,
        "failing": [],
        "classes": no_differences(),
        "accepted_failures": {},
        "repositories": [],
        "child_counts": {
            "pr_files": {"total": "pull_requests.files_total", **zero},
            "pr_commits": {"total": "pull_requests.commits_total", **zero},
            "pr_reviews": {"total": "pull_requests.reviews_total", **zero},
            "pr_labels": {"total": "pull_requests.labels_total", **zero},
            "pr_closing_issues": {"total": "pull_requests.closing_issues_total", **zero},
            "pr_closing_issues_user_linked": {
                "total": "pull_requests.user_linked_closing_issues_total",
                **zero,
            },
            "pr_comments": {"total": "pull_requests.comments_total", **zero, "rows": 1},
            "pr_review_requests": {"total": "pull_requests.review_requests_total", **zero},
            "pr_assignees": {"total": "pull_requests.assignees_total", **zero},
            "repo_labels": {
                "total": "repositories.labels_total",
                "parents": 1,
                "rows": 1,
                "mismatches": [],
            },
        },
        "unverified": [],
        "graphql_points": 0,
        "rest_calls": 0,
        "seconds": 0.0,
    }


@pytest.mark.parametrize(
    ("given", "message"),
    [
        ({"exact": True}, "stored_only compares nothing with GitHub, so exact does not apply"),
        ({"max_minutes": 5}, "stored_only sends no request, so max_minutes does not apply"),
    ],
    ids=["exact", "max_minutes"],
)
def test_stored_only_takes_neither_exact_nor_max_minutes(
    world: World, given: dict[str, Any], message: str
) -> None:
    """Each applies to the comparison with GitHub or to its requests, and alone each is taken."""
    project(world)

    with pytest.raises(ValueError) as refused:
        options(world, stored_only=True, **given)

    assert str(refused.value) == message
    assert options(world, **given).stored_only is False
    assert options(world, stored_only=True).stored_only is True
