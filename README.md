# foundry-exec

foundry-exec is a fail-closed execution layer for paper-trading strategies and
agents. Your strategy returns target weights. foundry-exec sizes the orders and applies
hard limits. It writes a durable claim before any order leaves, sends each order at most
once, and reconciles against the broker before trading, after trading and at the end of
the day. Anything it cannot explain halts it, and only a named human can clear a halt.
The core is standard library only. It ships with a simulated broker, so you can run a
full trading day with no accounts, keys or vendor SDKs. The code was extracted from
[Foundry](https://github.com/JWHaan/foundry-submission), a multi-agent paper-trading
system; several of the rules below come from failures Foundry had, and the
regression tests replaying them are named after the incident.

> **Scope: paper trading only.**
> Every shipped broker adapter is paper-only by construction. The Alpaca trading host is
> fixed to `paper-api.alpaca.markets`. The Moomoo adapter's only write tools are
> `sim_trade_input_order` and `sim_trade_cancel_order`, its reads are an allowlist of
> `sim_trade_*` and `quote_*` tools, and its market is pinned to US (`market = 100`).
> **Out of scope:** real money, crypto, options and non-US markets. There are no code
> paths for any of them.
> Nothing here is investment advice.

Python 3.11+. No runtime dependencies.

## 60-second quickstart

Standard library only: no accounts, keys, network or extras. `SimulatedBroker` is the
in-memory broker that ships with the core.

```bash
pip install foundry-exec
```

<!-- readme-quickstart: tests/cli/test_readme_quickstart.py runs this block -->
```python
import tempfile
from datetime import datetime

from foundry_exec import ET, Engine, ManualClock, SimulatedBroker, open_state_folder


class EqualWeight:
    name = "equal-weight"
    universe = ("AAPL", "MSFT", "GOOGL")

    def target_weights(self, ctx):
        return {symbol: 0.04 for symbol in self.universe}  # what to hold, not orders


clock = ManualClock(datetime(2026, 12, 7, 10, 0, tzinfo=ET))  # a Monday, market open
broker = SimulatedBroker(cash=100_000, prices={"AAPL": 280, "MSFT": 540, "GOOGL": 195}, clock=clock)
claims, state = open_state_folder(tempfile.mkdtemp(), clock=clock)
engine = Engine(EqualWeight(), broker, claims, state, clock=clock)
engine.initialise()  # adopt the broker account as the ledger baseline

print(engine.run_session().summary())  # reconcile, size, claim, send once, reconcile
```

Output:

```text
session 2026-12-07: traded
  book value 100,000.00
  planned 3 orders, priced 3
  BUY      14 AAPL   limit     280.35 -> submitted sim-1001
  BUY      20 GOOGL  limit     195.24 -> submitted sim-1002
  BUY       7 MSFT   limit     540.66 -> submitted sim-1003
  guard pre-trade clean
  guard post-trade clean
```

For a whole simulated week with injected failures, see
[Simulated week](#simulated-week).

## Contents

- [Install](#install)
- [60-second quickstart](#60-second-quickstart)
- [Simulated week](#simulated-week)
- [Your own strategy](#your-own-strategy)
- [What happens in a session](#what-happens-in-a-session)
- [Invariants](#invariants)
- [Reviewer stages](#reviewer-stages)
- [Brokers: protocol and conformance](#brokers-protocol-and-conformance)
- [Claim stores](#claim-stores)
- [Command line](#command-line)
- [Market data](#market-data)
- [Verification status](#verification-status)
- [Broker status](#broker-status)
- [Operating systems](#operating-systems)
- [Known limitations](#known-limitations)
- [Development](#development)
- [Background](#background)

## Install

```bash
pip install foundry-exec
```

To install the latest `main` from GitHub instead:

```bash
pip install "git+https://github.com/JWHaan/foundry-exec"
```

Optional extras. None of them is needed by the core:

| Extra | Adds |
|---|---|
| `foundry-exec[pandas]` | `foundry_exec.loaders.pandas.from_pandas(df)` |
| `foundry-exec[polars]` | `foundry_exec.loaders.polars.from_polars(df)` |
| `foundry-exec[openai]` | `foundry_exec.reviewers.openai_compat`: a reviewer over any OpenAI-compatible chat API |
| `foundry-exec[dev]` | pytest, ruff, mypy, build, twine |

## Simulated week

There are two ways to run the same simulated week:

```bash
foundry-exec demo                          # from the installed package

git clone https://github.com/JWHaan/foundry-exec && cd foundry-exec
pip install -e .                           # the example imports the installed package
python examples/quickstart_simulated.py    # the same week, as a file you can read and copy
```

[`examples/quickstart_simulated.py`](https://github.com/JWHaan/foundry-exec/blob/main/examples/quickstart_simulated.py)
is a single seeded file. It needs no keys or network, prints the same output every run
and exits 0 only if every invariant check holds. The checks raise explicitly, so they
still run under `python -O`. Monday is a full day: preflight,
strategy, judge, sizing, auditor, gate, send, post-trade reconcile and end-of-day
reconcile. Then it replays three failures:

- **Tuesday, lost reply.** The broker creates an order but the reply is lost. The engine
  records it UNCERTAIN and never resends it. Reconciliation finds the order by its
  intent id and books the fill.
- **Wednesday, strategy crash.** No orders are sent and nothing halts.
- **Thursday, rogue order.** An order nobody claimed appears at the broker, and the
  engine KILLs itself. On Friday it refuses to trade until a named human calls `resume`.

After the replays it prints the audit log and checks the invariants. This excerpt is
real output:

```text
=== Mon 07 Dec: preflight, strategy, reviewers, gate, send, reconcile ===
preflight: OK
  [ok] account: state sim-quickstart, broker sim-quickstart
  [ok] halt: ACTIVE
  [ok] session: 2026-12-07 open or pre-open
  [ok] broker: cash 100000, 0 positions, 0 orders today
  [ok] reconcile: verdict=clean breaks=0
  [ok] quotes: 6/6 fresh
(judge: veto names reporting earnings this week; auditor: shrink orders over $3,000)
session 2026-12-07: traded
  book value 100,000.00
  planned 3 orders, priced 3
  auditor shrank BUY AAPL 14 -> 10 (over $3,000)
  auditor shrank BUY GOOGL 20 -> 15 (over $3,000)
  auditor shrank BUY MSFT 7 -> 5 (over $3,000)
  not sent NVDA: vetoed
  BUY      10 AAPL   limit     285.57 -> submitted sim-1001
  BUY      15 GOOGL  limit     195.73 -> submitted sim-1002
  BUY       5 MSFT   limit     546.73 -> submitted sim-1003
  guard pre-trade clean
  guard post-trade clean
end of day: clean

=== Tue 08 Dec: the broker takes an order but the reply is lost ===
(news: AAPL fell 15% on Monday; the exit order's reply will be lost)
session 2026-12-08: traded
  ...
  SELL     10 AAPL   limit     241.52 -> uncertain
  ...
  guard post-trade clean
rerun 15 minutes later: no_orders (nothing to trade)

=== Thu 10 Dec: an order nobody claimed appears at the broker ===
(someone placed order sim-1007 by hand in the broker's app)
session 2026-12-10: halted (pre-trade reconcile: kill)
  guard pre-trade kill
end of day: kill

=== invariants ===
  ok   every order the engine sent was claimed first
  ok   no intent reached the broker twice
  ok   the lost reply was recorded UNCERTAIN and never resent
  ok   the only unclaimed broker order is the injected one
  ok   the halt was cleared only by a named human
  ok   reconciled pre-trade, post-trade and at end of day
```

## Your own strategy

A strategy is any object with a `name`, a `universe` and a `target_weights(ctx)` method
that returns signed weights of book value:

```python
from collections.abc import Mapping

from foundry_exec import StrategyContext


class Momentum:
    name = "momentum-v1"  # part of every intent id: keep it stable
    universe = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL")

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        weights = {}
        for symbol in self.universe:
            closes = ctx.history(symbol, 20)  # closes strictly before today, oldest first
            if len(closes) == 20 and closes[-1] > closes[0]:
                weights[symbol] = 0.04  # 4% long; negative weights are shorts
        return weights  # a held name left out of the targets is sold to flat
```

The context is read-only. It holds `session`, `now`, `book_value`, `positions`,
`prices`, timestamped `quotes` and `universe`, and has `history(symbol, bars)` and
`weight(symbol)`. `foundry_exec.examples` has two more strategies, `EqualWeight` and
`SmaTrend`.

Wiring it up in Python:

```python
from foundry_exec import Engine, SimulatedBroker, open_state_folder

prices = {"AAPL": 230, "MSFT": 440, "NVDA": 140, "AMZN": 210, "GOOGL": 175}
broker = SimulatedBroker(cash=100_000, prices=prices, seed=1)
claims, state = open_state_folder("foundry-state")  # claims.sqlite and state.sqlite
engine = Engine(Momentum(), broker, claims, state)  # add data=... to feed ctx.history()
engine.initialise()  # once: adopt the account as the ledger baseline
print(engine.preflight().summary())
print(engine.run_session().summary())
print(engine.end_of_day())
```

Without `data` (see [Market data](#market-data)), `ctx.history()` is empty and Momentum
holds nothing. Outside US market hours, or with no history, the session reports why it
did not trade (for example `nothing to trade` or `session already closed`). To do the same
from the command line, run `foundry-exec init`. It writes a config file
and a starter strategy (see [Command line](#command-line)).

## What happens in a session

`Engine.run_session()` runs these steps in order and stops at the first one that says no:

0. **Run lock.** Only one run at a time may use a state folder. The run takes an
   operating-system lock on `state.sqlite.lock` without waiting. If another run holds
   it (a cron job overlapping a manual run, say), this run returns `skipped` with
   reason "another run holds this state folder's run lock" and reads nothing. The lock
   is released when the process exits, so a crash leaves no stale lock. `cancel` takes
   the same lock. Dry runs write nothing and skip it.
1. **Halt check.** A SUSPENDED or KILLED engine places nothing.
2. **Pre-trade reconcile.** The ledger is compared with one broker snapshot. Any break
   suspends, and a broker order whose tag is not one of our claims kills. If the broker
   cannot be read, no orders go out. The snapshot also holds orders created on earlier
   days that are still open, so a resting order from yesterday is seen today. First the
   engine catches up on earlier sessions that are not yet settled: it re-reads each
   closed session that has claims and stores any fill it missed (an order that filled
   after the post-trade reconcile, with no end-of-day reconcile to see it). A session is
   marked settled, and never re-read, once a reconcile finds nothing in it still open
   or unexplained. An unclaimed order found during catch-up kills.
3. **Wait checks.** No new orders go out while an order from this session is still open
   at the broker, or while a claim has an uncertain outcome and no visible broker order.
   A held name with no fresh quote also stops the session, because the book can't be
   valued.
4. **Strategy.** `target_weights` runs on a read-only context. If it raises, returns
   malformed output or names a symbol outside the tradable set, no orders go out and
   nothing halts.
5. **Judge** (optional): veto names, scale the book to 1.0, 0.5 or 0.0, or pause.
6. **Size, audit, risk, price.** The gate sizes the orders in code. The auditor
   (optional) can approve, shrink or reject each one. Hard limits apply after the
   auditor (`RiskLimits`: position weight, gross, net, order notional, order count,
   turnover, minimum price, price collar). A stale, crossed or out-of-collar quote
   withholds that order.
7. **Claim, then send.** Before each order the halt state is read again, so a halt
   raised meanwhile by another process (a reconcile on cron, say) stops every order not
   yet sent. Then a durable claim is committed, `place` is called exactly once and its
   result is appended.
8. **Post-trade reconcile**, with the same halting rules.

`end_of_day()` reconciles once more after the close. Any intraday order still open
after its session closed (WORKING, PARTIAL or UNKNOWN_UNFILLED) is a break: it could
still trade, so it suspends until a human checks it. `preflight()` checks readiness and
writes nothing. Every step is appended to an audit event log in `state.sqlite`, which
`foundry-exec status` and `foundry_exec.print_audit_log` print.

## Invariants

Each invariant has one named test in
[`tests/invariants/`](https://github.com/JWHaan/foundry-exec/tree/main/tests/invariants).
Foundry's incidents are replayed in
[`tests/incidents/`](https://github.com/JWHaan/foundry-exec/tree/main/tests/incidents),
in tests named after the incident date.

| Invariant | Enforced in | Named test |
|---|---|---|
| A durable claim is committed before any broker call | `OrderGate.execute` (`core/gate.py`); `SQLiteClaimStore.claim_if_absent` commits under `BEGIN IMMEDIATE` | `test_claim_is_durable_before_broker_call` |
| A claim is never released | `core/claims.py`: no release, update or delete API; SQLite triggers refuse `UPDATE`/`DELETE` | `test_claim_is_never_released` |
| At most one send per intent | `OrderGate.execute` plus the atomic claim; the same intent twice in a batch is sent once | `test_at_most_one_send_per_intent` |
| An UNCERTAIN result is never retried | `OrderGate.execute` (an exception or unclear reply is recorded UNCERTAIN); `Engine` blocks new orders until reconciliation resolves it | `test_uncertain_result_is_never_retried` |
| Reconcile pre-trade, post-trade and at end of day | `Engine.run_session`, `Engine.end_of_day` | `test_reconcile_runs_pre_trade_post_trade_and_end_of_day` |
| Any break suspends | `core/recon.py` `reconcile`; `Engine` records the halt | `test_any_break_suspends` |
| An unclaimed broker order kills | `core/recon.py` `reconcile` (tag not in the claim store) | `test_unclaimed_broker_order_kills` |
| Halts persist, and only a named human clears them; KILLED is never downgraded by automation | `EngineState.halt` / `EngineState.resume` (`core/store.py`, enforced in SQLite) | `test_halt_persists_across_restart_and_only_human_clears` |
| The cash tolerance is cent rounding only and can never be widened | `recon.cash_rounding_allowance`: module constants with no parameter anywhere | `test_cash_tolerance_is_never_widened` |
| The cash tolerance does not grow with fill history | `recon.rounding_checkpoint`: a CLEAN reconcile records the fills it checked, and only fills not yet checked earn the half-cent allowance | `test_cash_tolerance_does_not_grow_with_fill_history` |
| An order still open after its session closed is a break | `recon.reconcile` (`_order_problem`): WORKING, PARTIAL and UNKNOWN_UNFILLED alike | `test_order_still_open_after_its_session_closed_suspends` |
| An unclaimed order resting from an earlier session kills | `Broker.snapshot` includes still-open older orders; conformance check `snapshot_reports_open_orders_from_earlier_sessions` | `test_unclaimed_order_resting_from_an_earlier_session_kills` |
| A fill missed in its own session is caught up, not lost | `Engine` catch-up over unsettled sessions; `EngineState.settled_sessions` | `test_fill_missed_in_its_own_session_is_caught_up` |
| One run at a time per state folder | `EngineState.run_lock` (OS file lock), taken by `run_session` and `cancel` | `test_overlapping_runs_on_one_state_folder_send_once` |
| A halt raised during a run stops the sends not yet made | `OrderGate.execute(may_send=...)`: the halt state is re-read before each claim | `test_halt_raised_mid_run_stops_sends` |
| Fees are inferred only within a bounded cap | `recon.infer_fee`, `fee_cap` = max($5, 0.5% of newly filled notional), only when cash is the only break | `test_fees_inferred_only_within_cap` |
| Financing is inferred only within a bounded cap | `recon.infer_financing`, `financing_cap` = $0.50 + short notional x 10%/yr x days; once per date; a different amount on the same date is a break | `test_financing_inferred_only_within_cap` |
| Claims are scoped to their own session (incident 2026-11-27) | `recon.reconcile` decides "after the close" from the claim's session, never the run's date | `test_claims_are_scoped_to_their_own_session` |
| Failures are isolated per order, not per batch (incident 2026-11-20) | `OrderGate.plan`, `enforce_audit`, `risk_check`, `price` and `execute` each catch errors per order | `test_failures_are_isolated_per_order` |
| Unknown broker statuses are classified from fill quantities, never guessed (decision 2026-11-21) | `core/status.py` `classify_status`: nothing filled becomes `UNKNOWN_UNFILLED` and is treated as open | `test_unknown_status_classified_from_fill_quantities` |
| Strategy symbols can never widen the tradable universe | Tradable = configured universe plus symbols held at the broker; `validate_targets` and `OrderGate.plan` | `test_strategy_symbols_cannot_widen_universe` |
| History has no lookahead | `StrategyContext.history` returns closes strictly before the session | `test_history_has_no_lookahead` |
| Stale quotes are withheld | `Engine` (quote age vs `RiskLimits.max_quote_age`, at most 30 min); `OrderGate.price` | `test_stale_quotes_are_withheld` |
| A reviewer cannot add names or enlarge orders | `OrderGate.plan` (vetoes outside the targets are ignored), `OrderGate.enforce_audit` (shrink must be strictly smaller) | `test_reviewer_cannot_add_names_or_enlarge_orders` |
| A reviewer failure falls back conservatively | `review.run_judge` (pause), `review.run_audit` (reject the chunk) | `test_reviewer_failure_falls_back_conservatively` |
| Reviewer input is capped and chunked (incident 2026-11-23) | `review.MAX_REVIEW_ITEMS = 40`, `review_cap` (can be lowered, never raised), `chunked` | `test_reviewer_input_is_capped_and_chunked` |
| Only orders this engine claimed can be cancelled | `Engine.cancel` raises `CancelRefusedError` otherwise | `test_cancel_only_claimed_orders` |
| The core imports only the standard library | `foundry_exec/core/` | `test_core_imports_only_stdlib` |

Incident replays: `test_incident_2026_11_20_*` (a dotted symbol entered via the plan,
one bad order failed a batch, cent rounding), `test_incident_2026_11_21_*` (unknown
status), `test_incident_2026_11_23_*` (a reviewer lost its scope on an 88-name input)
and `test_incident_2026_11_27_*` (claims from an earlier session, and overnight
financing on shorts).

## Reviewer stages

There are two optional stages, and each is a plain callable from a typed context to a
typed decision:

```python
from foundry_exec import (
    AuditAction,
    AuditContext,
    AuditDecision,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
)


def judge(ctx: JudgeContext) -> JudgeDecision:  # before sizing
    return JudgeDecision(vetoes=frozenset({"NVDA"}) & set(ctx.scope), gross_scale=1.0)


def auditor(ctx: AuditContext) -> AuditDecision:  # after sizing
    return AuditDecision({o.intent_id: OrderVerdict(AuditAction.APPROVE) for o in ctx.orders})
```

- **`judge`** runs before sizing. It can veto names, scale gross exposure to 1.0, 0.5 or
  0.0, or pause the session.
- **`auditor`** runs after sizing. For each order it can approve, shrink to a strictly
  smaller positive quantity, or reject. Shrinks appear in `SessionReport.shrunk` and in
  the audit log's `plan` event.

The gate enforces these rules whatever the reviewer returns:

- Vetoes for names outside the targets are ignored, so a reviewer cannot add a name.
- A "shrink" that is not strictly smaller is a reject.
- Verdicts for unknown intent ids are ignored.
- An order with no verdict is rejected.
- Reviewers get read-only copies of the data. They never get the broker, the claim
  store or the gate.

**Fallbacks.** If the judge raises, times out (`review_timeout`), returns the wrong type
or returns an invalid scale, a `vetoes` that is not a set of ticker symbols (a bare
string such as `"BBB"` is refused, not split into letters) or a `reason` that is not
text, the session pauses. If the auditor fails in any of those
ways, or leaves an order in its chunk without a verdict, every order in that chunk is
rejected.

**Chunking** (incident 2026-11-23). Reviewer input is split into chunks of at most 40
items (`MAX_REVIEW_ITEMS`). Each chunk carries its full scope list, and only the
positions and prices of its own names: the rest of the book is a count
(`JudgeContext.held_outside_scope`), so a large book cannot blow up a reviewer's input.
The chunk results merge most-restrictively: any pause pauses the session, the lowest scale wins
and vetoes are unioned.

`foundry_exec.reviewers.openai_compat.openai_reviewers(model=...)` (extra `[openai]`)
returns a judge and an auditor backed by any OpenAI-compatible chat-completions server.
They parse the model's JSON strictly and raise on anything unexpected, so the fallbacks
above apply. Input over `max_input_chars` is refused, not truncated; the cap can be
lowered but not raised above `MAX_INPUT_CHARS`.

## Brokers: protocol and conformance

```python
class Broker(Protocol):
    account_id: str

    def snapshot(self, session: date) -> BrokerSnapshot: ...
    def quotes(self, symbols: Iterable[str]) -> Mapping[str, Quote]: ...
    def place(self, order: PricedOrder) -> SubmitResult: ...
    def cancel(self, order_id: str) -> SubmitResult: ...
```

- **`snapshot(session)`**: one consistent read of cash, signed positions and every order
  created in that session, whoever placed it, each with its client tag. It also holds
  every order created before the session that is still open (working, partly filled or
  in an unknown state), because such an order can still trade. Orders created after
  the session are left out.
- **`quotes(symbols)`**: bid and ask, each stamped with the broker's own observation
  time, never the local clock. Symbols that cannot be quoted are left out.
- **`place(order)`**: sends one request tagged with the intent id, with no retries.
  - `SUBMITTED` when the broker acknowledged the order.
  - `REJECTED_BY_BROKER` only when the broker definitely refused it and no order exists.
  - `UNCERTAIN` (or an exception) for anything else, including an error reply that
    does not prove the order was refused.
- **`cancel(order_id)`**: the engine only calls it for orders whose tag is one of its
  own claims.
- A failed read raises `BrokerError`.

| Broker | Where | Transport |
|---|---|---|
| `SimulatedBroker` | `foundry_exec.core.simulated` | in memory, seeded; fault injection: lost reply, refusal, rogue order, unreported fees, overnight financing, stale quotes, unknown statuses, read failures |
| `AlpacaPaperBroker` | `foundry_exec.adapters.alpaca` | stdlib `urllib`. The trading host is the constant `https://paper-api.alpaca.markets`, the constructor takes no host, live keys (`AK...`) and a live `APCA_API_BASE_URL` are refused, and redirects are never followed |
| `MoomooPaperBroker` | `foundry_exec.adapters.moomoo` | an MCP `call_tool(name, args)` callable that you inject. Calls are checked against an allowlist: the only write tools are `sim_trade_input_order` and `sim_trade_cancel_order`, reads are an allowlist of `sim_trade_*` and `quote_*` tools, and `trading_*`, `crypto_*`, modify and replace tools are refused by name. The market is pinned to US (`100`) and is not configurable |

There is no Interactive Brokers adapter.
[`docs/WRITING_AN_ADAPTER.md`](https://github.com/JWHaan/foundry-exec/blob/main/docs/WRITING_AN_ADAPTER.md)
explains the contract and how to write an adapter, with a worked outline for IBKR
(paper ports only, `orderRef` as the client tag).

**Conformance contract.** Every adapter must pass
`foundry_exec.testing.broker_conformance`. The three shipped brokers run it in
[`tests/conformance/`](https://github.com/JWHaan/foundry-exec/tree/main/tests/conformance),
against in-process fakes of Alpaca's v2 API and Moomoo's MCP tools. The checks
(`BROKER_CHECKS`) are:

`account_id_is_stable_and_non_empty`, `quotes_are_timestamped_and_omit_unknown_symbols`,
`place_tags_the_order_and_it_is_visible_by_tag`, `snapshot_is_one_consistent_read`,
`snapshot_includes_filled_cancelled_and_rejected_orders`,
`snapshot_orders_are_scoped_to_the_session`, `snapshot_reports_foreign_orders`,
`snapshot_reports_open_orders_from_earlier_sessions`, `quote_time_is_the_brokers_own`,
`place_sends_exactly_one_request`, `unclear_reply_is_uncertain_and_never_retried`,
`definitive_refusal_is_rejected_with_no_order`,
`unknown_raw_status_is_classified_from_fills`, `cancel_works_on_an_open_order`,
`failed_read_raises_broker_error`.

A harness wraps your adapter and gives the checks hooks into its fake backend: fill,
hold or reject an order, lose the next reply, inject a foreign order, fail the next
read, and `age_quote(symbol, age)`, which makes the backend report that quote as
observed `age` ago so the suite can tell the broker's own time from the local clock.

```python
import pytest

from foundry_exec.testing.broker_conformance import broker_conformance_tests

SUITE = broker_conformance_tests(MyHarness)  # your adapter plus hooks into its fake backend


@pytest.mark.parametrize(("name", "check"), SUITE, ids=[n for n, _ in SUITE])
def test_my_broker(name, check):
    check()
```

## Claim stores

The claim store is what makes "at most one send per intent" true. The `ClaimStore`
protocol has:

- `claim_if_absent(claim, session_cap=None) -> bool`: atomic. Exactly one concurrent
  caller wins, and the claim is durable before `True` is returned.
- `append_result(intent_id, result)`: append-only.
- `get`, `claims(session)`, `results` and `latest_status`.

There is deliberately no release, delete or update method.

`SQLiteClaimStore` (WAL, `BEGIN IMMEDIATE`, triggers that refuse `UPDATE` and `DELETE`)
is the only backend shipped. No Postgres or Redis backend is planned.
`foundry_exec.testing.claimstore_conformance` is the published suite:

`claim_if_absent_is_atomic`, `eight_concurrent_threads_exactly_one_wins`,
`eight_concurrent_processes_exactly_one_wins`, `results_are_append_only`,
`no_release_api`, `claims_are_scoped_by_session`, `durable_across_reopen`,
`session_cap_under_concurrent_threads`, `session_cap_under_concurrent_processes`.

[`docs/CLAIM_STORES.md`](https://github.com/JWHaan/foundry-exec/blob/main/docs/CLAIM_STORES.md)
states the contract and says what a Postgres or Redis backend would need to pass the
suite.

## Command line

```text
foundry-exec demo [--keep DIR]              one simulated week, offline, no keys
foundry-exec init                           write foundry-exec.toml + my_strategy.py, adopt the baseline
foundry-exec check                          validate the config and reach the broker (read only)
foundry-exec preflight                      engine readiness (read only, records nothing)
foundry-exec run [--dry-run]                one trading session (--dry-run plans and prices, writes nothing)
foundry-exec reconcile [--end-of-day]       reconcile the ledger against the broker now
foundry-exec status [--events N]            halt state and recent audit events
foundry-exec resume --by NAME --reason TEXT a named human clears a halt
```

`run` trades only during a US regular session, weekdays 09:30 to 16:00 New York time,
even with the simulated broker. Outside those hours it exits 0 with
`session already closed`, and `preflight` reports the closed session. No holiday table
ships with the package. `foundry-exec demo` and the
[60-second quickstart](#60-second-quickstart) run on their own simulated clock, so they
trade at any time of day.

Every command except `demo` reads `--config` (default `./foundry-exec.toml`). `status`
and `resume` also accept `--state DIR` without a config file. Only `init` creates the
state folder; every other command fails with exit 1 if it is missing.

The config is strict. Unknown keys are refused, and so is anything that looks like a
secret, in every `[broker.*]` table, not only the selected one.

| Exit code | Meaning |
|---|---|
| 0 | OK. A session with nothing to trade, or a holiday, is OK. |
| 1 | Error: bad config, unreachable broker, missing state (only `init` creates it) or state bound to another account, or a failed invariant check in `demo` |
| 2 | Usage error (bad command line) |
| 3 | Halted: the engine is SUSPENDED or KILLED, or this command halted it. `check`, `preflight`, `run`, `reconcile` and `status` all return 3 while the engine is halted, even when the cause is gone, until a human runs `resume` |
| 4 | Degraded: the command ran but not normally. Examples: a failed preflight check, a strategy error, a reviewer that fell back, an order whose outcome is UNCERTAIN, a post-trade reconcile that could not read the broker, a run skipped because another run holds the lock, or no orders because a read failed or a quote was stale |

The config file is TOML. Unknown keys are errors, and broker credentials are refused in
the file:

```toml
state = "foundry-state"                 # claims.sqlite and state.sqlite live here
strategy = "my_strategy.py:MyStrategy"  # file.py:Class or package.module:Class
# data = "closes.csv"                   # optional date,symbol,close CSV for ctx.history()

[broker]
kind = "simulated"                      # simulated | alpaca | moomoo

[broker.simulated]                      # saved to <state>/simulated_broker.json between runs
account_id = "sim-paper"
cash = 100000
fee_per_order = "0.99"
prices = { AAPL = 230.0, MSFT = 440.0, GOOGL = 175.0 }

# [broker.alpaca]                       # paper only; keys come from APCA_API_KEY_ID and
# feed = "iex"                          # APCA_API_SECRET_KEY, never from this file

# [broker.moomoo]                       # paper only, over your MCP client
# acc_id = "your paper account id"
# call_tool = "my_mcp:call_tool"        # callable(name, arguments) -> dict
# quote_source = "my_mcp:quotes"        # optional; default is the MCP quote tool

[limits]                                # any RiskLimits field
max_position_weight = 0.05
max_order_notional = 10000.0
max_quote_age_minutes = 5

# [review]                              # optional plain-callable reviewers
# judge = "my_reviewers:judge"
# auditor = "my_reviewers:auditor"
# timeout_seconds = 60
```

## Market data

`ctx.history(symbol, bars)` reads from a `MarketData` source. The engine queries it with
the session as the end date, and the context also drops anything dated on or after the
session. Ways to supply data:

- **In the core:** `InMemoryMarketData`, from `{symbol: {date: close}}` or
  `{symbol: [Bar(date, close), ...]}` (any object with `.date` and `.close` works), and
  `load_csv(path)` for a `date,symbol,close` file.
- **Optional extras:** `from_pandas(df)` and `from_polars(df)`, in long or wide layout.

Quotes come from the broker with timestamps. A quote older than
`RiskLimits.max_quote_age` (default 5 minutes, at most 30), dated in the future, crossed
or outside the price collar withholds that order.

## Verification status

What has been tested, and what has not:

| Component | Status |
|---|---|
| Core, `SimulatedBroker`, CLI, quickstart | Tested in this repo on Python 3.11, 3.12 and 3.13. `mypy --strict` and ruff are clean. |
| Alpaca adapter | **Not verified live.** It has never run against a real Alpaca paper account. It is tested only against an in-process fake of the v2 API in this repo. |
| Moomoo adapter | **Not verified live in this repo.** It is tested only against a fake MCP server here. It derives from code that Foundry used against a Moomoo paper account, but the success replies of `sim_trade_input_order` and `sim_trade_cancel_order`, the codes for partial, rejected and expired orders, and the `quote_market_snapshot` row shape have not been checked against the live server. |
| OpenAI-compatible reviewer | Tested against a fake client only. |

Notes for Moomoo users:

- Foundry's own MCP permission setup allowed `quote_stock_quote` and
  `quote_order_book`, but not `quote_market_snapshot`. A setup copied from Foundry may
  therefore deny the default quote tool. Pass `quote_source=` to supply quotes another
  way.
- A non-zero `ret_code` from `sim_trade_input_order` or `sim_trade_cancel_order` is a
  definite refusal only when its message is on a short allowlist (`REFUSAL_MESSAGES`,
  for example "backend business error", which Foundry saw live, and "insufficient"
  buying power). Any other non-zero reply, such as a timeout or a gateway error, may
  come after the order was created, so it is recorded UNCERTAIN and reconciliation
  looks for the order by its tag. The allowlist messages other than "backend business
  error" have not been checked against the live server.
- Moomoo has no allowed open-orders tool, so the adapter finds older open orders by
  reading `sim_trade_history_order_list` over the 7 days before the session
  (`OPEN_ORDER_LOOKBACK_DAYS`). An order resting for longer than that is not seen.
- The adapter does not know Moomoo's code for an expired day order. If a day order is
  left at the close with an unmapped code and nothing filled, it is UNKNOWN_UNFILLED,
  which counts as open, so the end-of-day reconcile suspends until the code is checked
  and mapped.
- Order-history paging fails closed: a reply must carry a `pagination` object with a
  boolean `has_more` (and a `next_key` when it is true). A full page without one, or an
  order repeated across pages, fails the read.

## Broker status

| Broker | Status |
|---|---|
| `SimulatedBroker` (core) | **Reference implementation.** Passes the full broker conformance suite on every CI run, on Python 3.11 to 3.13. It is a simulator: it shows how the engine behaves, not how a real broker fills orders. |
| `AlpacaPaperBroker` (REST) | **Verified against the mock protocol conformance suite; live paper API verification pending community feedback.** |
| `MoomooPaperBroker` (MCP) | **Verified against the mock protocol conformance suite; live paper API verification pending community feedback.** |

If you run an adapter against a real paper account, please open an issue with what you
saw, whether it worked or not.

## Operating systems

| OS | Status |
|---|---|
| Linux | Tested: the whole suite runs in CI on Ubuntu, including the file lock and SQLite claim-store concurrency checks. |
| macOS | Supported: the whole suite runs in CI on macOS (Python 3.12). |
| Windows | **Experimental.** The run lock uses `msvcrt.locking`, which type-checks but has never run in CI. Claim-store atomicity comes from SQLite and does not depend on that lock. |

## Known limitations

- **An unclaimed order kills again on every reconcile while it is visible.** The KILL
  fires because the order is in the session's order list, and there is no way to
  acknowledge a foreign order. It is visible for the rest of its session, and on later
  sessions too while it is still open. Make sure it is finished or cancelled at the
  broker, then resume after the session has rolled over, as the quickstart does on
  Friday.
- **Reconcile does not take the run lock.** `reconcile` and `end_of_day` only read the
  broker and record what they find, so they may run beside a session; a halt they
  raise is seen by the session before its next send.
- **Windows file locking is experimental.** See [Operating systems](#operating-systems).
- **Preflight is lenient on explainable drift.** It reports cash drift that the guard
  could explain (fees or financing within the caps) as OK, with a note such as "would
  record financing 5.819". Foundry's own preflight failed on any drift.
- **Positions must be whole shares.** Fractional positions stop the session.
- **Alpaca order replies.** Only HTTP 200 with an order id counts as `SUBMITTED`. Any
  other success-like reply is recorded UNCERTAIN, which blocks new orders until
  reconciliation finds the order by its tag (and suspends if it never appears).

## Development

```bash
pip install -e ".[dev,pandas,polars]"
python -m pytest
ruff check . && ruff format --check .
mypy --strict foundry_exec
```

CI runs these on Python 3.11, 3.12 and 3.13. It also runs the tests without any
extras, and builds the wheel and smoke-tests it in a clean virtual environment.

## Background

foundry-exec is the execution layer of
[Foundry](https://github.com/JWHaan/foundry-submission), a multi-agent paper-trading
system. Foundry's rule was "agents decide what, code decides whether". The
case-study repository has the incident write-ups that the regression tests here
replay.

License: MIT. See
[LICENSE](https://github.com/JWHaan/foundry-exec/blob/main/LICENSE) and
[CHANGELOG.md](https://github.com/JWHaan/foundry-exec/blob/main/CHANGELOG.md).
