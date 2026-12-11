"""foundry-exec: a fail-closed execution layer for paper trading. Bring your own
strategy and broker.

Your strategy decides *what* the book should hold. This package decides *whether* each
order may go: it sizes orders in code, applies hard limits, writes a durable claim
before any order leaves, sends each order at most once, reconciles against the broker
before trading, after trading and at the end of the day, and halts on anything it
cannot explain. Only a human clears a halt.

Everything re-exported here lives in ``foundry_exec.core`` (standard library only).
Broker adapters live in ``foundry_exec.adapters`` and are imported explicitly.
"""

from foundry_exec.core.audit_log import format_events, print_audit_log
from foundry_exec.core.broker import Broker, BrokerError
from foundry_exec.core.calendar import ET, SessionCalendar, us_equities
from foundry_exec.core.claims import (
    ClaimError,
    ClaimRecord,
    ClaimStorageError,
    ClaimStore,
    ResultRecord,
    SQLiteClaimStore,
)
from foundry_exec.core.data import Bar, InMemoryMarketData, MarketData, load_csv
from foundry_exec.core.engine import (
    CancelRefusedError,
    Check,
    Engine,
    PreflightReport,
    SessionReport,
    open_state_folder,
)
from foundry_exec.core.gate import OrderGate, RiskLimits, SendOutcome, intent_id
from foundry_exec.core.recon import Break, BreakType, CashAdjustment, ReconGuard, Verdict
from foundry_exec.core.review import (
    MAX_REVIEW_ITEMS,
    AuditAction,
    AuditContext,
    AuditDecision,
    Auditor,
    Judge,
    JudgeContext,
    JudgeDecision,
    OrderVerdict,
    review_cap,
)
from foundry_exec.core.simulated import ManualClock, SimulatedBroker
from foundry_exec.core.status import classify_status
from foundry_exec.core.store import EngineState, EngineStatus, Event, HaltState, StateError
from foundry_exec.core.strategy import Strategy, StrategyContext, StrategyError
from foundry_exec.core.types import (
    BrokerOrder,
    BrokerSnapshot,
    Intent,
    OrderState,
    OrderType,
    Position,
    PricedOrder,
    Quote,
    Side,
    SubmitResult,
    SubmitStatus,
)

__version__ = "0.1.2"

__all__ = [
    "ET",
    "MAX_REVIEW_ITEMS",
    "AuditAction",
    "AuditContext",
    "AuditDecision",
    "Auditor",
    "Bar",
    "Break",
    "BreakType",
    "Broker",
    "BrokerError",
    "BrokerOrder",
    "BrokerSnapshot",
    "CancelRefusedError",
    "CashAdjustment",
    "Check",
    "ClaimError",
    "ClaimRecord",
    "ClaimStorageError",
    "ClaimStore",
    "Engine",
    "EngineState",
    "EngineStatus",
    "Event",
    "HaltState",
    "InMemoryMarketData",
    "Intent",
    "Judge",
    "JudgeContext",
    "JudgeDecision",
    "ManualClock",
    "MarketData",
    "OrderGate",
    "OrderState",
    "OrderType",
    "OrderVerdict",
    "Position",
    "PreflightReport",
    "PricedOrder",
    "Quote",
    "ReconGuard",
    "ResultRecord",
    "RiskLimits",
    "SQLiteClaimStore",
    "SendOutcome",
    "SessionCalendar",
    "SessionReport",
    "Side",
    "SimulatedBroker",
    "StateError",
    "Strategy",
    "StrategyContext",
    "StrategyError",
    "SubmitResult",
    "SubmitStatus",
    "Verdict",
    "__version__",
    "classify_status",
    "format_events",
    "intent_id",
    "load_csv",
    "open_state_folder",
    "print_audit_log",
    "review_cap",
    "us_equities",
]
