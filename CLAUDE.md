# GitHub Activity DB

A searchable data store for GitHub PR data from Prebid repositories.

Work follows [docs/redesign-plan.md](docs/redesign-plan.md), the plan of record: read it before
changing the schema, sync, or CI, and update its step status table when a step lands.

## Quick Reference

```bash
# Install & setup
uv sync --frozen --extra dev  # dev tools are an optional extra; plain `uv sync` removes them
uv run pre-commit install
cp .env.example .env  # Add GITHUB_TOKEN
uv run alembic upgrade head  # builds github_activity.local.db, the default DATABASE_URL (git-ignored)

# CLI (the github, sync, and verify commands need GITHUB_TOKEN="$(gh auth token)";
# `verify --stored-only` needs none)
uv run ghactivity --help
uv run ghactivity github rate-limit --all                          # Rate-limit pools
uv run ghactivity github test --pr 13481 --repo prebid/Prebid.js   # Resolve and hydrate one PR
uv run ghactivity sync --repo prebid/go-gdpr --dry-run             # Plan a sync, write nothing
uv run ghactivity sync --max-minutes 30                            # Sync into DATABASE_URL
uv run ghactivity verify --repo prebid/go-gdpr --report verify.json  # Check it against GitHub
uv run ghactivity verify --stored-only                             # Stored totals only; no request

# Checks (CI runs the same: .github/workflows/check.yml)
uv run pre-commit run --all-files  # ruff, mypy, file checks, quality gates
uv run pytest                      # CI also runs Python 3.12, `alembic check`, and a built wheel
# On pull requests, CI also runs scripts/check_query_lock.py (hydration- and schema-version locks)
```

## Documentation

| Document | Description |
|----------|-------------|
| [Redesign Plan](docs/redesign-plan.md) | Plan of record: decisions, target design, execution steps, evidence |
| [Data Dictionary](docs/data-dictionary.md) | Every table, view, and column at head, marked consumer or internal |
| [Database](docs/database.md) | Database files, connection settings, migrations and the rules for writing one |
| [Development](docs/development.md) | Setup, commands, configuration, troubleshooting |
| [Testing](docs/testing.md) | Evidence rules, test databases, recorded GitHub responses, CI |
| [Contributing](CONTRIBUTING.md) | Quality standards, code style, PR process |
| [Architecture](docs/architecture.md), [Data Model](docs/data-model.md) | History: the pipeline and schema Step 3a removed, kept until Step 7 |
| [Roadmap](docs/roadmap.md) | History of earlier phases; superseded by the redesign plan |

## Test Evidence

No mutation testing, under any name: the code under test and the checks are never changed, on disk
or in memory, to see whether a test notices. No false content is planted in the project's real files
or documents (the plan, a document, review material, a tracked lock or database) to see whether a
check or a reviewer catches it, and no reviewer or agent is scored on how many seeded flaws it
finds. Negative tests are expected: a test builds its own invalid or failing input on purpose (a
sample test that fails, an invalid configuration, a malformed or edited copy of a file or database
in its temporary directory, a test-only revision that raises, a stub or fake that raises, a recorded
GitHub response changed in memory) and feeds it to the unchanged code. Each test asserts the exact
result. Every check is tested on both sides, and its passing side states the exact count of the
rows, files, or values it compared, so it cannot pass on nothing. A fix comes with a regression test
that fails against the parent commit's code (redesign plan D39). See [Testing](docs/testing.md).

## Deterministic Tests

Tests are software that gives the same result every time (redesign plan D40). The same code gives
every test the same outcome on any machine, on any date, and in any run order: a test, and every
code path it runs, reads no wall clock (a fixed clock such as `FakeClock` stands in), reaches no
network (GitHub answers from recordings and stubs), uses no unseeded randomness, depends on no state
outside its own temporary directory, the repository, and the session's database template, and bounds
every wait with a timeout. A test exercises code and asserts on what the code returns, writes, or
exits with: where the code gives a structured value (an exit code, rows, parsed fields, an
exception's class and fields), the test asserts on it rather than on printed wording, and no test
checks the wording of a document. Where a test needs an input the code cannot easily be given, the
project builds software that produces it (a fake clock, the scenario model, the replay, a recorder
mode) or the test builds the input itself (D39); no test changes the project's real files. Evidence
is what software reproduces: an acceptance criterion names a test, a check, or a command whose
output shows it, and a search of text, a reading, or a review finds work to do but is never
acceptance. `tests/determinism.py` refuses network connections, host-name lookups, the real clocks,
and the unseeded random source in every test, `tests/test_suite_rules.py` enforces the rules it can
model in source, and `scripts/check_junit.py --same-as` compares two runs of the suite test by test
(Step 3b-2a-2d).

## Current Scope

**Implemented:**
- The tracked repositories listed in `src/github_activity_db/tracking.toml`
- GitHub source layer (`src/github_activity_db/source/`, redesign plan Step 2): resolve, PR index,
  batch hydration, user lookup, and rate-limit readings, with typed records of every field
  Step 3b-1 collects (`hydration_version` 2)
- The Step 3 schema (plan 5.1, without issues): migrations `33f8570f6540`, `94a52e4f1d57`
  (Step 3b-1, `schema_version` 2), and `2d2ba76b177c` (Step 3b-2a-2a: `sync_failures.last_run_id`),
  the row-level `v_*` consumer views, the data dictionary, and the schema-version lock with view
  digests
- CLI commands: `ghactivity github rate-limit` and `ghactivity github test`
- Sync planning (`src/github_activity_db/sync/`, Step 3b-2a-1): the snapshot reader, the planner
  of plan 5.3 step 3, and step 7's deletion functions, with `tracking.toml`'s `[coverage]` floor
  and `[sync]` settings
- The writer and run records (Step 3b-2a-2a): every write the sync makes, the run claim and lock,
  the close, and the head check, with `[automation]` and `[sync].accepted_failures`
- The sync engine (Step 3b-2a-2b-2, `sync/engine.py`): plan 5.3 steps 1-8 over the source, the
  planner, and the writer, and `--dry-run`
- `ghactivity sync` (Step 3b-2a-2c, `cli/sync.py`): the engine's run with the options of plan
  5.7; a run that never starts exits 1, and a run that starts exits with the engine's 0, 2, or 1
- Deterministic tests, with D39's negative tests (Step 3b-2a-2d, D39, D40): `tests/determinism.py`
  refuses network connections, host-name lookups, the real clocks, and the unseeded random source
  in every test; `tests/test_suite_rules.py`'s source rules; `scripts/check_junit.py --same-as`
  over a run in order and one reversed under another hash seed, in CI
- The interim scheduled sync (Step 6, D41, Phase 1): `.github/workflows/sync.yml` syncs the
  tracked public repositories every `SYNC_INTERVAL_HOURS` (repository variable, default 2) once
  `SYNC_ENABLED` is `true`, saves each run that closes with exit 0 or 2, from `main`, as
  `state-<UTC time>.db.gz` on release `db`, and
  replaces `dashboard-v2.db.gz` and starts the dashboard's Amplify build when every repository
  succeeded and verify passed (D44, below); `scripts/scheduled_sync.py` holds its file-reading
  steps. No migration may refuse a
  file that holds rows (5.1, gap 110): published snapshots hold them. Only the workflow's own
  token reads what is published; never upload a file a member's token synced (it would publish
  private organization memberships through `author_association`)
- `ghactivity verify`, version 1 (plan 5.4, D43; `sync/verify.py`, `cli/sync.py`): the database
  against a fresh index, read through the path a dry run takes (`engine.plan_run`); every class
  of 5.4 in its order, with the lookup by number; the child-count checks; unverified
  repositories; `--exact`; and a JSON `--report`. It writes nothing to the database and claims
  no run, and exits 0, 2, or 1 as 5.4 says. Its limits: no timeline lookup, so an `is_draft` or
  closing-link difference whose fresh `updatedAt` is before the boundary is `unchecked` and fails
  verify; the stored side is read once, before the first request; and a known failure is
  accepted by repository and number. `verify --stored-only` runs the head check, the lock check,
  and the child-count checks alone: no source is opened, no request is sent, and no token is
  needed; it exits 0, or 2 on a mismatch or a `--repo` entry no tracked stored repository is
  named like, and refuses `--exact` and `--max-minutes`
- Verify as a gate on the dashboard's copy (D44), in the scheduled sync's `sync` job, which
  cannot write: `verify --stored-only` on every run that is due and no dry run, and the full
  `verify --max-minutes 15` (not `--exact`) once a day, in a run that would otherwise replace the
  copy, when `scripts/scheduled_sync.py verify-due` says so: no passed one on record, a failed
  one since, 28 hours since the last passed one, or 20 hours and a run that started 02:00 up to
  06:00 UTC. The record is the workflow artifacts `verified` and `verify-failed` (30 days), read
  by `verify-record`; one that cannot be read makes the verify due. A check that fails holds the
  copy and turns the run red, and the state snapshot is still published

**Not implemented yet:** D37 in the sync (Step 3b-2a-3, D38), the REST sampler (Step 3b-2b-1),
the rest of `verify` (Step 3b-2b-2: the timeline lookup, 5.4's reads for each repository, an
accepted failure's error class and cause, the report's remaining fields, and the live
acceptance; `verify --db-only` is Step 6a), and the private repositories in the scheduled sync
(D41 Phase 2). No database is tracked in git: `github_activity.db`, the first-schema file of
2026-10-15, left it on 2026-12-01 with its guards and stays in git history (D46).

**Planned in the redesign plan:** D37 in the sync (Step 3b-2a-3), the REST sampler (Step
3b-2b-1), and the rest of verify (Step 3b-2b-2); GitHub Issues, closing-issue links, and
default-branch activity (Step 4); the full bootstrap (Step 5); the private repositories with a
GitHub App (D41 Phase 2) and the rest of Step 6.

**Out of Scope (Future):**
- Webhooks / real-time sync
- Web UI

## Tech Stack

| Component | Technology |
|-----------|------------|
| Runtime | Python 3.12+ |
| Database | SQLite + SQLAlchemy 2.0 + aiosqlite |
| Validation | Pydantic 2.0 |
| GitHub API | githubkit |
| CLI | typer + rich |
| Migrations | alembic |
| Package Manager | uv |

## Key Modules

### GitHub Source Layer (`source/`)
The only package that imports githubkit, and it imports neither SQLAlchemy nor `db/`
(`tests/test_import_boundaries.py`).
- `GitHubSource`: `async with` entry point for `resolve`, `index_pull_requests`,
  `hydrate_pull_requests`, `lookup_users`, and `rate_limits`
- `Transport`: the one place requests are sent: one in flight, budget per pool, failure classes
  (rate limited, timeout, server error, 401, 403), waits and retries; injectable `Clock`
- `PullRequestHydrator`: batches of 25, `node(id:)` overflow, REST compare above 250 commits,
  split on failure, one solo retry per failed item (none when its own request already failed
  alone); returns `Hydrated`, `Gone`, or `Failed` per distinct number
- `records.py` (public) and `models.py` (private, strict types); `errors.py` splits fatal,
  repository, and item errors
- Recorded fixtures: `scripts/record_fixtures.py` (see docs/testing.md)

### Sync (`sync/`)
- `read_snapshot`: the stored rows the planner compares, one fully fetched statement per table,
  never a server-side cursor (gap 77; `tests/test_server_side_cursors.py` scans `src/`)
- `plan`: a pure function over the snapshot, the attempted repositories (resolve labels and
  index), and `TrackingConfig`; returns the queue, batches, in-place updates, planner failures,
  and each completely indexed repository's in-coverage set
- `deletions.py`: step 7's candidates, the delete guard, and `--allow-deletions owner/name=N`
- `connection.py`: the writer's one connection, on which every statement runs inside
  `transaction()` (one `BEGIN IMMEDIATE`; given the run's id, it first checks the row is still
  `running`); a bare statement there would autobegin and keep the write lock. `open_reader` for
  reads that take no lock
- `writer.py`: repositories, in-place updates, items with D28's kept references, accounts and
  lookups, failures, step 7's deletions, and the prune; `runs.py`: the head check, claim, and close
- `engine.py`: `sync(options, open_source=, clock=)` runs 5.3 steps 1-8, or with `dry_run` steps
  1-3 writing nothing; every repository's step-8 outcome and the exit code come from one record of
  what happened to it, so the close, a dry run, and the report agree. A run that never starts
  raises before any `sync_runs` row; an interrupt closes the row `aborted` with 130 and is re-raised.
  `plan_run` is the dry run's steps 1-3 and step 7 candidates over a source its caller opened
- `verify.py`: `verify(options, open_source=, clock=)` reads the database once (the lock, each
  repository's sync state, the planner's snapshot, the child-count checks, the lock again), then
  GitHub through `plan_run`, and classes each difference with the first class of 5.4's order;
  it raises before any request when it never starts, and otherwise returns its result and
  writes `--report`

### Database (`db/`, `alembic/`)
- Databases are built only by `alembic upgrade head`; tests copy one session template
  (`tests/conftest.py`), and `metadata.create_all` appears only in the schema comparison test
- `alembic/env.py` runs an upgrade as one transaction with foreign keys off and checked, and
  refuses offline mode; `downgrade()` raises
- No database file is in git (D26, D46): `.gitignore` ignores every `*.db` without exception,
  the working database is `github_activity.local.db`, and the scheduled sync publishes on
  release `db`
- A migration changes `db/models.py`, `MIGRATION_REVISIONS` in `db/schema.py`,
  `docs/data-dictionary.md`, and `tests/schema_versions.json` together ("Writing a migration"
  in docs/database.md)
- Timestamps use `UtcDateTime` (`db/types.py`), which rejects naive datetimes

## Environment Variables

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GITHUB_TOKEN` | For `github` commands | - | GitHub token, for example `GITHUB_TOKEN="$(gh auth token)"` |
| `DATABASE_URL` | No | `sqlite+aiosqlite:///./github_activity.local.db` | Database connection; a git-ignored file, since no database is committed (D26, D46) |
| `LOG_LEVEL` | No | `INFO` | Logging level |
| `ENVIRONMENT` | No | `development` | App environment |
| `TRACKING_CONFIG_PATH` | No | packaged `tracking.toml` | Tracked repositories file to read instead |

## Type Safety Policy

This project enforces strict type safety through mypy strict mode and custom quality gates.

### Required Type Annotations

- All public functions must have type annotations
- All class attributes must have type annotations
- Use `from __future__ import annotations` for forward references

### `Any` Usage Guidelines

| Use Case | Allowed | Alternative |
|----------|---------|-------------|
| JSON/dict serialization | `dict[str, Any]` | N/A |
| Pydantic validators | `v: Any` | N/A |
| Log context | `**context: Any` | N/A |
| **Lazy initialization** | Use `T \| None` with TYPE_CHECKING |
| **Avoiding generics** | Use TYPE_CHECKING block |
| **Third-party without types** | Document reason, add stub or TYPE_CHECKING |

### `type: ignore` Policy

1. **Must include error code:** `# type: ignore[arg-type]`
2. **Must have justification comment** if not obvious
3. **Prefer fixing** the underlying type issue
4. **Enforced:** pre-commit fails above 5 in `src/`

### `noqa` Policy

1. **Centralize** in shared utility functions (e.g., `cli/common.py`)
2. **Document** why the rule doesn't apply
3. **Enforced:** pre-commit fails above 3 in `src/`

### Quality Gates

Pre-commit (run locally and by CI) fails on:
- more than 5 `type: ignore` comments in src/ (`# mypy:` inline configuration and
  `@no_type_check` count too)
- more than 3 `noqa` comments in src/ (file-level `# ruff: noqa` and `# flake8: noqa`,
  `# ruff: disable[...]` range suppressions, and the isort skip comments count too)
- a blanket `# noqa` without rule codes (ruff `PGH004`)
- new module-level type aliases to `Any` (`SomeName = Any`, `type SomeName = Any`, unions and
  `Optional`/`Annotated` forms; `scripts/check_any_aliases.py`); use TYPE_CHECKING instead
- files over 1000 KB anywhere in the repository, with no exemption (redesign plan D46)
- loguru calls with `%`-style placeholders (`scripts/check_log_placeholders.py`)

`scripts/count_suppressions.py` counts comment tokens and decorators in `.py` and `.pyi` files,
in the spellings its docstring lists; text inside strings is not counted. It refuses (exit 1) a
file it may read differently from ruff, such as any file with a non-UTF-8 coding declaration.

ruff and mypy run from `uv.lock` through `uv run --no-sync`, so local and CI versions match.
