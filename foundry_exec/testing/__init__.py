"""Published conformance suites for the pieces you can swap out.

* ``broker_conformance``: the contract every ``Broker`` adapter must meet.
  ``run_broker_conformance(factory)``, or ``broker_conformance_tests(factory)`` for pytest.
* ``claimstore_conformance``: the contract every ``ClaimStore`` backend must meet.
  ``run_claimstore_conformance(factory)``, or ``claimstore_conformance_tests(factory)``.

Both use only the standard library and ``foundry_exec.core``. Each check is a plain
function that raises ``AssertionError``; nothing here needs pytest, but both suites plug
into ``pytest.mark.parametrize`` (see each module's docstring).
"""

from foundry_exec.testing.broker_conformance import (
    BROKER_CHECKS,
    BrokerHarness,
    HarnessFactory,
    broker_conformance_tests,
    run_broker_conformance,
)
from foundry_exec.testing.claimstore_conformance import (
    ClaimStoreFactory,
    claimstore_conformance_tests,
    run_claimstore_conformance,
)

__all__ = [
    "BROKER_CHECKS",
    "BrokerHarness",
    "ClaimStoreFactory",
    "HarnessFactory",
    "broker_conformance_tests",
    "claimstore_conformance_tests",
    "run_broker_conformance",
    "run_claimstore_conformance",
]
