# Foundry Exec: application review

**Decision: keep the offline teaching/demo path; fix the execution and persistence boundaries before recommending unattended paper sessions.** The strongest guarantee is narrow and valuable: a durable claim wins before a particular intent is sent. That is not the same as guaranteeing a safe resulting portfolio, a coherent saved simulator, or a truthful success signal. Three separate replays ended with a clean verdict or exit 0 despite one of those properties being false.

Reviewed `main` at `b62e3c1` on 2026-12-11. Relative paths and line numbers refer to that revision. Runtime code is identical to the `v0.1.0` tag; the intervening changes are to the README. This is a review, not a patch to the application.

> **Status:** R1 to R8 are fixed in v0.1.1 and R9 and R10 in v0.1.2, each with a
> regression test in `tests/invariants/`. The findings below describe `b62e3c1` (v0.1.0
> runtime) and are kept as written; see [CHANGELOG.md](../CHANGELOG.md).

## Ranked findings

P0 = stop all use now for demonstrated critical/uncontained impact; P1 = fix before unattended use of the affected path; P2 = material reliability, recovery or usability defect with bounded impact; P3 = maintenance improvement. **No P0 established.** The shipped adapters are paper-only; no live account, actual loss or production incident is asserted. P1 does not mean speculative: the outcomes below were reproduced locally.

| Rank | Severity | What happened | Affected surface | Status |
|---|---|---|---|---|
| R1 | P1 | A failed exit financed an entry in the risk calculation, but not at the broker. A 5% cap became 7.96%. | Every broker; dependent multi-order batches | Fixed in 0.1.1 |
| R2 | P1 | A reconcile restored an older simulator image over three committed paper orders. | Default CLI simulator, overlapping commands | Fixed in 0.1.1 |
| R3 | P1 | Catch-up detected an inconsistent historical order; the current run still traded and reported clean. | All adapters; missed EOD / late historical corrections | Fixed in 0.1.1 |
| R4 | P1 | Orders went out at 08:00 ET and after a review finished at 16:01 ET. | CLI and SDK session admission | Fixed in 0.1.1 |
| R5 | P1 | Alpaca silently discarded valid fractional-second UTC quotes. | Alpaca quote-based valuation and execution | Fixed in 0.1.1 |
| R6 | P1 | Read-only `status` silently created an empty claims database in a partial state folder. | Operators inspecting/restoring state; subsequent engine commands | Fixed in 0.1.1 |
| R7 | P1 | Zero successful claim writes produced `traded`, zero sends, exit 0. Stale target quotes also produced exit 0. | Schedulers, monitoring, Python consumers | Fixed in 0.1.1 |
| R8 | P2 | `check` or `preflight` signalled success on setups `run` immediately rejected. | Onboarding and readiness probes | Fixed in 0.1.1 |
| R9 | P2 | Catch-up recovered a fill, lost its eligible fee evidence, and suspended the next day. | Accounts with late fills and per-order fees | Fixed in 0.1.2 |
| R10 | P2 | A one-order audit chunk still received the rest of the account's positions and prices. | Custom auditor callbacks; not the built-in model request | Fixed in 0.1.2 |

**Repeat the evidence:** from this **source checkout**, run `python -m docs.review_replay` with Python 3.11+. The [replay](review_replay.py) uses the existing test fixtures, real engine/SQLite code, private temporary directories, fixed clocks and fake brokers. It takes no credentials or configuration. It prints observations, not assertions that a defect should exist. R2 controls the interleaving, R3 supplies a discrepant historical read, and R7 injects a claim-store write error. They are deterministic fault cases, not estimates of production frequency.

### R1. Risk checks spend the proceeds of an exit that has not filled

**Status: fixed in v0.1.1** (`test_p1_1_*`).

- **Replay `exposure`:** start with $96,000 cash and 80 AAA at $50; cap gross and net at 5%, target 4% BBB and omit AAA (sell it). Refuse the AAA sale. The BBB purchase fills. Marked gross is $7,960 against $100,000 starting equity; both reconciles say `clean`.
- **Fault:** [`gate.py:301-345`](../foundry_exec/core/gate.py#L301) approves exits first and advances `held = after` on *approval*. Pricing can subsequently withhold that exit, and execution deliberately continues after a refusal. [`engine.py:713-716,755-766`](../foundry_exec/core/engine.py#L713) never revisits dependent approvals. Reconciliation correctly accounts for what filled; it is not another portfolio risk check.
- **Blast radius / repair:** rotating or hedged books on any adapter, even if the broker reports perfectly. Preserve isolation for independent orders; do not credit unconfirmed reductions against new risk. Either require a confirmed fill and replan, or approve only subsets whose independent fills stay within limits. Gate a release on rejection, partial fill and withheld-exit cases; the dependent BBB order must wait, not just generate a warning afterwards.

### R2. The CLI lock ends before the simulated account is durable

**Status: fixed in v0.1.1** (`test_p1_2_*`).

- **Replay `simulated_persistence`:** pause an older `reconcile` just before persistence; let a normal `run` finish and save three orders; finish the older command. Both exit 0. The JSON now contains zero orders. The next reconcile exits 3. This serializes one legal overlap at the save boundary; it doesn't depend on a lucky thread schedule.
- **Fault:** [`cli.py:292-313`](../foundry_exec/cli.py#L292) loads the broker before `run_session` takes the lock, saves after it releases the lock, and saves on reconcile too. [`config.py:351-359`](../foundry_exec/config.py#L351) atomically replaces a file, not the whole read/modify/save operation. Even a skipped non-dry run reaches persistence. The claims and fills remain in SQLite; the broker history rolls back independently.
- **Blast radius / repair:** the default persistent simulator and any analysis based on that account. External paper adapters do not use the JSON writer. Make one component own simulated load, expiry, changes and durable commit, with locking or versioned compare-and-swap. A skipped run or observer must not publish stale state. Also specify recovery if the process stops between ledger and simulator commits; moving a lock alone does not provide crash atomicity. Acceptance: both command orderings preserve the new account, or return explicit contention without writing.

### R3. Yesterday's order mismatch can disappear from today's verdict

**Status: fixed in v0.1.1** (`test_p1_3_*`).

- **Replay `catch_up`:** Monday's order rests, then is rejected unfilled. On Tuesday the history fixture returns a different quantity for that same rejected order. Checking Monday's snapshot yields `suspend / order_orphan`; Tuesday's engine, using that same read for catch-up, sends a new order, reports `pre-trade clean`, and remains `ACTIVE`.
- **Fault:** [`engine.py:330-351`](../foundry_exec/core/engine.py#L330) extracts fills and *unmatched* order IDs, but drops matched-order integrity breaks from [`recon.py:312-322`](../foundry_exec/core/recon.py#L312). Refusing to mark the old date settled is not the same as stopping today's run. With no cash or position delta, the present-day snapshot cannot rediscover the problem.
- **Blast radius / repair:** restart or late-EOD processing for any broker. Classify historical evidence: carry order-specific integrity failures, not historical account-wide cash/position discrepancies blindly (historical order windows are paired with **current** balances). Combine severity before admitting new risk. Acceptance: the fixture suspends before strategy/send, names the old date and order, and preflight predicts the same verdict without writing.

### R4. The engine checks "not closed", not "may send now"

**Status: fixed in v0.1.1** (`test_p1_4_*`).

- **Replay `hours`:** Monday 08:00 ET: preflight OK, run `traded`. Start at 15:59 and advance the clock two minutes during the judge: all three sends occur at 16:01. The quotes are still within their age limit. These are sends, not a claim about whether a real exchange would fill immediately.
- **Fault:** [`calendar.py:57-70`](../foundry_exec/core/calendar.py#L57) distinguishes `is_open` from `is_closed`; [`engine.py:450-458,563-577`](../foundry_exec/core/engine.py#L450) uses the latter and [`engine.py:558-561`](../foundry_exec/core/engine.py#L558) rechecks only the halt before each claim. [README:503-508](../README.md#L503) promises regular hours. Prior incidents used pre-open *reconciliation*, which does not require pre-open *execution*.
- **Blast radius / repair:** wall-clock CLI jobs, slow reviews and long batches across brokers. Use the actual exchange window at execution admission and just before send; stop remaining orders when the window or quote expires. Keep observation possible pre-open. Test 09:29:59, 09:30, the exact close, a custom early close and a batch crossing the close. The separate absence of a shipped exchange holiday table is disclosed; TOML does not provide the Python API's calendar injection.

### R5. Alpaca's timestamp normalizer drops the UTC offset

**Status: fixed in v0.1.1** (`test_p1_5_*`).

- **Replay `alpaca`:** same transport, quote and symbol. Whole-second timestamp returns `['AAA']`; `...00.123456Z` returns `[]`. The fake uses the ordinary `Z` timestamp format, without modifying the adapter.
- **Fault:** [`alpaca.py:313-318,416-424`](../foundry_exec/adapters/alpaca.py#L313) converts `Z` to `+00:00`, counts digits from the fraction **and the offset**, then slices the zone using the combined count. The output loses its valid aware offset; construction/parsing fails and the quote is silently omitted. Whole-second test clocks avoid the branch.
- **Blast radius / repair:** if all returned quotes have fractions, an Alpaca session can have no usable prices; a held name blocks valuation, while an unheld target can look like normal inactivity (R7). Use the supported Python ISO parser directly and require an aware result. Run the same adapter check for seconds, fractional seconds, nanoseconds and explicit offsets. No live endpoint was contacted; the bug is established for the input shape, not its prevalence.

### R6. Observing a partially restored state folder changes it

**Status: fixed in v0.1.1** (`test_p1_6_*`).

- **Replay `partial_state`:** construct an initialized state database with no sibling claims file; call `status --state` on that fixture. Exit 0, and `claims.sqlite` changes from absent to present. No existing database is removed to perform the test.
- **Fault:** [`cli.py:110-124`](../foundry_exec/cli.py#L110) checks only one file in `_state_only`, then calls [`open_state_folder`, `engine.py:96-106`](../foundry_exec/core/engine.py#L96), a creating factory for **both** databases. `resume` shares the helper. The new empty file also satisfies subsequent file-existence checks. This does not recover any previous claims.
- **Blast radius / repair:** an operator following the natural first diagnostic step changes the evidence. A later reconcile can interpret formerly owned orders as foreign; a missing history is no longer obvious. Separate `create` and `open_existing`; make inspection read-only and report incomplete state explicitly. Test a partial restore in both directions and ensure file contents/listing are unchanged. Document coordinated backup/restore for state, claims, SQLite WAL consistency and the simulator; never recommend reinitialization as a casual repair.

### R7. The process exit code is derived from prose, not execution facts

**Status: fixed in v0.1.1** (`test_p1_7_*`).

- **Replay `reporting`:** with one stale unheld AAA target, output is `nothing to trade`, `{'AAA': 'no_price'}`, exit 0. With every claim write raising `OSError`, no `place` call occurs, yet the report is `traded`, exit 0. The order gate is correctly fail-closed in the second case; the notification path is not.
- **Fault:** [`engine.py:750-776`](../foundry_exec/core/engine.py#L750) collapses empty pricing into a benign reason and sets `traded` even when every send was skipped for storage failure. [`cli.py:171-191`](../foundry_exec/cli.py#L171) checks a few status values and English prefixes, not all typed per-order outcomes. A downstream script using the *documented* exit contract cannot detect the outage reliably.
- **Blast radius / repair:** every unattended job and operator interpreting success rate. Give `SessionReport` a machine-readable disposition and cause, plus counts of eligible, withheld, claimed, submitted, refused and uncertain orders. Derive text and exit codes from that one result. Acceptance: 4 for missing usable data or failed persistence, 0 for genuinely at-target, 3 for sticky halt. Preserve per-symbol/intent detail in mixed batches. Distinguish submission from fill rather than renaming every acknowledgement a trade.

### R8. The onboarding checks answer different questions without saying so

**Status: fixed in v0.1.1** (`test_p2_8_*`).

- **Replay `readiness`:** with a valid strategy but no state, `check` returns 0 and `run` returns 1. With an initialized simulator but no strategy setting, `preflight` returns 0 and `run` returns 1. No network or market timing is involved.
- **Fault:** [`cli.py:264-275`](../foundry_exec/cli.py#L264) catches a missing-state error, prints it, and falls through to success; [`cli.py:278-299`](../foundry_exec/cli.py#L278) substitutes a no-op strategy for preflight, but refuses the same config on run. `check` also prints broker identity and state status without comparing their identities. The documented "missing state = 1" and "engine readiness" suggest stronger contracts.
- **Repair:** explicitly distinguish connectivity from runnable readiness; make the command advertised for readiness validate binding, strategy, configured hooks/data, current blockers and trading window. Do not make a connectivity check execute a trade. Include the failed prerequisite and next command. Acceptance: a green readiness result and an immediate dry run agree on prerequisites at the same instant.

### R9. Late fill recovery forgets the charge attached to the fill

**Status: fixed in v0.1.2** (`test_v012_1_*`).

- **Replay `late_fee`:** hold Monday's order, fill it at 15:00 with a $0.99 fee and omit Monday EOD. Run EOD on Tuesday. One fill is recovered; no fee is recorded; Monday is marked settled and the engine suspends. The existing late-fill test uses a zero-fee fixture.
- **Fault:** [`engine.py:334-350`](../foundry_exec/core/engine.py#L334) saves historical fills without retaining the eligible order rows for the fee calculation. [`recon.py:470-496`](../foundry_exec/core/recon.py#L470) searches today's snapshot for fee candidates; Monday's terminal order isn't there. With no shorts, $0.99 also correctly exceeds the separate financing floor. The halt is conservative but avoidable.
- **Repair:** retain just the historical fill evidence needed to explain the **current** cash delta once; do not apply the current cash delta independently to every historical day. Keep the existing fee ceiling and idempotency keys. Test missed EOD with a legitimate fee, an above-cap fee, and repeated reconciliation. Only the bounded, evidenced movement should clear automatically.

### R10. The auditor chunk limit applies to orders, not the whole context

**Status: fixed in v0.1.2** (`test_v012_2_*`).

- **Replay `audit_scope`:** with `max_review_items=1`, three custom auditor calls each saw one order, two positions and three prices. [README:378-386](../README.md#L378) says each chunk gets only its own positions and prices.
- **Fault:** [`review.py:333-345`](../foundry_exec/core/review.py#L333) passes the entire dictionaries into every `AuditContext`; its constructor copies them. The judge filters by scope. The built-in [`audit_payload`, `review.py:392-410`](../foundry_exec/core/review.py#L392) serializes only orders, so this is **not evidence** of out-of-scope positions being transmitted by the shipped OpenAI reviewer.
- **Repair:** scope the custom callback data by chunk symbols; provide counts or deliberately specified aggregate risk measures if needed. Test fields seen by the callback, not just serialized prompt length. Otherwise larger books increase copying and third-party callbacks may log more portfolio detail than their authors expect.

## Objective and evidence

I used "RUMPUS" as a working lens for this review: **roles, user paths, mismatches, propagation, usability, severity**. It is not a framework defined by this repository. Intent below distinguishes project statements, historical evidence and my inference. I had this conversation and the local repository/history, not private design chats, production telemetry or operator interviews.

| Evidence | What it establishes |
|---|---|
| Original README in `git show 01c71fb:README.md` | The competition kit had four hosted agent seats, a human/permission boundary and three deterministic trading skills. Its rule was "agents decide what, code decides whether." Those seats are not four services in this application. |
| `git show -s --format=%B 3b2f3bd` and `8fd08e1` | The split deliberately removed Foundry-specific shims, templates and deploy tools; it retained the invariants in a broker-independent standard-library core. Their absence is not dead code or unfinished UI. |
| [README:3-23](../README.md#L3), [0.1.0 changelog](../CHANGELOG.md), [incident tests](../tests/incidents/) | Stated priorities: paper only, bounded risk, claim before send, no retries on ambiguity, compare to broker truth, persist halts. The November 20/21/23/27 fixtures preserve batch failure isolation, unknown statuses, reviewer scope loss and session/financing lessons. They are incident replays, not four new incidents observed in this review. |
| Commits `2343d92`, `a0599fd`, `b62e3c1`; [executable README test](../tests/cli/test_readme_quickstart.py) | The secondary objective is adoption: a reproducible first success with no account or keys, a bring-your-own-strategy interface, and explicit limits on broker verification. |

**Inferred end objective:** enable a developer/operator to delegate *what they want to hold* without delegating authority to place an unexplained order. Prefer missing a trade to duplicating one; make each decision explainable after restart. It is **not** optimizing returns, number of trades, autonomous recovery or LLM participation. No optimizer, P&L target, conversion analytics, or empirical success-rate objective was found. The gap is that it measures individual guard outcomes better than the operator's desired end state.

**Suggested measures, not existing telemetry:** (1) zero sends outside approved post-failure exposure and time constraints; (2) zero green runs where a requested action was prevented by an operational failure; (3) proportion of sessions whose orders, fees and ending book can be reconstructed after restart without manual correction; (4) time for an unfamiliar operator to identify a halt cause and safe next action. Measure these separately: a high trade rate is not a safety metric.

## User flow and code map

There is no browser, application server, login, queue worker or bundled scheduler. The "frontend" is the CLI, its exit codes, printed audit trail, TOML, README and Python API. The "backend" is in the caller's Python process; it talks to local SQLite and a chosen broker. Market-hours scheduling and EOD invocation belong to the caller.

| User step / actor | Implementation and durable boundary | What the user sees or must decide |
|---|---|---|
| 1. Evaluator: install and try | [Package/entry point](../pyproject.toml); [demo](../foundry_exec/demo.py); [copyable example](../examples/quickstart_simulated.py). Demo uses a seeded week and temporary state unless kept. | No keys required. See normal buys, lost acknowledgement, strategy exception, foreign order, sticky halt and named recovery. This is a scripted demonstration, not verification of a real paper account. |
| 2. Strategy author: initialize | [`cmd_init`](../foundry_exec/cli.py#L210) writes starter TOML/Python if applicable; [`Engine.initialise`](../foundry_exec/core/engine.py#L236) adopts present cash/positions as the baseline once. [Config loader](../foundry_exec/config.py) chooses broker, state folder, history, limits and callbacks. | Choose a dedicated account/state pair **before** adopting. For a different account use its own state. Persisted simulator cash/order history survives commands; prices come from config. |
| 3. Author: express intent | [`StrategyContext` and validation](../foundry_exec/core/strategy.py#L62); [CSV/in-memory](../foundry_exec/core/data.py); [optional dataframe loaders](../foundry_exec/loaders/). Universe includes held names; history ends before the session. | Return desired signed weights, **not** an incremental list of trades. Omitting an already-held name normally means target zero. Missing historical data is not equivalent to an instruction to hold. |
| 4. Operator: inspect and preview | [`check`, `preflight`, `run --dry-run`](../foundry_exec/cli.py#L242). Preflight reads the account, halt, calendar, reconcile and quotes. Dry run runs strategy/review/planning without claims or sends. | `check` tests wiring, not strategy performance. Preview is not a reservation: a new snapshot, quote or reviewer decision can change the later run. "Writes nothing" concerns engine state, not arbitrary user callbacks or model billing. See R4/R7/R8. |
| 5. Operator/cron: run | [`Engine.run_session`](../foundry_exec/core/engine.py#L544): run lock, calendar/halt, pre-trade snapshot plus catch-up. Then wait on open orders/current invisible uncertain claims, require integral holdings and a fresh mark for each holding. | Holiday/weekend or closed may skip; pre-trade break suspends or kills; a failed read can withhold without changing durable halt state. `ACTIVE` is not "ready" and `clean` is not "in risk limits." |
| 6. Strategy and reviewers: propose/restrict | [`run_judge` / `run_audit`](../foundry_exec/core/review.py#L238) and [`OrderGate.plan/enforce_audit/risk_check/price`](../foundry_exec/core/gate.py#L166); [optional model adapter](../foundry_exec/reviewers/openai_compat.py). | Judge may veto, scale or pause; auditor approves, shrinks or rejects; failures fall back conservatively. Sizing and pricing are code. Conditions that stop one order aren't always independent of the others (R1). |
| 7. Engine: claim and place | [`gate.execute`](../foundry_exec/core/gate.py#L389) -> [claims/results in `claims.sqlite`](../foundry_exec/core/claims.py) -> `Broker.place` -> [simulator](../foundry_exec/core/simulated.py), [Alpaca REST](../foundry_exec/adapters/alpaca.py), or [Moomoo MCP](../foundry_exec/adapters/moomoo.py). | A lost reply is uncertain, not permission to retry. Claim uniqueness is per intent in the shared claim store, not exactly-once execution of an economic goal across different accounts/state folders. A broker acknowledgement is not a fill. |
| 8. Engine/operator: reconcile | [`ReconGuard`](../foundry_exec/core/recon.py#L580) compares broker orders, positions and cash to baseline plus fills/adjustments; [`EngineState`](../foundry_exec/core/store.py) persists fills, settlements, halt and events in `state.sqlite`. `end_of_day` calls the same reconciliation with a label. | Post-trade clean means the ledger explains the snapshot. An unmatched order kills; other unexplained breaks suspend. Running `--end-of-day` does not schedule the command or itself prove the market has closed. |
| 9. On-call operator: diagnose and recover | [`status`/`resume`](../foundry_exec/cli.py#L324); [audit formatting](../foundry_exec/core/audit_log.py); SDK-only [owned-order cancel and manual cash correction](../foundry_exec/core/engine.py#L801). | Read status and events, establish broker truth, resolve the cause, reconcile, then explicitly resume with identity/reason. A clean reconcile does not clear a sticky halt; resume does not fix the broker. A still-visible foreign order kills again. |
| 10. Integrator/maintainer: extend and ship | [Broker contract](../docs/WRITING_AN_ADAPTER.md), [claim-store contract](../docs/CLAIM_STORES.md), [conformance harnesses](../foundry_exec/testing/), [CI](../.github/workflows/ci.yml). | Implement the protocol, validate against fakes, then separately verify actual paper response shapes. PostgreSQL, Redis and IB are design examples, not shipped integrations. |

## Effects across the application

First order is the direct behavior; second order crosses a component or user boundary; third order is a plausible operational consequence, **not** observed customer behavior.

| Feature / tension | First order | Second order | Third order / decision |
|---|---|---|---|
| Whole-book targets + optional history | Empty targets mean flatten, not abstain. | A trend strategy with insufficient history can propose exiting existing holdings even though it has no signal. | Users can interpret a data outage as strategy intent. Document "hold vs flatten" at the starter API; consider an explicit abstention outcome. |
| Ordering and risk | An exit is approved, then fails to fill. | Another order consumes capacity that doesn't exist; accounting still balances (R1). | Simulations can understate tail exposure. Make independence a property the risk gate proves, not a blanket batch policy. |
| Claims and unknown outcomes | A won claim is never released, even if acknowledgement is lost. | Duplicates are suppressed; a crash before send may sacrifice a trade. | This is the intended safety/liveness trade. Monitor unresolved claims and their age rather than treating sends or retries as success. |
| Overlap and durability | Engine, claim store and simulator each protect a different interval. | Durable fills and broker history can disagree (R2); inspection can mask an incomplete restore (R6). | Incident recovery can itself damage the evidence. Treat the account plus state bundle as the operational unit. |
| Quotes, review and time | Slow reviews consume quote lifetime; valid timestamps may be dropped; execution window can expire. | A session may withhold everything or send after close (R4/R5), with normal-looking output (R7). | Automation can run for days without a credible paper record. Separate stale data, calendar, no signal and deliberate policy rejection in telemetry. |
| Settlement and inferred cash | Daily catch-up sees historical orders but current cash/positions. | Dropping historical integrity errors admits risk (R3); dropping historical fee evidence creates false halts (R9). | Operators may be tempted to widen tolerances. Keep the caps; preserve evidence and attribution instead. |
| Optional review/integrations | Reviewer scope and shared callback data differ (R10); optional dependencies stay out of core. | The same conceptual session has different latency, disclosure and failure modes across providers. | Publish per-adapter capabilities and budget reviewer time/data. Do not infer operating readiness from mock conformance alone. |
| Human recovery and exit codes | `ACTIVE`, `clean`, `traded`, and exit 0 describe different things. | An on-call operator or cron can mistake one for all four (R7/R8). | Repeated false positives/negatives undermine trust in the stop signal. Use a single, inspectable outcome and retain the operator's reason separately. |

## Usability: Don Norman

**Verdict: good first-run discoverability; below the requested bar for supervising faults.** A timestamped, text-only CLI, named commands, `--help`, no-key demo, explicit dry-run, and refusal to auto-resume are real strengths. Printing more lines is not the main fix.

| Principle | Specific gulf between intention and action/evaluation | Acceptance test |
|---|---|---|
| Conceptual model and mapping | "Target weights" is elegant for authors who know omitted means zero. `check`, `preflight`, `dry-run`, `ACTIVE`, and `clean` sound more interchangeable than they are. | A first-time author with an existing holding can preview "sell to zero because omitted", and can distinguish connectivity, permission, plan and fill without consulting source. |
| Visibility and feedback | R7 celebrates sends that never happened. Risk rejections can display only the last 14 characters of an intent key (`engine.py:170-178`); `status` truncates event detail by default. Some early no-order returns have no corresponding completion event. | A human can identify affected symbol, stage, count, reason and next safe action; cron can read the same result without parsing English. Preserve plain text; optionally expose structured output. |
| Constraints and signifiers | `--dry-run` conveys no sends well. In contrast a green preflight before 09:30 and a state-changing `status` violate the meanings of "ready" and "look" (R4/R6/R8). | Inspection does not create files. Execution readiness communicates exchange time, window and account identity; pre-open observation is visibly distinct from permission to send. |
| Error prevention and recovery | Resume takes attribution but provides no evidence that the cause is gone. Cancel and cash correction exist in Python, not the CLI. A foreign order may remain visible even after cancellation that day. | Given a halted fixture, an operator can identify the cause, ownership and safe recovery sequence without editing SQLite or reflexively resuming. Keep human judgement and sticky halts; don't add an auto-resume shortcut. |
| Accessibility under pressure | Keyboard/text use and word labels don't rely on color. Long JSON lines, truncated reasons and opaque IDs cost effort in a narrow terminal or spoken output. | Test a narrow terminal and linear text reading of one incident; put the verdict, symbol and action first. This is a source/CLI heuristic review, not a screen-reader or participant study. |

## Software design: John Ousterhout

The relevant reference is John **Ousterhout**, *A Philosophy of Software Design*. The useful question here is: how much must a caller know to use a module correctly?

- **Keep the deep modules.** `claim_if_absent` hides a real cross-process uniqueness decision, transaction and cap behind a small interface. `Strategy.target_weights` and `Broker.place` also keep strategy authors out of vendor-specific mechanics. Replacing these with more layers would not fix the findings.
- **Pull complexity down.** No CLI command should have to know when to serialize simulated cash relative to an engine lock (R2), or which SQLite constructors create missing databases (R6). Give session persistence explicit ownership of open-existing, create, observe and commit semantics; leave the CLI to request the operation.
- **Hide facts, not just functions.** The knowledge of whether a session succeeded is scattered through `SessionReport`, audit strings, `session_exit_code` and persistent halt state. Use one typed disposition with structured causes and counts (R7/R8); renderers should not decide severity by prefix.
- **Split by information, not just time.** Today's "pre / catch-up / post / EOD" stages duplicate pieces of the question "what evidence must veto a send?" A single reconciliation result should carry old order-integrity facts, eligible historical fills, current balance evidence, proposed writes and verdict. Preview and commit should consume the same decision (R3/R9).
- **Define errors out where possible.** Make observing a partially restored store incapable of creating a database; make an out-of-window execution unrepresentable at the send boundary; eliminate bespoke timestamp surgery where the supported parser already knows the format. These are smaller changes than introducing a service framework.
- **Don't abstract away the wrong distinction.** A risk-reducing *proposal*, an acknowledged order and a confirmed reduction are economically different. Keeping them distinct in the risk model (R1) matters more than reducing the line count of the engine.

## Conflicts, dead paths and residual risks

**Decisions the owner needs to make:**

1. **Hard risk or best-effort target tracking?** Keep the README's hard-risk claim and defer dependent entries (recommended), or explicitly limit it to the hypothetical all-filled plan. Also define whether `max_turnover` is per invocation or exchange session: [`gate.py:296-309,335-345`](../foundry_exec/core/gate.py#L296) reloads the session order count but starts turnover at zero each call. Repeated intraday runs have different implications under those policies.
2. **Open for inspection or open for execution?** Keep pre-open/EOD reconciliation independent from the send window. Choose who supplies authoritative holidays and early closes for CLI deployments; don't describe a weekday calendar as exchange verification.
3. **What does broker conformance certify?** The public [snapshot protocol](../foundry_exec/core/broker.py#L43) requires *every* older still-open order; [Moomoo's history query](../foundry_exec/adapters/moomoo.py#L434) covers seven prior days. The [conformance case](../foundry_exec/testing/broker_conformance.py#L389) checks one day. This limitation is disclosed in the README, but disclosure does not satisfy the protocol. Require an authoritative open-order source or advertise a restricted capability rather than unconditional parity. Fake verification is not a live certification.
4. **Human attribution or authorization?** `resume(by, reason)` and SQLite's actor constraint provide named attribution, not independent authentication or proof of human presence. Local Python strategies, reviewers and imported TOML hooks are trusted executable code, not sandboxed principals. For single-user use, document the trusted OS account and protect the state directory; for shared use, decide on a separately authorized operator boundary. Do not weaken the halt to improve UX.
5. **Which data semantics are portable?** The [CSV/in-memory path](../foundry_exec/core/data.py#L78) silently keeps the last duplicate symbol/date; the [dataframe path](../foundry_exec/loaders/_common.py#L42) rejects duplicates. Pick and test a single documented policy, or explicitly distinguish ingestion modes. The same input economics should not change silently on an optional dependency switch.

**Dead code versus intentional surface (source inspection):**

| Candidate | Classification and recommendation |
|---|---|
| `core/claims.py:229-230` | Unreachable for a normally constructed `SubmitResult`: `core/types.py:200-203` rejects `CLAIMED` first. A redundant defense, not a live claim-recovery path. Keep only if documented as a boundary assertion. |
| `adapters/moomoo.py:352` | Terminal "unreachable" assertion: constructor requires at least one attempt; every final iteration returns or raises. A typing/defensive sentinel, not a retry or a user-visible fallback. |
| `cli.py:70`, `EXIT_USAGE` | No in-tree consumer of the constant; `argparse` itself emits 2. The exit code is **not** dead. Remove or use the constant intentionally, subject to compatibility. |
| `core/calendar.py:57-60` | `is_open` exists and has tests, but the production send gate doesn't call it. A missing integration (R4), **not** a helper to delete. |
| Two simulated-week implementations | `foundry_exec/demo.py` and `examples/quickstart_simulated.py` are both reachable, with a parity test. Intentional duplication for packaging/copyability; share a scenario implementation only if the example stays self-contained enough to teach. |
| SDK-only helpers, historical shims and unshipped backends | `record_cash_correction`, simulator fault knobs and conformance factories serve external users/tests. The old cloud kit was deliberately removed. Neither a lack of internal call sites nor a design outline proves unused application code. |

**Backend and verification risks not promoted to reproduced P1 findings:**

- **Cost grows with lifetime history.** [`store.py:274-292`](../foundry_exec/core/store.py#L274) rebuilds all claims, fills and adjustments, then calls `latest_status` once per claim; [`claims.py:305-316`](../foundry_exec/core/claims.py#L305) opens a connection and queries for each. A three-claim fixture produced three status calls for one ledger load. Multiple stages do this per session. Bulk-read statuses and maintain verifiable checkpoints; benchmark a mature account before setting a latency SLO. No production-scale timing is claimed.
- **Audit and halt writes are not one transaction.** [`store.py:418-444`](../foundry_exec/core/store.py#L418) writes the transition and event separately; [`engine.py:394-415`](../foundry_exec/core/engine.py#L394) records facts, a verdict event, settlement and then the halt. A process/storage interruption can leave a partial narrative. Preserve fresh pre-send reconciliation; test interrupted commits and atomically record related facts. Do not imply a local DB commit and a broker HTTP request can be one transaction.
- **Reviewer availability is not a hard session deadline.** No timeout means a synchronous callback can hold the run lock; a configured timeout abandons a daemon thread, not the underlying operation (`review.py:189-215`). Define a session deadline and bounded provider timeouts for unattended use. The model integration is optional; payloads can carry positions/targets or order economics, so operators should know their provider, retention and logging policy.
- **Adapter certification under optimized Python.** Public conformance checks use plain `assert`, for example `testing/broker_conformance.py:249-256`; unlike the demo's explicit checks they can lose predicates under `python -O`. Guard suite entry points against optimized mode or use explicit failures. Normal CI pytest results are not invalidated by this observation.
- **Observability is local.** The append-only events, recent status and separate claim/result records are useful. There is no shipped alert delivery, remote scheduler, coordinated backup manager or live-service SLO. Treat these as deployment responsibilities, not missing web features. Both external broker adapters and the optional model client are fake-tested; Windows locking is disclosed as experimental.

## Fix order and verification

1. **Protect account safety:** implement R1 and R3 with their failure replays, and R4 with a boundary clock. Keep the existing at-most-once, per-order isolation and incident suites green. A `clean` accounting verdict should never be the only test of exposure.
2. **Protect evidence:** fix R2/R6 before advising operators to run cron and inspect state alongside it. Add deterministic overlap, incomplete-restore and crash-boundary tests; keep a read-only diagnostic path.
3. **Restore useful service and truthful feedback:** R5 is a small adapter fix that can proceed immediately. Pair it with R7/R8 so an adapter outage cannot look like "nothing to trade." Verify through CLI exit code **and** Python report **and** persisted events.
4. **Close the remaining contract gaps:** R9/R10, the Moomoo capability statement, and the five policy decisions above. Avoid loosening cash caps, clearing claims or automatically resuming in order to make a failing test green.

**Checks actually run on macOS:** `python -m pytest -q` with the existing Python 3.12 environment: **498 passed**. Python 3.11 and 3.13: **496 passed, 2 skipped each** (pandas and polars not installed in those environments). `ruff check .`, `ruff format --check .`, `mypy --strict foundry_exec`, and `mypy --strict examples/quickstart_simulated.py` passed. The ten additional observations came from the independent offline replay, not from failing or modified project tests. CI configuration, packaging, optional loaders, adapters, reviewer, SDK, CLI, historical intent and docs were reviewed; no package publication, live broker/model calls, production load test, private transcript search or user study was performed.
