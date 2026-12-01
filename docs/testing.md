# Testing Guide

How the test suite is built and what it counts as evidence. The plan of record is
[docs/redesign-plan.md](redesign-plan.md); Step 3 states the evidence rules quoted here.

---

## Principles

- **Real components, faked boundaries.** GitHub is the only fake: the real `GitHubSource` runs
  over `httpx.MockTransport`, answering from responses recorded from public repositories.
  Databases are real SQLite files built by `alembic upgrade head`.
- **Negative tests, never mutation** (redesign plan D39). No mutation testing, under any name: the
  code under test and the checks are never changed, on disk or in memory, to see whether a test
  notices. No false content is planted in the project's real files or documents (the plan, a
  document, review material, a tracked lock or database) to see whether a check or a reviewer
  catches it, and no reviewer or agent is scored on how many seeded flaws it finds. Negative tests
  are expected: a test builds its own invalid or failing input on purpose (a sample test that fails,
  an invalid configuration, a malformed or edited copy of a file or database in its temporary
  directory, a test-only revision that raises, a stub or fake that raises, a recorded GitHub
  response changed in memory) and feeds it to the unchanged code. Each test asserts the exact
  result. Every check is tested on both sides, and its passing side states the exact count of the
  rows, files, or values it compared, so it cannot pass on nothing. A fix comes with a regression
  test that fails against the parent commit's code.
- **The same result every time** (redesign plan D40). The same code gives every test the same
  outcome on any machine, on any date, and in any run order: a test, and every code path it runs,
  reads no wall clock (a fixed clock such as `FakeClock` stands in), reaches no network (GitHub
  answers from recordings and stubs), uses no unseeded randomness, depends on no state outside its
  own temporary directory, the repository, and the session's database template, and bounds every
  wait with a timeout. A test exercises code and asserts on what the code returns, writes, or exits
  with: where the code gives a structured value (an exit code, rows, parsed fields, an exception's
  class and fields), the test asserts on it rather than on printed wording, and no test checks the
  wording of a document. Where a test needs an input the code cannot easily be given, the project
  builds software that produces it (a fake clock, the scenario model, the replay, a recorder mode)
  or the test builds the input itself (D39); no test changes the project's real files. Evidence is
  what software reproduces: an acceptance criterion names a test, a check, or a command whose output
  shows it, and a search of text, a reading, or a review finds work to do but is never acceptance.
  `tests/determinism.py` refuses network connections, host-name lookups, the real clocks, and the
  unseeded random source in every test, `tests/test_suite_rules.py` enforces the rules it can model
  in source, and `scripts/check_junit.py --same-as` compares two runs of the suite test by test
  (Step 3b-2a-2d).
- **No skipped tests** (D22). CI runs `scripts/check_junit.py --max-skipped 0`, which fails a run
  where any test was skipped (pytest reports `xfail` as skipped) or none ran.
- **Time.** Source tests pass a `FakeClock`, so waits and retries are asserted, never slept.
  Each wait on a thread or subprocess has an explicit timeout; `tests/test_suite_rules.py`
  fails on a `subprocess` wait without one and on any use of that module it does not model.
  The module reached without an import statement (`importlib.import_module`, `__import__`,
  `sys.modules`) and process APIs outside `subprocess` (`os.system`, `asyncio` subprocesses)
  are outside its scan.
- **What enforces D40.** In the pytest process, from collection on, `tests/determinism.py`
  (installed by `tests/conftest.py`) refuses a connection other than to a Unix socket, each
  host-name lookup function the `socket` module offers, the package's two real clocks
  (`source/clock.py`'s readings and `asyncio.sleep`, behind `SystemClock`, and `db.types.utc_now`'s
  wall clock), and every draw from `SystemClock`'s unseeded random source, by raising
  `NotDeterministic`. It sets `no_proxy` to `*`, so a client that reads proxies from the environment
  or the system settings is refused at GitHub's own host on every machine. Each refusal is also
  recorded and checked after every test, so a test fails even where the code under test caught the
  exception (a refusal in a wider fixture's teardown fails the next check). One recorded after the
  last test's check (a session fixture's teardown, a later hook) is checked when `tests/conftest.py`
  undoes the guard in `pytest_unconfigure`: it fails the run, written to stderr with pytest's exit
  status turned from 0 to 1, though neither the JUnit report nor `--same-as` shows it, so pytest's
  exit status is part of the verdict. Each refusal and each check's failing side have tests. Not
  refused, and so not enforced at run time: a socket's other ways to reach a host (`sendto`,
  `bind`); processes a test starts, which run without these patches; the event loop's and the
  standard library's own clocks behind a timeout; and the time loguru gives a log record, which no
  test asserts.
  `tests/test_suite_rules.py` reads source: no test file reads the wall clock, sleeps on it, or
  draws unseeded random numbers (`random.Random` takes a seed, `asyncio.sleep` takes `0`); the
  package reads them only in its two real clocks, and `alembic/` and `scripts/` read none; and no
  test function is defined inside a function or in a class whose name does not start with `Test`,
  where pytest never collects it. CI runs the suite a second time with the tests in reverse order
  under another `PYTHONHASHSEED` and compares the two runs with `scripts/check_junit.py --same-as`:
  a dependence on run order or on the order of a set of strings shows where it changes an outcome
  between those two runs, and two runs that agree do not show that no such dependence exists.

---

## Layout

```
tests/
├── conftest.py              # The session template databases and copies; the scenario fixture
├── determinism.py           # Connections, lookups, real clocks, unseeded randomness refused
├── pytest_runs.py           # pytest over files a test writes; check_junit loaded to read it
├── support.py               # Files by os.walk, SQLite error names, git environments, listeners
├── db/
│   ├── alembic_support.py   # Running the real migrations; test-only revisions after head
│   ├── schema_support.py    # Structural schema readings for the model comparison
│   ├── seed.py              # Valid rows through the models' tables, foreign keys on
│   ├── test_migrations.py   # The chain and alembic/env.py
│   ├── test_schema.py       # Head against the models and the frozen view SQL; CHECKs
│   ├── test_views.py        # The consumer views on seeded data
│   ├── test_types.py        # UtcDateTime
│   ├── test_application_engine.py, test_tracked_database.py
├── source/                  # GitHub source layer (redesign plan Step 2)
│   ├── recordings.py        # Unit format, shared by the recorder and the replay
│   ├── replay.py            # httpx transport answering from units, with fault injection
│   ├── scenario.py          # A model of GitHub the replay asks at request time (the engine's tests)
│   ├── recorder.py          # Recording scenarios and the recording transport
│   └── test_*.py
├── sync/                    # Planner, deletions, writer, and run records over seeded databases
│   ├── engine_support.py    # A migrated database and a scenario model, synced by the engine
│   ├── test_engine.py       # The engine's cases (redesign plan Step 3b-2a-2b-2)
│   ├── test_first_sync.py   # go-gdpr's first sync from its recordings, without the model
│   ├── test_seeded_runs.py  # Seeded random changes over several runs, each checked against...
│   ├── expected_state.py    # ...the database the model and its history give, never the writer
│   └── test_verify.py       # verify's classes, exit codes, and report (plan 5.4, version 1, D43)
├── fixtures/history/       # Repository files as earlier commits hold them; README records blobs
├── fixtures/source/
│   ├── recorded/            # Units recorded from public repositories (scripts/record_fixtures.py)
│   ├── first_sync/          # Every unit go-gdpr's first sync asked for (--only first-sync)
│   └── synthetic/           # Error responses: documented, observed, or constructed; each names which
├── data_dictionary.py       # Reader for docs/data-dictionary.md
├── query_versions.json      # hydration_version -> hash of the query documents
├── schema_versions.json     # schema version -> consumer (table or view, column) pairs, view digests
├── test_cli_app.py, test_cli_github.py, test_cli_sync.py, test_cli_verify.py   # The CLI, in process and installed
├── test_data_dictionary.py  # The dictionary and the schema-version lock
└── test_*.py                # Settings, logging, scripts, import boundaries, build inputs
```

---

## Databases

- **One template per session.** `head_template` (`tests/conftest.py`) is built once by
  `alembic upgrade head` and made read-only; `migrated_database` is a writable copy per test,
  and `test_engine` the application engine (`build_engine`) over it, so foreign keys and the
  busy timeout match production. `revision_template(revision)` gives a read-only database at an
  earlier revision, built once per session the first time a test asks for it. `metadata.create_all`
  appears only in `tests/db/test_schema.py`, as the other side of the model comparison.
- **The real environment.** Migration tests run the repository's `alembic.ini`, `env.py`, and
  revisions. `write_revision` adds a test-only revision after the head through
  `version_locations`: revisions that fail, leave a foreign-key violation, try to end the
  transaction, or batch-alter a table under the views show what `env.py` refuses and rolls back,
  and one records the settings of the connection `env.py` gives a revision. Earlier schemas come from the real revisions
  (`upgrade(path, "<revision>")`). `env.py` is loaded fresh by every command, so its
  `MigrationRefused` is matched by class name.
- **Seeding.** `tests/db/seed.py` writes rows through the models' tables with every column a
  test does not care about filled with a valid default; GitHub ids come from one process-wide
  counter, so separate transactions never collide.
- **Schema comparison.** `schema_of` reads columns (`PRAGMA table_xinfo`), indexes, foreign keys,
  and every item of each table's definition, which is where constraint names and CHECK text
  live; the readings are tested on a scratch database of valid SQL holding what no pragma
  reports, at head against the models' declarations, between real revisions, and on changed
  copies of a migrated database, where each difference is reported.
- **Dictionary and schema version.** `tests/test_data_dictionary.py` compares
  `docs/data-dictionary.md` with a migrated database in both directions.
  `tests/schema_versions.json` maps each schema version (`PRAGMA user_version`) to its consumer
  (table or view, column) pairs and, from version 2, to the SHA-256 of each view's frozen SQL;
  a test fails when the current entry differs from the columns the dictionary marks consumer or
  from the views at head, and on pull requests the CI step that checks the hydration-version
  lock rejects a removed entry, a pair removed from one, and a view digest removed or changed in
  one, so removing or renaming a consumer column, or changing a view, needs a new schema
  version. Pairs and views may be added to the newest entry only. CI checks out one commit
  with no history, so the lock, dictionary, recordings, and dependency tests read earlier
  versions of repository files from `tests/fixtures/history/`, each the git blob its README
  row records (`tests/test_history_fixtures.py`).

## GitHub Source Layer: Recorded Responses

`tests/source` runs the real source layer (`GitHubSource`) against `httpx.MockTransport`. The
transport answers from **units**: one file per resolve, label page, index page, pull request
alias, overflow continuation, user, or compare page, plus one GraphQL `rateLimit` reading and
one REST `/rate_limit` body (`rate_limit/graphql.json`, `rate_limit/rest.json`), recorded from
public repositories. Every
query document the source layer sends has a recorded unit except the labels and closing-issue
continuations: no tracked PR has more than 100 labels or closing issues, so their tests use
synthetic pages, and a change to those documents is caught by the hydration-version lock test,
not by "re-record". The only label page comes from `golang/go` (144 labels), because no tracked
repository has more than 100.

- **Assembled, not replayed whole**: a batch, split, or solo retry is rebuilt from per-alias units,
  so a change of batch size needs no new recording.
- **Stamped**: each GraphQL unit carries the SHA-256 of the normalized request that produced it:
  the whole document for resolve, label, index, user, and GraphQL rate-limit units; for a pull
  request alias or an
  overflow continuation, the request reduced to that one alias, so batch size and neighbouring
  aliases do not change it. The replay computes the same stamp from each request and refuses a
  unit with another, so changing a query without re-recording fails the suite with "re-record".
  It also refuses a batch or continuation whose aliases do not each bind their own variables.
  Compare units are stamped with `COMPARE_STAMP` (`recordings.py`), the text of the REST request
  they answer; their key holds the base, head, page, and page size. The REST `/rate_limit` unit
  is stamped with `REST_RATE_LIMIT_STAMP`.
- **Re-recording**: `GITHUB_TOKEN="$(gh auth token)" uv run --no-sync python scripts/record_fixtures.py`
  replaces `tests/fixtures/source/recorded/` only after every scenario recorded without a failed
  item or user lookup. It refuses a private repository once the resolve that answers it returns
  (after any further label pages), a first sync's included, before any other request for it. It
  keeps one unit per file (an item's solo retry replaces its failed answer), with response bodies
  and the `date`, `retry-after`, and `x-ratelimit-*` headers, never request headers.
  `tests/source/recorder.py` lists the scenarios and why each was chosen. `--only rate-limits`
  records the two rate-limit units alone and keeps every other unit. `--only documents`, for a
  change of the GraphQL documents, records every scenario and user again and replaces those
  units, keeping the existing compare pages and rate-limit readings and adding a compare page
  the recordings lack. Readings differ between
  recordings, so re-recording the rate limits (a full run does too) means updating the readings
  `tests/test_cli_github.py` asserts.
- **A first sync's recordings**: `--only first-sync` runs the engine's first sync of
  `FIRST_SYNC_REPOSITORY` (prebid/go-gdpr) into a scratch database through the recording
  transport and writes every unit it asked for under `tests/fixtures/source/first_sync/`,
  replacing that directory alone; `Replay.from_directory` serves them.
  `tests/sync/test_first_sync.py` checks the stored rows against them, and
  `tests/test_cli_sync.py` runs `ghactivity sync` over them.
- **Synthetic responses** (`tests/fixtures/source/synthetic/`) are error responses. Each file's
  `source` says where its shape comes from: GitHub's documentation (quoted), a live observation
  (dated), or a construction for a case GitHub does not document. A test that needs a variant of
  a recorded item modifies the unit in the test and says which one.
- **Faults**: `replay.fault(respond, when=..., times=...)` answers matching requests with a status
  or exception; `replay.modify(change, ..., headers=...)` edits the recorded body, and optionally
  the headers, of matching requests. The `replay` fixture fails a test whose fault was never
  served, or served fewer times than given, so a predicate that misses cannot pass silently.
- **Round trip**: `tests/source/test_recorder.py` records the replay and gets back every unit, so
  the recorder's split and the replay's assembly agree for every operation.
- **Time**: tests pass a `FakeClock`, so waits and retries are asserted, never slept.
- **Hydration version**: `tests/query_versions.json` maps each `<kind>:<version>` to the hash of
  that kind's documents. A test fails when the current documents differ from the current
  version's entry; on pull requests, CI runs the base commit's copy of
  `scripts/check_query_lock.py` (the pull request's own copy where the base has none), which
  rejects an edited or removed entry, so a document change needs a new version.

---

## Sync Engine Tests: The Scenario Model

The engine's tests (redesign plan Step 3b-2a-2b) run the real source over a model of GitHub,
`tests/source/scenario.py`, instead of fixed recordings: a sync changes what it stores, so the next
run must see GitHub as the test left it.

- **State is GitHub's JSON**: each repository, pull request, and account is held as the JSON GitHub
  returns for it, every connection's nodes joined across pages. The replay asks the model for each
  unit when a request arrives (`Replay.provider`), so a response shows the state at that moment, and
  its `Date` is the test clock's reading. A repository, pull request, or node the model does not
  hold is answered `NOT_FOUND` (a missing repository makes an index or batch response's `repository`
  null), and so is an account it deleted or recorded as `NOT_FOUND`. What the model cannot say goes
  unanswered: an account it never held, a pull request it knows only from an index recording, a
  compare of a head no pull request has had or in a repository now gone, and the rate-limit
  readings. Every GraphQL response carries the replay's fixed `rateLimit` reading, so budget waits
  come only from faults: a primary-limit fault (an error of type `RATE_LIMITED`, or
  `x-ratelimit-remaining: 0`) with neither `retry-after` nor a reset header, after a response that
  carried the reading, waits for its `resetAt` (13:00 on the clock's default start day) while the
  clock reads earlier; any other rate-limit fault waits for its `retry-after` or the transport's
  fallback.
- **Pages follow GitHub's cursors**: the index's, comments', reviews', and review requests' name the
  page's last node, so a pull request gone between index pages makes the count disagree and the
  source rescan, as on GitHub; the other connections' name a position. A cursor the model neither
  recorded nor served names no page.
- **Changes**: `add_repository`, `add_account`, and `open_pull_request` copy recorded objects with
  fresh ids; `add_label` returns the `{id, name}` a pull request carries; and
  `node(connection, by=account)` copies a recorded node, made now, with its own ids, oid, git
  author, or path and the account it names (a bot's commit link reads `<login>[bot]`, as recorded).
  A pull request's `merge`, `close`, `reopen`, and `touch` move its times; `add` and `remove` change
  a connection and move `updatedAt`. A change to commits or files is a push: files change with a new
  commit, removing a commit rewrites every later one (as a force push does), the head is always the
  last commit, and every earlier head's compare still answers. `set`, `link`, `unlink`, and
  `rename_label` do not move `updatedAt`, as plan section 7 ("Change signal") measured for closing
  links, label renames, and author associations and plan 5.3 step 3 for marking a draft ready
  (converting to a draft moves it: `set` then `touch`). An issue keeps one id across the pull
  requests that link it. REST compare lists a pull request's commit nodes; Prebid.js#8858's recorded
  compare pages and GraphQL page hold its commits in two orders, so it refuses a push.
  `rename_repository` renames within the owner and keeps the old name resolving. `delete_account`
  makes lookups answer `NOT_FOUND` and nulls or drops every reference to the account and its forks;
  afterwards only a commit can name it (gap 90), and `restore_account` makes lookups find it again.
  `gone` removes a pull request or a repository. `open_pull_request` with a number the repository
  holds replaces that pull request, which is how a test builds a number stored under another
  `github_id`; a change made later through the replaced object reaches nothing.
- **A change GitHub refuses is refused**: a merge of a pull request that is not open or is a draft,
  a close of one that is not open, a reopen of one that is not closed, a repository added or renamed
  onto a name a live one has, and a `remove`, `unlink`, or `rename_label` that matches nothing each
  raise `ScenarioError` and change nothing. `set` takes any field, for a state a test builds on
  purpose.
- **During a run**: `scenario.after(operation, change, when=...)` applies a change right after the
  replay answers the next request of that operation that `when` also selects (one repository's
  request, a first page). The operations are `Resolve`, `RepositoryLabels`, `PullRequestIndex`,
  `PullRequestBatch`, `Overflow`, `UserLookup`, `RateLimit`, and `rest` for every REST request. It
  is a one-shot fault, so a change that never runs fails the test, and one that raises is the
  replay's problem; the first matching fault serves a request, so a change meant to follow a faulted
  response belongs in that fault's `respond`. Faults stack on the model as on the recordings.
- **Checked against the recordings**: `test_scenario.py` loads every recorded unit except the
  rate-limit readings into one model and requires each to re-render exactly (compare pages as the
  source's `ComparePage` reads them), and the source to read the model as it reads the recordings.
  Rendered units carry the recordings' stamps, so a changed document is refused until the recordings
  are made again and the model renders them. A continuation no recording covers (labels, closing
  issues, user-linked closing issues, review requests, assignees) goes unanswered.
- **Fixture**: `scenario` (`tests/conftest.py`) is an empty model on its own `FakeClock`, whose
  `advance` moves time between a test's steps; `async with scenario.source() as source` opens the
  real source over it, as `open_source` does over the recordings. Like the `replay` fixture, it
  fails a test with anything in `unanswered(replay)`: a request the replay could not answer (the
  model's own errors included) or a fault never used up. Objects and changes are made at the clock's
  reading, so an item hydrated less than `[sync].unsettled_minutes` after its last change is planned
  again by the next run; a test that checks a later plan advances the clock past that window first.
- **Engine cases**: `tests/sync/engine_support.py`'s `World` holds the scenario, a copy of the head
  template, and the `tracking.toml` entries a test adds; `World.sync()` runs the engine over them,
  first moving the clock past the unsettled window (`settle=False` keeps it). Each case checks the
  stored rows, the `sync_runs` row, the `repo_sync_state` rows the run wrote (`ended`), and the
  exit code. The `world` fixture fails a test that leaves an `AccountMissing` failure, except the
  one that fakes the writer's refusal.
- **Verify cases**: `tests/sync/test_verify.py` syncs a `World` with the engine, changes GitHub
  through the model or the stored rows in the test's copy of the database, and checks verify's
  classes, exit code, and requests in both modes. Its `verify` helper fails a case whose database
  file changed, so each case also shows that verify writes nothing; with `stored_only` it gives
  verify a source that fails the case when it is opened and fails a case that sent a request, and
  the cases of a verify that never starts run in both modes. Each child-count check states
  the parent and child rows it compared, equal to what the model holds, and fails on that
  database with one of its rows gone. A table of synthetic index entries holds the order of the
  classes (`first_class`), with dates GitHub does not give together where only `createdAt` is at
  the boundary.
- **Seeded runs**: `tests/sync/test_seeded_runs.py` gives each of a few fixed seeds a small world
  and five runs, with random changes through the model's methods and random clock gaps between
  them. After each run `tests/sync/expected_state.py` computes the database the plan requires from
  the model and from what earlier runs stored (D28's kept references, the 24-hour refresh, gap 90,
  a batch's lookups and sightings, in-place updates, step 7), never from the writer, and compares
  every table on every column except row ids (mapped to natural keys), the stamps taken from
  `Date` headers (compared as set or not), and the run counters. Each seed asserts the rules it
  was chosen to reach, so a driver change that loses coverage fails.

---

## CLI

`tests/test_cli_github.py` runs commands with typer's `CliRunner` and an 80-column console, the
width Rich uses when none of stdin, stdout, and stderr is a terminal and `COLUMNS` is unset, as
in CI, and replaces `common.open_source` with a `GitHubSource` over the replay; the fixture fails
a test that leaves a request unanswered or a fault unserved. `tests/conftest.py` unsets
`COLUMNS` and `LINES` before the CLI's consoles are built at import, and every variable
`Settings` reads before each test, so neither a terminal size nor a setting the developer's
shell exports changes a result.
`tests/test_cli_app.py` also runs the installed console script (`.venv/bin/ghactivity`) in a
subprocess, for exit codes and tracebacks outside `CliRunner`. `tests/test_cli_sync.py` runs
`ghactivity sync` both ways: in process, and through the installed package in an isolated child
interpreter (`python -I -c`) that puts the repository on `sys.path` to patch in the replay. Both
keep the command's `common.open_source` and `GitHubSource`, replacing their HTTP transport
(`client.build_github`) with the replay and `common.clock` with a `FakeClock`, so `--max-minutes`
reaches the transport as in a real run. A child that kills itself with SIGKILL after its third
committed item, under `subprocess.run(timeout=...)`, leaves its run `running` for a
`--break-lock` resume. Children whose stdout, or stdout and stderr, are a pipe with no reader, one
started with its stdout descriptor closed, and one whose stdout is a file at its RLIMIT_FSIZE exit
with the run's code. `tests/test_cli_verify.py` runs `ghactivity verify` in process over the
scenario model, syncing through the command first, and through the installed package over the
first-sync recordings: after go-gdpr's sync, with a closed stdout, and under a real SIGINT, for
which the child's transport gives the event loop a turn after each answer, as a connection does,
so the cancellation reaches verify at its next request.

---

## Running Tests

```bash
uv run pytest                                  # everything
uv run pytest tests/db -v                      # one directory
uv run pytest tests/db/test_views.py -k relationships
uv run pytest --junitxml="${TMPDIR:-/tmp}/junit.xml" \
  && uv run python scripts/check_junit.py "${TMPDIR:-/tmp}/junit.xml" --max-skipped 0
```

Two runs of the suite give the same outcome for every test (D40). CI compares a run in order
with one in reverse order under another hash seed:

```bash
PYTHONHASHSEED=1 uv run pytest --junitxml="${TMPDIR:-/tmp}/first.xml"
PYTHONHASHSEED=2 uv run pytest --reverse-order --junitxml="${TMPDIR:-/tmp}/second.xml"
uv run python scripts/check_junit.py "${TMPDIR:-/tmp}/first.xml" --max-skipped 0 \
  --same-as "${TMPDIR:-/tmp}/second.xml"
```

The comparison fails on each test whose outcome differs, or that only one run holds. A test
pytest reports twice (a failure, then a teardown error) has the outcome `error+failed`.

---

## CI/CD Integration

### Pre-commit Hooks

```bash
# Install hooks
uv run pre-commit install

# Runs automatically on commit:
# - ruff (lint + format) and mypy, from uv.lock
# - file checks and the type:ignore / noqa limits
# pytest is not a hook; run it before pushing.
```

### GitHub Actions

`.github/workflows/check.yml` runs on pull requests to `main` and pushes to `main`:

- `lint and types`: `uv lock --locked` (uv.lock matches pyproject.toml), then pre-commit over
  all files; on pull requests, the base commit's `scripts/check_query_lock.py` (the pull
  request's own copy where the base has none) against the hydration-version and schema-version
  locks.
- `tests (Python 3.12 / 3.13)`: pytest with JUnit output under `PYTHONHASHSEED=1`;
  `scripts/check_junit.py --max-skipped 0`, which fails unless at least one test ran and none
  failed, errored, or was skipped (pytest reports `xfail` as skipped, so an `xfail` also fails the
  job); pytest again with `--reverse-order` under `PYTHONHASHSEED=2`, and `check_junit.py --same-as`
  over the two reports; and `alembic upgrade head` plus `alembic check` on a fresh database.
- `built wheel`: builds the wheel with build dependencies hash-checked against
  `build-constraints.txt`, installs the `uv.lock` dependencies with hash checking and
  then the wheel into a new environment, runs `uv pip check`, and runs `scripts/wheel_smoke.py`
  and `ghactivity --help` from outside the checkout.

---

## Test Typing

Mypy runs on `src/`, `tests/`, and `scripts/`, with relaxed strictness for tests.

### Mypy Configuration

Tests run with relaxed mypy settings (see `pyproject.toml`):

```toml
[[tool.mypy.overrides]]
module = "tests.*"
disallow_untyped_defs = false
disallow_incomplete_defs = false
disallow_untyped_calls = false
disallow_any_generics = false
check_untyped_defs = true
warn_return_any = false
warn_unused_ignores = true
```

This allows flexibility for test-specific patterns (mocks, fixtures) while still catching type errors in test logic.

### Running Mypy on Tests

```bash
# Check tests (runs with relaxed settings)
uv run mypy tests/

# Check everything
uv run mypy src tests scripts

# Pre-commit runs mypy on src/, tests/, and scripts/
uv run pre-commit run mypy --all-files
```

```bash
uv run mypy src tests scripts                  # what the pre-commit hook runs
```

---

## Troubleshooting

### "Database is locked"

Build engines with `build_engine` (as the `test_engine` fixture does), which uses `NullPool` and
the application's connection settings, and close every `sqlite3` connection a test opens.

### Flaky Async Tests

Avoid timing-dependent assertions:
```python
# Bad - timing dependent
await asyncio.sleep(0.1)
assert task.done()

# Good - wait for completion
await asyncio.wait_for(task, timeout=1.0)
```
