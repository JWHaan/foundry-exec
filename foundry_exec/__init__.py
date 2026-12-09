"""foundry-exec: a fail-closed execution layer. Bring your own strategy and broker.

Your strategy decides *what* the book should hold. This package decides *whether* each
order may go: it sizes orders in code, applies hard limits, writes a durable claim
before any order leaves, sends each order at most once, reconciles against the broker
before and after trading, and halts on anything it cannot explain. Only a human clears
a halt.
"""

from foundry_exec.core.recon import Verdict
from foundry_exec.core.gate import Intent, Judgment, Quote, RiskLimits

from foundry_exec.broker import Broker, BrokerError
from foundry_exec.calendar import us_equities
from foundry_exec.engine import Engine, SessionReport
from foundry_exec.review import ApproveAll, JsonReviewer, Reviewer
from foundry_exec.store import EngineStatus, StateError, StateStore
from foundry_exec.strategy import (
    InMemoryMarketData,
    MarketData,
    Strategy,
    StrategyContext,
    StrategyError,
    load_csv,
)

__version__ = "2.0.0"

__all__ = [
    "ApproveAll",
    "Broker",
    "BrokerError",
    "Engine",
    "EngineStatus",
    "InMemoryMarketData",
    "Intent",
    "JsonReviewer",
    "Judgment",
    "MarketData",
    "Quote",
    "Reviewer",
    "RiskLimits",
    "SessionReport",
    "StateError",
    "StateStore",
    "Strategy",
    "StrategyContext",
    "StrategyError",
    "Verdict",
    "load_csv",
    "us_equities",
]
