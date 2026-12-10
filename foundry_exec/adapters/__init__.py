"""Broker adapters for paper accounts. Each implements ``foundry_exec.core.broker.Broker``.

* ``foundry_exec.adapters.alpaca.AlpacaPaperBroker``: Alpaca paper trading over REST
  (standard library ``urllib``; the paper trading host is fixed).
* ``foundry_exec.adapters.moomoo.MoomooPaperBroker``: Moomoo paper trading over MCP
  (you supply the ``call_tool`` callable).

Adapters are imported explicitly; nothing here is imported by ``foundry_exec.core``.
"""
