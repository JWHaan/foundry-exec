"""Reusable trading-agent skills from Foundry.

* ``skill_recon_guard``: fail-closed ledger-versus-broker reconciliation.
* ``skill_wal_order_gate``: deterministic order gate with a write-ahead claim log.
* ``skill_moomoo_mcp_adapter``: strict Moomoo MCP paper-trading wrapper.

The recon guard and the order gate are single files with no dependencies beyond the
standard library. The adapter returns the recon guard's types.
"""
