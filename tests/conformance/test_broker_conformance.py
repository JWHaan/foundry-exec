"""Every shipped broker adapter passes the published broker conformance suite.

Each check runs against SimulatedBroker, AlpacaPaperBroker (fake v2 server) and
MoomooPaperBroker (fake MCP). No network.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from foundry_exec.testing.broker_conformance import (
    BROKER_CHECKS,
    BrokerHarness,
    Check,
    broker_conformance_tests,
    run_broker_conformance,
)
from tests.conformance.broker_harnesses import (
    HARNESSES,
    AlpacaHarness,
    MoomooHarness,
    SimulatedHarness,
)


@pytest.mark.parametrize("backend", sorted(HARNESSES))
@pytest.mark.parametrize(("name", "check"), BROKER_CHECKS, ids=[n for n, _ in BROKER_CHECKS])
def test_broker_conformance(backend: str, name: str, check: Check) -> None:
    check(HARNESSES[backend])


@pytest.mark.parametrize("backend", sorted(HARNESSES))
def test_run_broker_conformance_passes_every_check(backend: str) -> None:
    assert run_broker_conformance(HARNESSES[backend]) == [n for n, _ in BROKER_CHECKS]


def test_suite_reports_a_broken_adapter() -> None:
    """An adapter that retries an unclear placement fails the suite, by name."""

    class RetryingHarness(MoomooHarness):
        def __init__(self) -> None:
            super().__init__()
            original = self.adapter.place

            def place_with_retry(order):  # type: ignore[no-untyped-def]
                result = original(order)
                return original(order) if result.status.value == "uncertain" else result

            self.adapter.place = place_with_retry  # type: ignore[method-assign]

    with pytest.raises(AssertionError) as failure:
        run_broker_conformance(
            RetryingHarness, only=["unclear_reply_is_uncertain_and_never_retried"]
        )
    assert "unclear_reply_is_uncertain_and_never_retried" in str(failure.value)


def test_suite_catches_an_adapter_that_drops_untagged_orders() -> None:
    class FilteringHarness(MoomooHarness):
        def __init__(self) -> None:
            super().__init__()
            original = self.adapter.snapshot

            def only_ours(session):  # type: ignore[no-untyped-def]
                snap = original(session)
                from dataclasses import replace

                return replace(snap, orders=tuple(o for o in snap.orders if o.client_tag))

            self.adapter.snapshot = only_ours  # type: ignore[method-assign]

    with pytest.raises(AssertionError, match="snapshot_reports_foreign_orders"):
        run_broker_conformance(FilteringHarness, only=["snapshot_reports_foreign_orders"])


def test_suite_catches_an_adapter_that_stamps_quotes_with_now() -> None:
    """Stamping quotes with the local clock would hide a stale price from the gate."""

    class RestampingHarness(AlpacaHarness):
        def __init__(self) -> None:
            super().__init__()
            original = self.adapter.quotes

            def restamped(symbols):  # type: ignore[no-untyped-def]
                return {s: replace(q, at=self.clock()) for s, q in original(symbols).items()}

            self.adapter.quotes = restamped  # type: ignore[method-assign]

    with pytest.raises(AssertionError, match="quote_time_is_the_brokers_own"):
        run_broker_conformance(RestampingHarness)
    # Every other check still passes: only the new one catches it.
    others = [n for n, _ in BROKER_CHECKS if n != "quote_time_is_the_brokers_own"]
    assert run_broker_conformance(RestampingHarness, only=others) == others


def test_suite_catches_an_adapter_that_reads_only_the_session_window() -> None:
    """An unclaimed order resting from an earlier day must still be reported."""

    class SessionOnlyHarness(SimulatedHarness):
        def __init__(self) -> None:
            super().__init__()
            original = self.sim.snapshot

            def session_only(session):  # type: ignore[no-untyped-def]
                snap = original(session)
                mine = {o.order_id for o in self.sim.orders if o.session == session}
                return replace(snap, orders=tuple(o for o in snap.orders if o.order_id in mine))

            self.sim.snapshot = session_only  # type: ignore[method-assign]

    with pytest.raises(AssertionError, match="open_orders_from_earlier_sessions"):
        run_broker_conformance(
            SessionOnlyHarness, only=["snapshot_reports_open_orders_from_earlier_sessions"]
        )


def test_named_checks_can_be_selected() -> None:
    pairs = broker_conformance_tests(HARNESSES["simulated"], only=["cancel_works_on_an_open_order"])
    assert [name for name, _ in pairs] == ["cancel_works_on_an_open_order"]
    pairs[0][1]()
    with pytest.raises(KeyError):
        broker_conformance_tests(HARNESSES["simulated"], only=["no_such_check"])


def test_harnesses_satisfy_the_protocol() -> None:
    harness: BrokerHarness
    for factory in HARNESSES.values():
        harness = factory()
        assert harness.unclear_reply_kinds
