"""The safety core of foundry-exec. Standard library only.

Every module here imports only the Python standard library and other
``foundry_exec.core`` modules, so the core can be vendored or audited on its own.

* ``types``: value types (quotes, intents, orders, snapshots).
* ``status``: classify broker order statuses from fills, never guess.
* ``claims``: write-ahead submission claims (``ClaimStore``, ``SQLiteClaimStore``).
* ``broker``: the ``Broker`` protocol.
* ``simulated``: ``SimulatedBroker`` with fault injection.
* ``calendar``: US equities sessions.
* ``recon``: ledger-versus-broker reconciliation.
* ``gate``: sizing, limits, pricing, claim-then-send.
* ``store``: durable engine state, halts and the audit log.
* ``strategy`` / ``data``: the strategy contract and market data.
* ``review``: optional judge and auditor stages.
* ``engine``: the session runner.
* ``audit_log``: format the audit log.
"""
