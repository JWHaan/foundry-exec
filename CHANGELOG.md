# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [0.1.2] - 2026-12-11

Closes the last two findings in [`docs/APPLICATION_REVIEW.md`](docs/APPLICATION_REVIEW.md)
(R9, R10). Paper trading only.

### Fixed

- R9: filled orders caught up from earlier sessions are passed to `infer_fee`, so a fee
  on a late-recovered fill is inferred within its cap instead of leaving a cash break
  that suspended the engine at the next reconcile.
- R10: `AuditContext.positions` and `AuditContext.prices` hold only the symbols in the
  current chunk (`{i.symbol for i in chunk}`), so a custom auditor no longer receives the
  rest of the account. The new `held_outside_scope` field gives the count of held
  symbols left out.
- Gate: `max_turnover` accumulates across the session. Earlier claims in the same
  session count toward it unless the broker rejected them; before, each run started
  from zero.

### Changed

- A second run in the same session now has less turnover headroom than before, because
  the first run's orders count toward `max_turnover`.

### Performance

- `SQLiteClaimStore.latest_statuses` reads the latest status of many intents in one
  query and one connection. The ledger, the gate's session counts and the unsent-claim
  check use it instead of one query per intent. Other claim stores fall back to
  `latest_status`. The query uses SQLite's built-in JSON functions (`json_each`).

### Testing

- `broker_conformance` and `claimstore_conformance` use explicit checks instead of bare
  `assert`, so they still fail under `python -O`.

## [0.1.1] - 2026-12-11

Fixes eight of the ten findings in [`docs/APPLICATION_REVIEW.md`](docs/APPLICATION_REVIEW.md)
(R1 to R8), plus two storage issues. R9 and R10 are still open; see Known issues.
Paper trading only.

### Fixed

- R1: risk checks no longer count the proceeds of an exit that has not filled. An
  unconfirmed exit gives no net capacity or buying power to a later entry in the same
  batch.
- R2: overlapping commands can no longer overwrite the saved simulated account with an
  older copy. Reconcile never overwrites simulator history, and a stale save is refused.
- R3: an order mismatch found while catching up an earlier session is kept, fails
  preflight and suspends trading, instead of disappearing from the current verdict.
- R4: the execution gate sends only inside regular hours, checked at send time. Orders
  before the open, or after a close that passes while reviewers run, are not sent.
- R5: Alpaca quotes with fractional-second or nanosecond UTC timestamps are parsed
  instead of dropped. Naive or non-string timestamps are left out.
- R6: `status` is read-only. It never creates missing files or folders, and opens
  SQLite in read-only mode.
- R7: a failed claim write is fatal (exit 1) instead of reporting `traded` with exit 0.
  Targets with only stale quotes exit 4.
- R8: `check` and `preflight` no longer exit 0 on setups that `run` would reject,
  such as missing state, a missing strategy or an open break.
- Fill quantities are compared and stored as exact `Decimal`; the stores no longer cast
  to floating point.
- `commit_fills` is atomic: a failure part-way through a batch rolls back the whole
  batch. Concurrent state writers no longer hit `SQLITE_BUSY`.

### Known issues

- R9: a fill recovered late (its session's end-of-day reconcile was skipped) loses its
  fee, and the next reconcile can suspend the engine. The halt is conservative; resume
  it after checking the fee. Running `reconcile --end-of-day` every session avoids it.
- R10: a custom auditor called on a chunk of orders still receives every position and
  price in the account, not only those for its chunk. The built-in OpenAI-compatible
  reviewer sends only the orders.

### Documentation

- `docs/APPLICATION_REVIEW.md` and its offline replay, `python -m docs.review_replay`.
- README: the "Your own strategy" snippet runs as pasted, and the command line section
  says `run` trades only during US regular hours.

## [0.1.0] - 2026-12-10

First standalone release, split out of the
[Foundry case study](https://github.com/JWHaan/foundry-submission). Paper trading only.

### Added

- `foundry_exec.core`, standard library only: order gate, durable SQLite claim store
  (WAL, `BEGIN IMMEDIATE`), reconciliation guard, halt store, audit event log, session
  calendar, read-only strategy context and the `Engine` that runs them in order.
- Invariants, each with a named test: a durable claim is written before any broker
  call and never released; at most one send per intent, and an UNCERTAIN outcome is
  never retried; reconciliation pre-trade, post-trade and at end of day, where any break
  suspends and an unclaimed broker order kills; halts persist and only a named human
  clears them; the cash tolerance cannot be widened and fees and financing are only
  inferred within bounded caps; claims are scoped to their own session; failures are
  isolated per order; unknown broker statuses are classified from fill quantities; a
  strategy can never widen the tradable universe.
- Regression tests named after Foundry's incidents (2026-11-20, 2026-11-21,
  2026-11-23, 2026-11-27).
- `SimulatedBroker` with fault injection: lost replies, broker refusals, rogue orders,
  unreported fees, overnight financing, stale quotes, unknown statuses, read failures.
  Public test controls `fill(order_id, qty=None)` and `reject(order_id)`, and
  `export_state()` / `restore_state(data)` to keep a simulated account between runs.
- Reviewer hooks: `judge` before sizing (vetoes, gross scale 1.0/0.5/0.0, pause) and
  `auditor` after sizing (approve, shrink, reject), enforced by the gate, with
  conservative fallbacks and input chunking. The 40-item reviewer cap can be lowered
  (`review_cap`) but never raised. Auditor shrinks are reported in
  `SessionReport.shrunk` and in the audit log's `plan` event.
- Paper broker adapters: Alpaca (stdlib REST, paper host fixed) and Moomoo (MCP).
- Conformance suites for brokers and claim stores in `foundry_exec.testing`.
- Optional extras: `[pandas]` and `[polars]` loaders, `[openai]` OpenAI-compatible
  reviewer.
- `foundry-exec` command line: `demo`, `init`, `check`, `preflight`, `run [--dry-run]`,
  `reconcile [--end-of-day]`, `status`, `resume --by --reason`, configured by a TOML
  file, with documented exit codes.
- `examples/quickstart_simulated.py`: a deterministic simulated week with no keys.

### Fixed before release (review findings)

- One run at a time per state folder: `run_session` and `cancel` take an OS file lock
  on `state.sqlite.lock`; an overlapping run is `skipped` (exit 4).
- A halt raised by another process during a run stops every send not yet made.
- `Broker.snapshot(session)` now also reports orders created before the session that
  are still open; two new conformance checks
  (`snapshot_reports_open_orders_from_earlier_sessions`, `quote_time_is_the_brokers_own`)
  and a new harness hook `age_quote`.
- WORKING, PARTIAL and UNKNOWN_UNFILLED orders still open after their session closed
  are breaks.
- Fills missed in their own session are caught up from unsettled sessions; settled
  sessions are recorded in `state.sqlite`.
- The cash rounding allowance no longer grows with lifetime fill count: CLEAN
  reconciles record `rounding` checkpoints.
- Moomoo: a non-zero `ret_code` is a refusal only for allowlisted messages, otherwise
  UNCERTAIN; read exceptions are `BrokerError`; paging fails closed; market pinned to
  US (`100`). Alpaca: `calculated` is classified from fills.
- CLI: only `init` creates state; `check` and `reconcile` exit 3 while halted; exit 4
  for UNCERTAIN sends or an unavailable post-trade reconcile; every `[broker.*]` table
  is checked.
- Reviewers: judge input is scoped per chunk, a bare-string veto or non-text reason
  falls back to pause, and `max_input_chars` can only be lowered.
- The quickstart checks "claimed first" at the moment of each send and no longer uses
  `assert`, so it holds under `python -O`.

### Not verified live

- The Alpaca adapter has been tested only against a fake server, not a real paper
  account. The Moomoo adapter has been tested only against a fake MCP server.
- Platforms: Linux (Ubuntu) and macOS run the whole suite in CI. Windows file locking is
  experimental and untested.
