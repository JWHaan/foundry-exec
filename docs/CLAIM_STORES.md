# Claim stores

The claim store is what makes "at most one send per intent" true. Before the engine
hands an order to a broker, it writes a durable claim for the order's intent id. Only
the caller whose claim was written may send that order. A claim is never released, not
after a crash, a timeout, a refusal or a restart, so an intent can never be sent twice.
What the broker answered is appended next to the claim as a separate result row.

`SQLiteClaimStore` is the only backend that ships. This page states the contract, shows
how to check a backend against it, and says what a Postgres or Redis backend would have
to do to pass. Neither of those ships, and none is planned.

## The contract

```python
class ClaimStore(Protocol):
    def claim_if_absent(self, claim: ClaimRecord, session_cap: int | None = None) -> bool: ...
    def append_result(
        self, intent_id: str, result: SubmitResult, at: datetime | None = None
    ) -> None: ...
    def get(self, intent_id: str) -> ClaimRecord | None: ...
    def claims(self, session: date | None = None) -> list[ClaimRecord]: ...
    def results(self, intent_id: str) -> list[ResultRecord]: ...
    def latest_status(self, intent_id: str) -> SubmitStatus | None: ...
```

| Method | Must |
|---|---|
| `claim_if_absent` | Atomically write the claim and return `True`, unless the intent id is already claimed, or the claim's own session already holds `session_cap` claims; then write nothing and return `False`. Exactly one of any number of concurrent callers wins, across threads, processes and machines. The write is durable (committed, synced) before it returns `True`. |
| `append_result` | Append one result row for a claimed intent. Never change the claim or an earlier result. Raise `ClaimError` if the intent was never claimed. |
| `get` | The claim exactly as written (same session, quantity, `Decimal` limit price, aware `claimed_at`), or `None`. |
| `claims(session)` | Every claim, or only the claims whose own session is `session`, oldest first. |
| `results` | Every result for the intent, in the order appended. |
| `latest_status` | `None` if never claimed, `CLAIMED` if claimed with no result yet, otherwise the last appended status. |

There is deliberately **no** release, delete, update, replace or expire method, and a
conforming store must not add one. A store that can release a claim can send an order
twice.

Three rules follow from Foundry's incidents and are easy to get wrong:

* **The session is part of the claim, for good** (incident 2026-11-27). Store the claim's
  own session date and filter on it. Never derive it from the time of the read.
* **The session cap is checked inside the same atomic step as the insert.** Counting
  claims first and inserting later lets concurrent claimers overshoot the cap.
* **A result never replaces anything.** An UNCERTAIN result followed by a SUBMITTED one
  found by reconciliation keeps both rows, in order.

## How SQLiteClaimStore meets it

* WAL journal, `synchronous=FULL`, and a fresh connection per call, so the file can be
  shared by threads and processes.
* `claim_if_absent` opens `BEGIN IMMEDIATE`, which takes the database write lock before
  the existence check and the session count. The check, the cap and the insert therefore
  run as one serialised step, and the claim is committed before `True` is returned.
* Triggers refuse every `UPDATE` and `DELETE` on claims and results, and any `INSERT`
  that would replace an existing row (`INSERT OR REPLACE` deletes without firing delete
  triggers, so it is refused up front). Not even raw SQL against the file can release
  a claim; `tests/conformance/test_sqlite_claimstore.py` checks this.

## The conformance suite

`foundry_exec.testing.claimstore_conformance` is published with the package. It uses
only the standard library and needs no pytest. Each check is a plain function that
raises `AssertionError`:

| Check | What it proves |
|---|---|
| `claim_if_absent_is_atomic` | The first claim wins; a later claim of the same intent, even with different economics, loses and changes nothing. |
| `eight_concurrent_threads_exactly_one_wins` | 8 threads released by a barrier claim one intent: exactly one wins, and the stored claim is the winner's. |
| `eight_concurrent_processes_exactly_one_wins` | The same race with 8 processes (`spawn` start method), each opening its own handle on the store. |
| `results_are_append_only` | Several results are all kept, in order, with their timestamps; the claim row is unchanged; a result for an unclaimed intent raises `ClaimError` and creates nothing. |
| `no_release_api` | Neither the `ClaimStore` protocol nor the store exposes a public method whose name contains release, unclaim, delete, remove, update, clear, reset, discard, purge, drop, truncate, expire, overwrite, replace, revoke or pop. |
| `claims_are_scoped_by_session` | `claims(session)` returns that session's claims only, oldest first; the cap counts only the claim's own session; `session_cap=0` admits nothing. |
| `durable_across_reopen` | Claims and results survive closing and reopening the store, exactly; a second location is an independent store. |
| `session_cap_under_concurrent_threads` | 8 threads claim 8 different intents with `session_cap=3`: exactly 3 win. |
| `session_cap_under_concurrent_processes` | The same with 8 processes. |

### Running it

The suite takes a *factory*: `factory(location)` opens, or reopens, the store at
`location`. `location` is a path inside a fresh, empty temporary directory. A file-based
backend may create a file there; a server-based backend should derive an isolated
namespace (schema, key prefix) from it. Calling the factory again with the **same**
location must open the **same** durable store, and a different location must be an
independent store.

```python
from foundry_exec.core.claims import SQLiteClaimStore
from foundry_exec.testing.claimstore_conformance import run_claimstore_conformance

report = run_claimstore_conformance(SQLiteClaimStore)
print(report.passed, report.skipped)
```

`run_claimstore_conformance` raises `AssertionError` listing every check that failed.
With pytest, parametrize one test per check:

```python
import pytest
from foundry_exec.testing.claimstore_conformance import claimstore_conformance_tests

SUITE = claimstore_conformance_tests(MyClaimStore)


@pytest.mark.parametrize(("name", "check"), SUITE, ids=[n for n, _ in SUITE])
def test_my_claim_store(name, check):
    check()
```

The process checks send the factory to spawned processes, so it must be picklable: a
class, or a function defined at module level. If it is not, or you pass
`processes=False`, those two checks are skipped and reported in `report.skipped`. That
is only acceptable for a store that is never shared between processes; anything shared
between processes or machines must pass them.

The suite cannot prove crash durability (it closes and reopens the store; it does not
pull the power) or behaviour under a network partition. For a server backend those are
your responsibility; the notes below say what to look for.

## What a Postgres backend would need (not shipped)

* **Schema.** A `claims` table with `intent_id` as the primary key and an index on
  `session`; a `results` table with a `bigserial`/identity sequence and a foreign key to
  the claim. Store `limit_price` as `numeric` (never float) and `claimed_at` as
  `timestamptz`.
* **Atomic claim with cap.** In one transaction: take a lock that serialises claimers of
  the same session, for example `SELECT pg_advisory_xact_lock(hashtext(session))`, then
  count the session's claims, then `INSERT ... ON CONFLICT (intent_id) DO NOTHING` and
  treat "no row inserted" as a lost claim. `ON CONFLICT DO NOTHING` alone makes the
  claim atomic but not the cap: without the lock (or `SERIALIZABLE` isolation with a
  retry on serialization failure) concurrent claimers can exceed `session_cap`.
* **Durability.** Return `True` only after `COMMIT` has succeeded with
  `synchronous_commit` on. If the commit outcome is unknown (the connection dropped),
  do not return `False`: raise. The engine then sends nothing, and the next read
  shows whether the claim exists.
* **Append-only.** Grant the application role `INSERT` and `SELECT` only, and add
  `BEFORE UPDATE OR DELETE` triggers that raise, plus a rule or trigger against
  `TRUNCATE`. `ON CONFLICT DO UPDATE` must never be used on either table.
* **Session scoping.** Filter `claims(session)` on the stored `session` column, ordered
  by `claimed_at, intent_id`.
* **Factory.** Derive a schema name from `location` (for example a hash of the path),
  create it if missing, and make the factory a picklable class so the process checks run.

## What a Redis backend would need (not shipped)

Redis can pass the suite only with care, and only with durable persistence:

* **Atomic claim with cap.** Do the existence check, the session count and both writes in
  one Lua script (or a `MULTI` under `WATCH` with retry): `HSETNX claim:<id>` (or
  `SET claim:<id> <json> NX`), `SCARD session:<date>` against the cap, then
  `SADD session:<date> <id>` and `ZADD claims <claimed_at> <id>` for ordering. A plain
  `SET NX` followed by a separate `SADD` is not atomic with the cap.
* **Durability.** Run with `appendonly yes` and `appendfsync always`; with the default
  `everysec` a crash can lose a claim that was already reported as won, and the intent
  could then be sent again. Use `WAIT` for replicas if failover is possible, since an
  asynchronous replica that is promoted can lack the claim.
* **No release.** Never set a TTL on claim or result keys, do not call `DEL`/`UNLINK` on
  them, and use a `noeviction` memory policy so Redis cannot evict a claim under memory
  pressure. Disable or rename `FLUSHDB`/`FLUSHALL` for the application user (ACLs).
* **Append-only results.** `RPUSH results:<id> <json>` per result; never `LSET` or
  `LTRIM`. Check the claim exists in the same script that appends, and raise
  `ClaimError` if it does not.
* **Factory.** Derive a key prefix from `location` so each check runs in its own
  namespace, and make the factory picklable.

If you build either backend, run the full suite (threads and processes) against a real
server in CI before the engine uses it. A backend that has not passed every check is not
a claim store.
