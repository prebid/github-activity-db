# Development Guide

## Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager

## Quick Start

```bash
# Clone the repository
git clone https://github.com/prebid/github-activity-db.git
cd github-activity-db

# Install dependencies, including the dev extra (plain `uv sync` removes the dev tools)
uv sync --frozen --extra dev
uv run pre-commit install

# Copy environment template
cp .env.example .env
# Edit .env and add your GITHUB_TOKEN

# Run database migrations
uv run alembic upgrade head

# Verify installation
uv run ghactivity --version
```

## Environment Setup

### Environment Variables

Create a `.env` file (copy from `.env.example`):

```bash
# Required
GITHUB_TOKEN=ghp_your_token_here

# Optional (defaults shown)
DATABASE_URL=sqlite+aiosqlite:///./github_activity.local.db
LOG_LEVEL=INFO
ENVIRONMENT=development
```

### GitHub Token

Create a personal access token at https://github.com/settings/tokens with:
- `repo` scope (for private repos) OR
- `public_repo` scope (for public repos only)

## Common Commands

### Package Management

```bash
# Install all dependencies (including dev)
uv sync --all-extras

# Add a new dependency
uv add package-name

# Add a dev dependency (dev tools live in the `dev` optional extra)
uv add --optional dev package-name

# Update all dependencies
uv lock --upgrade
uv sync --extra dev

# Change the build backend: edit [build-system] requires in pyproject.toml, regenerate the
# hashed constraints the built-wheel CI job uses, copy the same pins into
# [tool.uv] build-constraint-dependencies, then run `uv lock`, which copies them into
# uv.lock for `uv sync --frozen` (tests/test_build_inputs.py checks that all four agree;
# CI runs `uv lock --locked`)
printf 'hatchling==<version>\neditables==<version>\n' | uv pip compile - --universal \
  --generate-hashes --python-version 3.12 -o build-constraints.txt
```

### CLI

```bash
# Show help
uv run ghactivity --help

# Show version
uv run ghactivity --version

# GitHub commands (they need GITHUB_TOKEN, for example GITHUB_TOKEN="$(gh auth token)")
uv run ghactivity github rate-limit           # GraphQL reading and the core and graphql pools
uv run ghactivity github rate-limit --all     # Every REST pool
uv run ghactivity github test --pr 13481 --repo prebid/Prebid.js  # Resolve and hydrate one PR
uv run ghactivity github test --pr 4343       # The first repository in tracking.toml

# Sync into DATABASE_URL (build it first with `uv run alembic upgrade head`)
uv run ghactivity sync --dry-run              # Resolve, index, and plan; write nothing
uv run ghactivity sync --repo prebid/go-gdpr  # Only this configured repository (repeatable)
uv run ghactivity sync --max-minutes 30       # Stop issuing requests after 30 minutes
uv run ghactivity sync --allow-deletions prebid/Prebid.js=40  # All candidates, if at most 40
uv run ghactivity sync --prune-untracked      # Delete repositories already untracked
uv run ghactivity sync --break-lock           # Mark a running sync aborted and claim the run

# Check DATABASE_URL against GitHub; writes nothing to the database (see "Verify" below)
uv run ghactivity verify                      # Every configured repository
uv run ghactivity verify --repo prebid/go-gdpr --exact --report verify.json
uv run ghactivity verify --stored-only        # Stored totals only: no request, no GITHUB_TOKEN
```

`ghactivity sync` follows [redesign plan](redesign-plan.md) 5.3: it exits 0 when every repository
indexed completely and nothing failed, 2 when something needs attention (an item or a repository
failed, an index was incomplete, deletions halted, a stored repository is untracked, or a prune
was refused), and 1 on a fatal error. A command line that never starts its work (a usage error,
an invalid `tracking.toml` or setting, a log file that cannot be opened, a missing token, a
missing or unmigrated database file, or another sync holding the lock) exits 1, before any
`sync_runs` row. A first Ctrl-C closes the run `aborted` and exits 130; a second one during that
close leaves the run `running`, for `--break-lock` or the stale-row rule (10 minutes past its
`--max-minutes` deadline) to recover. A report that cannot be printed (stdout a closed pipe, with
stderr on it too as with `2>&1 | head`, a write that fails as on a full disk, or an encoding
without one of its characters) leaves a line on stderr where stderr can take it, and the exit code
is the run's. When stderr cannot take what the process wrote to it (a closed pipe or a full disk:
the error of a command line that never starts, or `-v` debug logs), the interpreter fails its
flush at exit and exits 120 instead.

### Verify

`ghactivity verify [--repo OWNER/NAME]... [--exact] [--max-minutes N] [--report PATH]` checks the
database against a fresh index of GitHub, as of the sync it follows ([redesign plan](redesign-plan.md)
5.4; this is version 1, D43). It writes nothing to the database and claims no run. Run it after a
sync; `ghactivity verify --stored-only` runs only the checks that need no request (below).

```bash
export GITHUB_TOKEN="$(gh auth token)"
uv run ghactivity sync --repo prebid/go-gdpr
uv run ghactivity verify --repo prebid/go-gdpr --exact --report verify.json
```

It reads the database once, before its first request, then resolves and indexes each repository
as a dry run does and compares, by `github_id`, the stored pull requests with the fresh
in-coverage set: missing, extra, and stale items (`github_updated_at`, `state`, `is_draft`,
`author_association`, closing links). Each difference takes the first class that matches:

| Class | Meaning | Fails |
|-------|---------|-------|
| not synced | The repository's last sync failed, did not index it, or left it untracked, or it was never synced | `--exact` |
| known failure | The item has a `sync_failures` row | `--exact`, unless a `[sync].accepted_failures` entry names it |
| pending | The item has a `sync_pending` row from the repository's last run | `--exact` |
| halted deletion | A stored item outside the fresh set, in a repository whose deletions halted | `--exact` |
| drift | GitHub's `createdAt` or `updatedAt` is at or after the boundary, the repository's `last_index_started_at`; an `author_association` difference is counted apart, as association drift | never |
| removed since sync | A stored item the index no longer lists, whose number GitHub answers `NOT_FOUND` | `--exact` |
| unchecked | An `is_draft` or closing-link difference whose fresh `updatedAt` is before the boundary (version 1 reads no timeline), or a lookup by number GitHub did not answer | always |
| error | Anything else | always |

Stored child rows must also equal their stored totals (`pr_files` rows and `files_total`, and so on
for each child table, and `repo_labels` rows and `repositories.labels_total`); a mismatch fails
verify. A repository verify cannot resolve, index, or look up is unverified, which fails it too.

Exit codes: 0 when nothing failing occurred and no repository is unverified; 2 otherwise; 1 on a
fatal error, when `--max-minutes` is reached, or when no repository could be verified; 130 on
Ctrl-C. A verify that never starts exits 1 before any request and leaves `--report`'s path as it
was: a usage error, an invalid `tracking.toml`, a missing token, a missing or unmigrated database
file, a sync run holding the lock (a `running` row whose deadline is unset or less than 10
minutes past; verify never breaks a lock, `sync --break-lock` does), a sync that claims while
verify reads the database, a database error, or a report path that cannot be opened or that
names the database file.

The summary on stdout gives each class's count and one line for each repository that is not
clean. `--report PATH` writes the same as JSON (`"version": 1`): the mode (`"mode": "full"`), the
exit code, whether `--exact` was given, what failed (`failing`), each class's count and
pull-request numbers by repository (a
repository that is not synced is listed under `not_synced` even without a difference), each
repository's `last_run_id`, `last_outcome`, boundary, and per-class counts, each child-count
check's parent rows, child rows, and mismatches, the unverified repositories with their reasons,
and the GraphQL points, REST calls, and seconds verify spent. It is written on every exit after
the start, marked `"complete": false` with a `reason` when verify stopped early, and a report
that cannot be written at exit turns an exit 0 or 2 into 1.

`ghactivity verify --stored-only [--repo OWNER/NAME]... [--report PATH]` runs the head check, the
lock check, and the child-count checks, and nothing else: it opens no source, sends no request to
GitHub, and needs no `GITHUB_TOKEN`, so it compares nothing with GitHub and reports no class. It
exists so that a caller can run the full verify, which indexes every repository again, less often
than the sync. The scheduled sync is that caller: it runs the stored checks on every run and the
full verify once a day, as a gate on the dashboard's copy (redesign plan D44; "Scheduled Sync"
below).

- It exits 0 when every stored total equals its child rows and 2 on a mismatch. It never starts,
  and exits 1, for the causes above that need no request.
- `--exact` and `--max-minutes` do not apply and are refused as usage errors (exit 1).
- Without `--repo` it checks every stored repository. With `--repo` it checks the tracked stored
  repository each entry names, ignoring case: it resolves nothing, so it knows a repository only
  by the name it is stored under. An entry that names none (one never synced, one a sync marked
  untracked, or one GitHub renamed, which is stored under its new name) is reported as
  unverified and makes the exit 2.
- The summary says that only the stored checks ran, and the report holds `"mode": "stored_only"`,
  every class at zero, and no repository except an unverified `--repo` entry.

### Code Quality

```bash
# Type checking (strict mode for src/, relaxed for tests/)
uv run mypy src/
uv run mypy tests/  # Runs with relaxed settings
uv run mypy src tests scripts  # Check everything (what the pre-commit hook runs)

# Linting
uv run ruff check src/ tests/

# Auto-fix lint issues
uv run ruff check --fix src/ tests/

# Formatting
uv run ruff format src/ tests/

# Check formatting without changes
uv run ruff format --check src/ tests/

# Run all pre-commit checks
uv run pre-commit run --all-files
```

### Quality Metrics

The project maintains strict quality standards with automated enforcement:

| Metric | Target | Enforcement |
|--------|--------|-------------|
| `type: ignore` comments in src/ | ≤5 | Pre-commit blocks |
| `noqa` comments in src/ | ≤3 | Pre-commit blocks |
| `Any` type aliases | 0 | Pre-commit blocks |
| Mypy errors | 0 | Pre-commit blocks |

```bash
# Check current quality metrics (the spellings it counts are listed in the script's docstring)
uv run python scripts/count_suppressions.py src --max-type-ignore 5 --max-noqa 3
```

### Testing

For comprehensive testing documentation (philosophy, patterns, coverage goals), see **[Testing Guide](testing.md)**.

```bash
# Run all tests
uv run pytest

# Run with coverage
uv run pytest --cov=src/github_activity_db --cov-report=term-missing

# Run specific test file
uv run pytest tests/db/test_schema.py -v

# Run tests matching a pattern
uv run pytest -k "test_pr"
```

### Database

```bash
# Check current migration
uv run alembic current

# Apply all migrations
uv run alembic upgrade head

# Generate a migration to start from; then follow "Writing a migration" in docs/database.md
uv run alembic revision --autogenerate -m "description"

# View migration history
uv run alembic history
```

Migrations are never downgraded (`downgrade()` raises), and `alembic upgrade` refuses the
tracked `github_activity.db` ([database.md](database.md)). Every `alembic` command that connects,
`current` and `check` included, takes the database's write lock, so it waits up to 5 seconds
while another connection, such as a running sync, holds the file, and then fails with "database
is locked". Each one also checks the file's foreign keys before it commits, so a file holding a
violation fails every command until it is repaired or rebuilt.

## Pre-commit Hooks

Install pre-commit hooks for automatic code quality checks:

```bash
# Install hooks
uv run pre-commit install

# Run on all files manually
uv run pre-commit run --all-files

# Run specific hook
uv run pre-commit run mypy --all-files
```

### Configured Hooks

| Hook | Purpose |
|------|---------|
| `trailing-whitespace` | Remove trailing whitespace |
| `end-of-file-fixer` | Ensure newline at end of files |
| `check-yaml` / `check-toml` | Validate config files |
| `check-added-large-files` | Block files >1MB |
| `check-merge-conflict` | Block merge conflict markers |
| `detect-private-key` | Block private keys |
| `ruff-check` | Linting with auto-fix (ruff from `uv.lock`) |
| `ruff-format` | Code formatting (ruff from `uv.lock`) |
| `mypy` | Type checking of src/, tests/, and scripts/ (mypy from `uv.lock`) |
| `suppression-caps` | Fail above 5 `type: ignore` or 3 `noqa` comments in src/ (`scripts/count_suppressions.py`) |
| `tracked-db-rollback-journal` | `github_activity.db` stays in rollback-journal mode (`scripts/check_db_journal.py`, D20) |
| `tracked-db-frozen` | `github_activity.db` keeps its pinned pre-Step-3 content (`scripts/check_frozen_db.py`, D26) |
| `tracked-db-no-sidecar` | No journal, WAL, or shared-memory file of `github_activity.db` is committed |
| `prevent-any-aliases` | Block `TypeName = Any` patterns |
| `log-placeholders` | loguru messages use `{}` placeholders, not `%` (`scripts/check_log_placeholders.py`) |

ruff and mypy run through `uv run --no-sync`, so hooks never change the environment; run
`uv sync --frozen --extra dev` first.

### Continuous Integration

`.github/workflows/check.yml` runs on pull requests to `main` and pushes to `main`:

- `uv lock --locked` (uv.lock matches pyproject.toml), then pre-commit over all files;
- on pull requests, the base commit's `scripts/check_query_lock.py` (the pull request's own copy
  where the base has none), which fails when an entry of `tests/query_versions.json` was edited
  or removed, or an entry of `tests/schema_versions.json`, a pair of one, or a view digest of
  one, was removed or the digest changed, or pairs or views were added to an entry that is not
  the newest; a lock it cannot read as its rule expects (a malformed entry or digest, or a key
  listed twice) also fails the step;
- pytest on Python 3.12 and 3.13, then `scripts/check_junit.py --max-skipped 0`, which fails unless
  at least one test ran and none failed, errored, or was skipped (pytest reports `xfail` as
  skipped); then pytest again with the tests in reverse order under another `PYTHONHASHSEED`, and
  `check_junit.py --same-as`, which fails on each test whose outcome differs between the two runs;
- `alembic upgrade head` plus `alembic check` against a fresh database;
- a built wheel (build dependencies hash-checked against `build-constraints.txt`), installed
  into a new environment after the `uv.lock` dependencies (with hash checking, then
  `uv pip check`) and run from outside the checkout (`scripts/wheel_smoke.py`,
  `ghactivity --help`).

### Scheduled Sync

`.github/workflows/sync.yml` is the interim scheduled sync (redesign plan D41; Step 6, "Interim
scheduled sync"). It keeps release `db` current for the dashboard:

- `state-<UTC time the run started>.db.gz`: the database after each run that closed with exit 0 or 2, the newest
  6 kept (D45). Each run starts from the newest; a release without one fails the run. The publish job
  decides what to delete from the release itself, never from the sync job's output.
- `dashboard-v2.db.gz`: the dashboard's copy, replaced only when every synced repository succeeded
  (`complete`, with no item failure outside `accepted_failures`), no tracked repository was left
  unsynced, the schema version is 2, and verify passed ("Verify in the scheduled sync" below). The
  dashboard's Amplify build downloads it.

From D41's rebuild on (the redesign plan's Step 6, "Interim scheduled sync", rollout steps 1-2),
everything on the release is read with the workflow's own token, so `author_association` is the
public view. Never upload a file synced with your own token: a member's token reads private
organization memberships as `MEMBER`, and a world-readable asset would publish them.

Settings (repository Settings, Secrets and variables, Actions):

| Name | Kind | Meaning |
|------|------|---------|
| `SYNC_ENABLED` | variable | `true` (in any case) turns on the hourly schedule; anything else and scheduled runs do nothing |
| `SYNC_INTERVAL_HOURS` | variable | Hours between syncs, 1 to 168 (default 2); a run 30 minutes early still counts |
| `AMPLIFY_WEBHOOK_URL` | secret | The Amplify incoming webhook for the dashboard's `main` branch; a run that replaces the dashboard's copy fails without it |

A manual run (Actions, sync, Run workflow) always syncs, publishes only from `main`, and takes
`dry_run` (plan only), `allow_deletions` (one `OWNER/NAME=N` for the delete guard), and
`prune_untracked` (delete the stored repositories already marked untracked). The sync runs on a
copy of `tracking.toml` without the private repositories (`SKIP` in the workflow) and with no
`--repo`, so a repository dropped from `tracking.toml` is marked untracked and turns each run red
until a run with `prune_untracked` deletes its rows. Scheduled runs and manual runs share one
concurrency group: a new run waits for a running one and replaces a pending one, so a manual run
queued behind a long run can be replaced by the next hourly run.

To roll back:

1. Set `SYNC_ENABLED` to anything but `true`, and wait for any running run to finish, so no run
   publishes a newer state from the data being rolled back.
2. Delete the newer `state-*` assets from the release: the next run starts from the newest one
   left.
3. To roll back the dashboard's copy too, delete `dashboard-v2.db.gz` and any
   `dashboard-v2.db.gz.new`, upload the chosen state snapshot as `dashboard-v2.db.gz`, and start
   an Amplify build.
4. Set `SYNC_ENABLED` back to `true`.

The `report` job is red when a run that was due exited 2, held the dashboard's copy, or
published nothing. When the copy was held, its message names the step of the `sync` job to read:
the check step, the stored checks step, or the verify step.

When the check step holds the dashboard's copy, its `dashboard copy held:` lines name each
repository and its outcome. Every repository the sync covers can hold it, the 10 the dashboard
does not show included. The dashboard carries no stale-data warning (redesign plan D43): a held
copy shows here, as a red run.

- A failed item (`complete, with failed items`) is retried by the next run. If it fails the same
  way every run, add a `[sync].accepted_failures` entry for it to `tracking.toml` and merge it to
  `main`. Do not add one that names a skipped private repository: the public copy of
  `tracking.toml` then fails to load, and every run stops until the entry is removed.
- A time-limited run (`time_limited`, or `incomplete_index` at the deadline) holds the copy until
  a later run finishes the catch-up; nothing needs doing.
- `failed` or `never synced` for one repository, or `stored and tracked, not synced by this run`,
  needs the run's log: a renamed repository, for example, holds the copy until `tracking.toml`
  names it.

#### Verify in the scheduled sync

Verify gates the dashboard's copy, never the state snapshot (redesign plan D44): a check that
fails holds the copy for that run and turns the run red, and the state is still saved and
published, because the sync's progress is real. Both parts run in the `sync` job, which cannot
write to the repository; a dry run and a run that is not due run neither.

- **The stored checks**, on every run: `ghactivity verify --stored-only` (about a second, no
  request, no token).
- **The full verify**, once a day: `ghactivity verify --max-minutes 15`, without `--exact`, with
  the sync's token and configuration (about 360 GraphQL points and 4 minutes on 2026-12-01). It
  runs only in a run that would otherwise replace the dashboard's copy (the check step and the
  stored checks passed), and only when it is due.

The step "Is the full verify due" prints `verify=true` or `verify=false` and the rule that
decided, read at the run's start:

| `reason` | Verify | Meaning |
|----------|--------|---------|
| `no_passed_record` | due | No full verify that passed is on record, or the record could not be read (the step before warns) |
| `failed_since_passed` | due | A full verify failed after the last one that passed |
| `28_hours_since_passed` | due | The last one that passed is 28 hours old or more |
| `20_hours_since_passed_at_night` | due | It is 20 hours old or more, and the run started in the night window, 02:00 up to 06:00 UTC |
| `record_after_now` | due | The record is dated after the run's start, so its age cannot be read |
| `under_20_hours_since_passed` | not due | It is less than 20 hours old |
| `outside_the_night_window` | not due | It is 20 hours old or more and less than 28, and the run started outside the window |

The night window is `VERIFY_NIGHT_START_HOUR` and `VERIFY_NIGHT_HOURS` in the workflow's `env:`:
the four hours with the least pull request activity in the tracked repositories (D44).

The record is the runs' artifacts, kept 30 days: a full verify that passed leaves the artifact
`verified`, and one that failed leaves `verify-failed`, each holding its report, `verify.json`.
A run reads the newest of each that comes from a run on this repository's `main`, so a manual
run from another branch can run the full verify, and its artifact changes nothing; nor does an
artifact of either name that a pull request's workflow uploads, a fork's `main` included.

When the stored checks hold the copy (`see the stored checks step`):

- Exit 2 is a child-count mismatch: a stored total that differs from its stored child rows. The
  step's log lists each one (`Child count <check>: <repository>#<number>: rows N, <total> M`).
  The checks run again on every run, so the copy stays held until the stored rows agree again;
  a sync that hydrates the item rewrites its child rows and totals.
- Exit 1 means the checks never started (for example, the file is not at the migration head, or
  a sync run still holds the lock) or their report could not be written; the step's log says
  which.

When the full verify holds the copy (`see the verify step`):

1. Read the report. On the run's page, download the artifact `verify-failed`, or:

   ```bash
   gh run download RUN_ID --repo prebid/github-activity-db --name verify-failed --dir verify-failed
   ```

   In `verify.json`, `exit_code` is verify's exit and `failing` names what failed it: classes,
   `child_counts`, or `unverified`. `classes.<class>.items` lists the pull requests of a class
   by repository, `unverified` each repository verify could not check with its reason, and
   `child_counts.<check>.mismatches` each mismatch. `"complete": false` with a `reason` is a
   verify that stopped early (exit 1): `timeout: the --max-minutes deadline was reached`, or a
   fatal error. A `no-report.txt` in place of `verify.json` is a verify that never started; the
   Verify step's log says why. "Verify" above explains each class.
2. Nothing needs re-running: after a failure the full verify is due on the next run that would
   replace the copy, at any hour, and on every such run until one passes. `unchecked` items (a
   closing link or draft state GitHub changed without moving `updatedAt`) clear once a sync
   stores the change. A failure that repeats with the same items needs the cause fixed first.
3. To have the copy sooner, start a manual run from `main` (Actions, sync, Run workflow). "Re-run
   failed jobs" on the red run re-runs only `report`, which fails again.

A manual run does not force the full verify: it runs when the rule says it is due.

Rebuilding from an empty database (done once, in D41's rollout, and again only if every state
snapshot must be replaced):

1. Unset `SYNC_ENABLED` and wait for any running run to finish.
2. Delete every `state-*` asset and the dashboard's copy. Until a run publishes a new copy, every
   dashboard build fails to download it; set the dashboard's Amplify variable
   `DASHBOARD_SKIP_ACTIVITY_DOWNLOAD=true` if it must deploy meanwhile (it then ships its
   committed data).
3. Upload an empty database as the first state snapshot, named for the current UTC time (below).
4. Run by hand, or set `SYNC_ENABLED=true` with `SYNC_INTERVAL_HOURS=1`, until a run publishes the
   copy (about 5 to 7 runs at the workflow token's budget). Check the first published state's
   `author_association` before the second run.
5. Set `SYNC_ENABLED=true` (if it is not), `SYNC_INTERVAL_HOURS` back to 4 (D42), and remove
   `DASHBOARD_SKIP_ACTIVITY_DOWNLOAD` if step 2 set it: a stopped schedule turns nothing red.

```bash
mkdir -p rebuild/out && DATABASE_URL=sqlite+aiosqlite:///./rebuild/activity.db uv run alembic upgrade head
uv run python scripts/scheduled_sync.py snapshot rebuild/activity.db "rebuild/out/state-$(date -u +%Y%m%dT%H%M%SZ).db.gz"
```

To run a step of the workflow locally:

```bash
uv run python scripts/scheduled_sync.py public-config --skip prebid/prebid-agent-skills prebid/repo-activity-dashboard prebid/prebidjs-releaser prebid/automation-testing prebid/pbs-review-tooling --out tracking.public.toml
# check takes every repository the run synced, as public-config printed them:
uv run python scripts/scheduled_sync.py check work/activity.db --after-run 1 --sync-exit 0 --dashboard-version 2 $(printf -- '--repo %s ' prebid/go-gdpr prebid/openrtb)
mkdir -p out && uv run python scripts/scheduled_sync.py snapshot work/activity.db out/state-20261108T141700Z.db.gz
# The verify gate: the stored checks, then the record of the full verify and whether it is due.
DATABASE_URL=sqlite+aiosqlite:///./work/activity.db uv run ghactivity verify --stored-only --report verify-stored.json
gh api --paginate --slurp "repos/prebid/github-activity-db/actions/artifacts?name=verified&per_page=100" > verified.json
gh api --paginate --slurp "repos/prebid/github-activity-db/actions/artifacts?name=verify-failed&per_page=100" > verify-failed.json
uv run python scripts/scheduled_sync.py verify-record --passed verified.json --failed verify-failed.json
uv run python scripts/scheduled_sync.py verify-due --last-passed 2026-11-30T03:31:07Z --last-failed "" --now 2026-12-01T03:17:00Z --night-start-hour 2 --night-hours 4
```

## Project Configuration

All configuration is in `pyproject.toml`:

### Ruff (Linting)

```toml
[tool.ruff]
target-version = "py312"
line-length = 100

[tool.ruff.lint]
select = ["E", "W", "F", "I", "B", "C4", "UP", "ASYNC", "S", "PTH", "RUF"]
```

### Mypy (Type Checking)

```toml
[tool.mypy]
python_version = "3.12"
strict = true
plugins = ["pydantic.mypy"]
```

### Pytest

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
asyncio_mode = "auto"
```

## Directory Structure

```
src/github_activity_db/
├── __init__.py          # Package version
├── config.py            # Settings (pydantic-settings)
├── logging.py           # loguru setup
├── tracking.py          # tracking.toml loading and validation
├── tracking.toml        # Tracked repositories, coverage floor, sync settings; packaged (D21)
├── cli/
│   ├── app.py           # Typer application, global flags, exit codes
│   ├── common.py        # Shared helpers (consoles, token, repository argument)
│   ├── github.py        # `github rate-limit` and `github test`
│   └── sync.py          # `sync` and `verify`
├── db/
│   ├── engine.py        # Async engine and sessions
│   ├── models.py        # SQLAlchemy models of the head schema
│   ├── schema.py        # SCHEMA_VERSION and the migration revision ids
│   └── types.py         # UtcDateTime
├── source/              # GitHub source layer: the only package that imports githubkit
└── sync/                # Snapshot reader, planner, deletions, writer, run records, the engine, and verify

alembic/
├── env.py               # One transaction per upgrade; refusals (docs/database.md)
└── versions/            # The migration chain

tests/
├── conftest.py          # Session template database built by `alembic upgrade head`
├── db/                  # Migrations, schema comparison, views, timestamp type, tracked file
├── source/              # Source layer against recorded GitHub responses
├── sync/                # Planner, deletions, and writer over seeded databases; the engine and verify over the scenario model
├── fixtures/history/    # Repository files as earlier commits hold them
├── fixtures/source/     # Recorded and synthetic GitHub responses
├── data_dictionary.py   # Reader for docs/data-dictionary.md
├── query_versions.json  # Hydration-version lock
├── schema_versions.json # Schema-version lock
└── test_*.py            # CLI, settings, logging, scripts, and quality gates
```

## Adding New Features

### 1. New Database Model

1. Add the model to `src/github_activity_db/db/models.py` and export it from
   `src/github_activity_db/db/__init__.py`
2. Write the migration as "Writing a migration" in [database.md](database.md) describes, and
   add its revision id to `MIGRATION_REVISIONS` in `db/schema.py`
3. Add the table to [data-dictionary.md](data-dictionary.md), and its consumer columns (and the
   digest of any view the migration creates) to `tests/schema_versions.json`

### 2. New CLI Command

1. Create command file in `src/github_activity_db/cli/`
2. Register in `src/github_activity_db/cli/app.py`
3. Add tests in `tests/test_cli_<group>.py`; commands that call GitHub get their client from
   `common.open_source`. Tests answer it from the recorded-response replay, either by replacing
   `common.open_source` (`tests/test_cli_github.py`) or by replacing only the HTTP transport
   through `client.build_github` (`tests/test_cli_sync.py`)

**CLI Async Pattern:**

All CLI commands use `run_async_command()` from `cli/common.py` for unified async execution:

```python
from github_activity_db.cli import common
from github_activity_db.source import RateLimits

@app.command()
def my_command() -> None:
    """Command description."""
    token = common.github_token()

    async def _impl() -> RateLimits:
        async with common.open_source(token) as source:
            return await source.rate_limits()

    result = common.run_async_command(_impl())
    common.console.print(f"GraphQL remaining: {result.graphql_remaining}")
```

This pattern provides:
- Clean event loop management via `asyncio.run()`
- Unified error handling with user-friendly messages
- Automatic `typer.Exit(1)` on exceptions

## Troubleshooting

### "greenlet library is required"

```bash
uv add greenlet
```

### Alembic can't find models

`alembic/env.py` imports `Base` from `github_activity_db.db.models` and passes `Base.metadata`
to `context.configure()` as `target_metadata`, so `alembic check` and autogenerate compare the
tables `db/models.py` defines.

### SQLite "database is locked"

This can happen with concurrent access. Create engines with `build_engine` from
`github_activity_db.db.engine`, which uses `NullPool` and sets a 30 s busy timeout and foreign keys
on every connection. It does not set the journal mode (redesign plan D20); `scripts/check_db_journal.py`
checks the tracked file:
```python
engine = build_engine(url)
```
