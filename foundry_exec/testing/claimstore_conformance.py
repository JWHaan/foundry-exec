"""The claim-store conformance suite. Any ``ClaimStore`` backend must pass it.

The claim store is what makes "at most one send per intent" true: the engine writes a
durable claim before it calls the broker, and only the caller whose claim is written may
send. A backend that lets two callers win the same intent, loses a claim on restart, or
lets anyone release a claim breaks that guarantee silently. These checks look for
exactly those failures.

Usage, with a *factory* that opens (or reopens) a store at a location::

    from foundry_exec.core.claims import SQLiteClaimStore
    from foundry_exec.testing.claimstore_conformance import run_claimstore_conformance

    run_claimstore_conformance(SQLiteClaimStore)

The factory is called as ``factory(location)``. ``location`` is a path inside a fresh,
empty temporary directory that does not exist yet; a file-based backend may create a
file there, a server-based backend may derive a schema or key prefix from it. Calling
the factory again with the **same** location must open the **same** durable store (the
durability check depends on it); a different location must be an independent store.

The process check runs 8 claimers in separate processes started with the ``spawn``
method, so the factory must be picklable (a class, or a function defined at module
level). If it is not, or if you pass ``processes=False``, the process checks are skipped
and reported as skipped. A backend that is only ever used from one process may do that;
any backend shared between processes or machines should pass them.

Every check is a plain function that raises ``AssertionError``. Nothing here needs pytest;
``claimstore_conformance_tests(factory)`` returns ``(name, fn)`` pairs to parametrize a
pytest test with, one test per check.
"""

from __future__ import annotations

import gc
import multiprocessing
import pickle
import queue
import tempfile
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from multiprocessing.synchronize import Barrier as ProcessBarrier
from pathlib import Path
from typing import Any

from foundry_exec.core.claims import ClaimError, ClaimRecord, ClaimStore
from foundry_exec.core.types import Side, SubmitResult, SubmitStatus

#: ``factory(location)`` opens, or reopens, the store at ``location``.
ClaimStoreFactory = Callable[[Path], ClaimStore]

#: How many concurrent claimers race in the concurrency checks.
CLAIMERS = 8
#: Seconds a concurrency check waits for its claimers before failing.
CONCURRENCY_TIMEOUT = 120.0

#: Public method names that would let someone undo a claim or a result. A conforming
#: store exposes none of them (any name containing one of these words is refused).
FORBIDDEN_VERBS = (
    "release",
    "unclaim",
    "delete",
    "remove",
    "update",
    "clear",
    "reset",
    "discard",
    "purge",
    "drop",
    "truncate",
    "expire",
    "overwrite",
    "replace",
    "revoke",
    "pop",
)

SESSION = date(2026, 12, 7)
OTHER_SESSION = date(2026, 12, 8)
T0 = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


def _claim(
    intent_id: str,
    *,
    session: date = SESSION,
    quantity: int = 10,
    price: str = "50.08",
    claimed_at: datetime = T0,
    symbol: str = "AAA",
    side: Side = Side.BUY,
) -> ClaimRecord:
    return ClaimRecord(
        intent_id=intent_id,
        session=session,
        account_id="conformance-acct",
        symbol=symbol,
        side=side,
        quantity=quantity,
        limit_price=Decimal(price),
        claimed_at=claimed_at,
    )


def _same_claim(stored: ClaimRecord | None, expected: ClaimRecord, what: str) -> None:
    assert stored is not None, f"{what}: claim {expected.intent_id} is missing"
    assert stored.intent_id == expected.intent_id, f"{what}: intent id changed"
    assert stored.session == expected.session, f"{what}: session changed"
    assert stored.account_id == expected.account_id, f"{what}: account changed"
    assert stored.symbol == expected.symbol, f"{what}: symbol changed"
    assert stored.side is expected.side, f"{what}: side changed"
    assert stored.quantity == expected.quantity, f"{what}: quantity changed"
    assert isinstance(stored.limit_price, Decimal), f"{what}: limit price is not a Decimal"
    assert stored.limit_price == expected.limit_price, f"{what}: limit price changed"
    assert stored.claimed_at == expected.claimed_at, f"{what}: claimed_at changed"
    assert stored.claimed_at.tzinfo is not None, f"{what}: claimed_at lost its time zone"


# --------------------------------------------------------------------- concurrency


def _race_threads(
    store: ClaimStore, claims: Sequence[ClaimRecord], session_cap: int | None
) -> list[bool]:
    """Every claim is attempted by its own thread, all released at once."""

    barrier = threading.Barrier(len(claims))
    results: list[bool | BaseException | None] = [None] * len(claims)

    def worker(index: int) -> None:
        try:
            barrier.wait(CONCURRENCY_TIMEOUT)
            results[index] = store.claim_if_absent(claims[index], session_cap=session_cap)
        except BaseException as exc:
            results[index] = exc

    threads = [
        threading.Thread(target=worker, args=(i,), name=f"claimer-{i}", daemon=True)
        for i in range(len(claims))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(CONCURRENCY_TIMEOUT)
    assert not any(t.is_alive() for t in threads), "a claimer thread never finished"
    errors = [r for r in results if isinstance(r, BaseException)]
    assert not errors, f"claim_if_absent raised under concurrency: {errors[0]!r}"
    won: list[bool] = []
    for value in results:
        assert isinstance(value, bool), f"claim_if_absent returned {value!r}, not a bool"
        won.append(value)
    return won


def _claim_in_child(
    factory: ClaimStoreFactory,
    location: Path,
    claim: ClaimRecord,
    session_cap: int | None,
    barrier: ProcessBarrier,
    answers: Any,
    index: int,
) -> None:
    """Runs in a spawned process: open the store, wait for the others, claim once."""

    try:
        store = factory(location)
        barrier.wait(CONCURRENCY_TIMEOUT)
        answers.put((index, store.claim_if_absent(claim, session_cap=session_cap)))
    except BaseException as exc:
        answers.put((index, f"{type(exc).__name__}: {exc}"))


def _race_processes(
    factory: ClaimStoreFactory,
    location: Path,
    claims: Sequence[ClaimRecord],
    session_cap: int | None,
) -> list[bool]:
    """Every claim is attempted by its own spawned process, all released at once."""

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(len(claims))
    answers = ctx.Queue()
    workers = [
        ctx.Process(
            target=_claim_in_child,
            args=(factory, location, claim, session_cap, barrier, answers, index),
            name=f"claimer-{index}",
            daemon=True,
        )
        for index, claim in enumerate(claims)
    ]
    for worker in workers:
        worker.start()
    got: dict[int, object] = {}
    try:
        while len(got) < len(claims):
            index, value = answers.get(timeout=CONCURRENCY_TIMEOUT)
            got[int(index)] = value
    except queue.Empty:
        raise AssertionError(
            f"only {len(got)} of {len(claims)} claimer processes answered"
        ) from None
    finally:
        for worker in workers:
            worker.join(CONCURRENCY_TIMEOUT)
            if worker.is_alive():
                worker.kill()
        answers.close()
    won: list[bool] = []
    for index in range(len(claims)):
        value = got[index]
        assert isinstance(value, bool), f"claimer process {index} failed: {value}"
        won.append(value)
    return won


def _racers(intent_id: str) -> list[ClaimRecord]:
    """Eight different records for the same intent: whoever wins, the store must keep
    exactly that record."""

    return [
        _claim(intent_id, quantity=10 + i, claimed_at=T0 + timedelta(microseconds=i))
        for i in range(CLAIMERS)
    ]


def _assert_one_winner(store: ClaimStore, racers: Sequence[ClaimRecord], won: list[bool]) -> None:
    assert won.count(True) == 1, f"{won.count(True)} of {len(won)} concurrent claimers won"
    winner = racers[won.index(True)]
    _same_claim(store.get(winner.intent_id), winner, "after the race")
    assert len(store.claims(SESSION)) == 1, "the race left more than one claim"


# --------------------------------------------------------------------------- checks


def check_claim_if_absent_is_atomic(factory: ClaimStoreFactory, location: Path) -> None:
    """The first claim wins; any later claim of the same intent loses and changes nothing."""

    store = factory(location)
    first = _claim("intent-a")
    assert store.get("intent-a") is None, "get() found a claim that was never written"
    assert store.latest_status("intent-a") is None, "latest_status of an unclaimed intent"
    assert store.claim_if_absent(first) is True, "the first claim must win"
    assert store.latest_status("intent-a") is SubmitStatus.CLAIMED
    # The same id again, even with different economics, loses and does not overwrite.
    rival = _claim("intent-a", quantity=99, price="1.00", claimed_at=T0 + timedelta(hours=1))
    assert store.claim_if_absent(rival) is False, "a second claim of one intent won"
    assert store.claim_if_absent(first) is False, "re-claiming the same record won"
    _same_claim(store.get("intent-a"), first, "after a losing claim")
    assert store.claim_if_absent(_claim("intent-b")) is True, "a different intent must win"
    assert [c.intent_id for c in store.claims()] == ["intent-a", "intent-b"]


def check_eight_concurrent_threads_exactly_one_wins(
    factory: ClaimStoreFactory, location: Path
) -> None:
    """8 threads claim the same intent at once: exactly one wins."""

    store = factory(location)
    racers = _racers("intent-race-threads")
    _assert_one_winner(store, racers, _race_threads(store, racers, None))


def check_eight_concurrent_processes_exactly_one_wins(
    factory: ClaimStoreFactory, location: Path
) -> None:
    """8 processes, each with its own handle on the store, claim the same intent at
    once: exactly one wins."""

    factory(location)  # create the store (schema, file) before the race
    racers = _racers("intent-race-processes")
    won = _race_processes(factory, location, racers, None)
    _assert_one_winner(factory(location), racers, won)


def check_results_are_append_only(factory: ClaimStoreFactory, location: Path) -> None:
    """Every appended result is kept, in order; the claim itself never changes."""

    store = factory(location)
    claim = _claim("intent-r")
    assert store.claim_if_absent(claim)
    assert store.results("intent-r") == [], "a fresh claim already has results"
    answers = [
        SubmitResult(SubmitStatus.UNCERTAIN, None, "timeout"),
        SubmitResult(SubmitStatus.SUBMITTED, "B-1", "found by reconciliation"),
        SubmitResult(SubmitStatus.UNCERTAIN, "B-1", "late duplicate reply"),
    ]
    for offset, answer in enumerate(answers):
        store.append_result("intent-r", answer, T0 + timedelta(seconds=offset + 1))
        assert store.latest_status("intent-r") is answer.status, "latest_status is not the last"
    rows = store.results("intent-r")
    assert [(r.status, r.broker_order_id, r.message) for r in rows] == [
        (a.status, a.broker_order_id, a.message) for a in answers
    ], "results were lost, merged or reordered"
    assert all(r.intent_id == "intent-r" for r in rows)
    seqs = [r.seq for r in rows]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs), "result order is not stable"
    assert [r.recorded_at for r in rows] == [
        T0 + timedelta(seconds=i + 1) for i in range(len(answers))
    ], "recorded_at was not kept"
    _same_claim(store.get("intent-r"), claim, "after appending results")
    assert store.claim_if_absent(claim) is False, "a claim with results was claimable again"
    # A result needs a claim: appending to an intent that was never claimed is refused.
    try:
        store.append_result("intent-never", SubmitResult(SubmitStatus.SUBMITTED, "B-9"), T0)
    except ClaimError:
        pass
    else:
        raise AssertionError("append_result accepted a result for an unclaimed intent")
    assert store.get("intent-never") is None, "a refused result created a claim"
    assert store.results("intent-never") == []


def check_no_release_api(factory: ClaimStoreFactory, location: Path) -> None:
    """Neither the protocol nor the store offers any way to release, delete or update."""

    store = factory(location)
    assert isinstance(store, ClaimStore), "the store does not implement ClaimStore"
    for owner, names in (
        ("ClaimStore protocol", [n for n in dir(ClaimStore) if not n.startswith("_")]),
        (type(store).__name__, [n for n in dir(store) if not n.startswith("_")]),
    ):
        offending = sorted(n for n in names if any(v in n.lower() for v in FORBIDDEN_VERBS))
        assert not offending, f"{owner} exposes {offending}: claims must never be released"


def check_claims_are_scoped_by_session(factory: ClaimStoreFactory, location: Path) -> None:
    """Each claim keeps its own session for good; reads and caps are per session."""

    store = factory(location)
    early = _claim("intent-s1", claimed_at=T0)
    late = _claim("intent-s2", claimed_at=T0 + timedelta(minutes=1))
    other = _claim("intent-o1", session=OTHER_SESSION, claimed_at=T0 + timedelta(days=1))
    for claim in (other, late, early):
        assert store.claim_if_absent(claim)
    assert [c.intent_id for c in store.claims(SESSION)] == ["intent-s1", "intent-s2"], (
        "claims(session) must return that session's claims, oldest first"
    )
    assert [c.intent_id for c in store.claims(OTHER_SESSION)] == ["intent-o1"]
    assert store.claims(date(2026, 12, 9)) == []
    assert [c.intent_id for c in store.claims()] == ["intent-s1", "intent-s2", "intent-o1"]
    assert all(c.session == SESSION for c in store.claims(SESSION))
    _same_claim(store.get("intent-o1"), other, "another session's claim")
    # The cap counts the claim's own session only.
    assert store.claim_if_absent(_claim("intent-s3"), session_cap=2) is False, (
        "session_cap=2 admitted a third claim for the session"
    )
    third = _claim("intent-o2", session=OTHER_SESSION, claimed_at=T0 + timedelta(days=1, hours=1))
    assert store.claim_if_absent(third, session_cap=2) is True, (
        "another session's claims counted against this session's cap"
    )
    assert store.claim_if_absent(_claim("intent-z", session=date(2026, 12, 9)), session_cap=0) is (
        False
    ), "session_cap=0 admitted a claim"
    assert store.get("intent-s3") is None and store.get("intent-z") is None


def check_durable_across_reopen(factory: ClaimStoreFactory, location: Path) -> None:
    """Claims and results survive closing and reopening the store, exactly."""

    store = factory(location)
    claim = _claim("intent-d", quantity=37, price="123.4567", side=Side.SELL, symbol="BF.B")
    assert store.claim_if_absent(claim)
    store.append_result("intent-d", SubmitResult(SubmitStatus.UNCERTAIN, None, "lost reply"), T0)
    close = getattr(store, "close", None)
    if callable(close):
        close()
    del store
    gc.collect()

    reopened = factory(location)
    _same_claim(reopened.get("intent-d"), claim, "after reopening")
    assert reopened.latest_status("intent-d") is SubmitStatus.UNCERTAIN
    assert [r.message for r in reopened.results("intent-d")] == ["lost reply"]
    assert reopened.claim_if_absent(claim) is False, "a reopened store forgot a claim"
    assert [c.intent_id for c in reopened.claims(SESSION)] == ["intent-d"]

    with tempfile.TemporaryDirectory(prefix="claimstore-other-") as other:
        independent = factory(Path(other) / "store")
        assert independent.get("intent-d") is None, "two locations share one store"


def _cap_racers(session: date) -> list[ClaimRecord]:
    return [
        _claim(f"intent-cap-{session.isoformat()}-{i}", session=session, claimed_at=T0)
        for i in range(CLAIMERS)
    ]


def check_session_cap_under_concurrent_threads(factory: ClaimStoreFactory, location: Path) -> None:
    """8 threads claim 8 different intents with ``session_cap=3``: exactly 3 win."""

    store = factory(location)
    racers = _cap_racers(SESSION)
    won = _race_threads(store, racers, 3)
    assert won.count(True) == 3, f"session_cap=3 admitted {won.count(True)} claims"
    assert len(store.claims(SESSION)) == 3, "the session holds more claims than its cap"
    assert {c.intent_id for c in store.claims(SESSION)} == {
        c.intent_id for c, w in zip(racers, won, strict=True) if w
    }, "stored claims differ from the winners"


def check_session_cap_under_concurrent_processes(
    factory: ClaimStoreFactory, location: Path
) -> None:
    """8 processes claim 8 different intents with ``session_cap=3``: exactly 3 win."""

    factory(location)
    racers = _cap_racers(SESSION)
    won = _race_processes(factory, location, racers, 3)
    assert won.count(True) == 3, f"session_cap=3 admitted {won.count(True)} claims"
    assert len(factory(location).claims(SESSION)) == 3


# ---------------------------------------------------------------------------- runner

Check = Callable[[ClaimStoreFactory, Path], None]

#: Every check, in the order the suite runs them.
CHECKS: tuple[tuple[str, Check], ...] = (
    ("claim_if_absent_is_atomic", check_claim_if_absent_is_atomic),
    (
        "eight_concurrent_threads_exactly_one_wins",
        check_eight_concurrent_threads_exactly_one_wins,
    ),
    (
        "eight_concurrent_processes_exactly_one_wins",
        check_eight_concurrent_processes_exactly_one_wins,
    ),
    ("results_are_append_only", check_results_are_append_only),
    ("no_release_api", check_no_release_api),
    ("claims_are_scoped_by_session", check_claims_are_scoped_by_session),
    ("durable_across_reopen", check_durable_across_reopen),
    ("session_cap_under_concurrent_threads", check_session_cap_under_concurrent_threads),
    ("session_cap_under_concurrent_processes", check_session_cap_under_concurrent_processes),
)

#: Checks that need a factory that can be sent to a spawned process.
PROCESS_CHECKS = frozenset(
    {"eight_concurrent_processes_exactly_one_wins", "session_cap_under_concurrent_processes"}
)


def process_shareable(factory: ClaimStoreFactory) -> bool:
    """True when ``factory`` can be pickled and so sent to a spawned process."""

    try:
        pickle.dumps(factory)
    except Exception:
        return False
    return True


@dataclass(frozen=True, slots=True)
class ClaimStoreConformanceReport:
    """What ran. ``run_claimstore_conformance`` raises before returning on any failure."""

    passed: tuple[str, ...]
    skipped: dict[str, str] = field(default_factory=dict)  # check name -> why


def _bind(factory: ClaimStoreFactory, check: Check) -> Callable[[], None]:
    def run() -> None:
        with tempfile.TemporaryDirectory(prefix="claimstore-conformance-") as folder:
            check(factory, Path(folder) / "store")

    run.__name__ = check.__name__
    run.__doc__ = check.__doc__
    return run


def claimstore_conformance_tests(
    factory: ClaimStoreFactory, *, processes: bool | None = None
) -> list[tuple[str, Callable[[], None]]]:
    """``(name, fn)`` for every check, each ``fn`` using its own temporary location.

    ``processes=None`` includes the process checks when the factory is picklable;
    ``False`` leaves them out; ``True`` includes them regardless (they then fail for a
    factory that cannot be sent to another process).
    """

    include = process_shareable(factory) if processes is None else processes
    return [
        (name, _bind(factory, check))
        for name, check in CHECKS
        if include or name not in PROCESS_CHECKS
    ]


def run_claimstore_conformance(
    factory: ClaimStoreFactory, *, processes: bool | None = None
) -> ClaimStoreConformanceReport:
    """Run every check against ``factory``. Raises ``AssertionError`` naming each check
    that failed; otherwise returns which checks passed and which were skipped."""

    include = process_shareable(factory) if processes is None else processes
    passed: list[str] = []
    skipped: dict[str, str] = {}
    failures: list[str] = []
    for name, check in CHECKS:
        if name in PROCESS_CHECKS and not include:
            skipped[name] = "factory is not process-shareable (not picklable)"
            continue
        try:
            _bind(factory, check)()
        except Exception as exc:
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
        else:
            passed.append(name)
    if failures:
        raise AssertionError("claim-store conformance failed:\n  " + "\n  ".join(failures))
    return ClaimStoreConformanceReport(tuple(passed), skipped)


__all__ = [
    "CHECKS",
    "CLAIMERS",
    "FORBIDDEN_VERBS",
    "PROCESS_CHECKS",
    "ClaimStoreConformanceReport",
    "ClaimStoreFactory",
    "check_claim_if_absent_is_atomic",
    "check_claims_are_scoped_by_session",
    "check_durable_across_reopen",
    "check_eight_concurrent_processes_exactly_one_wins",
    "check_eight_concurrent_threads_exactly_one_wins",
    "check_no_release_api",
    "check_results_are_append_only",
    "check_session_cap_under_concurrent_processes",
    "check_session_cap_under_concurrent_threads",
    "claimstore_conformance_tests",
    "process_shareable",
    "run_claimstore_conformance",
]
