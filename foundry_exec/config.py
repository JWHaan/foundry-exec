"""The ``foundry-exec`` configuration file (TOML), and building an engine from it.

A minimal file::

    state = "foundry-state"                 # folder for claims.sqlite and state.sqlite
    strategy = "my_strategy.py:MyStrategy"  # file.py:attr or package.module:attr
    # data = "closes.csv"                   # optional date,symbol,close CSV for history()

    [broker]
    kind = "simulated"                      # simulated | alpaca | moomoo

    [broker.simulated]
    cash = 100000
    fee_per_order = "0.99"
    prices = { AAPL = 230.0, MSFT = 440.0 }

    [limits]                                # any RiskLimits field
    max_position_weight = 0.05
    max_quote_age_minutes = 5

    [review]                                # optional plain-callable reviewers
    judge = "my_reviewers:judge"
    auditor = "my_reviewers:auditor"
    timeout_seconds = 60

Relative paths and ``file.py`` specs are resolved against the folder holding the config
file. Unknown keys are errors, so a typo never silently falls back to a default.

Broker keys never live in this file. Alpaca reads ``APCA_API_KEY_ID`` and
``APCA_API_SECRET_KEY`` from the environment; Moomoo takes an MCP ``call_tool`` callable
you provide (``module:attr``). Every broker is paper only.

The simulated broker is in memory, so between CLI runs its account is saved to
``<state>/simulated_broker.json``. That file is the simulated broker's state, not the
engine's: the engine's own records stay in the SQLite files.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import timedelta
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from foundry_exec.core.broker import Broker
from foundry_exec.core.calendar import ET
from foundry_exec.core.data import InMemoryMarketData, MarketData, load_csv
from foundry_exec.core.gate import RiskLimits
from foundry_exec.core.review import Auditor, Judge
from foundry_exec.core.simulated import SimulatedBroker
from foundry_exec.core.store import StateError
from foundry_exec.core.strategy import Strategy
from foundry_exec.core.types import Clock, system_clock

DEFAULT_CONFIG = "foundry-exec.toml"
BROKERS = ("simulated", "alpaca", "moomoo")
SIM_FILE = "simulated_broker.json"

_TOP_KEYS = {"state", "strategy", "data", "broker", "limits", "review"}
_SIM_KEYS = {
    "account_id",
    "cash",
    "fee_per_order",
    "financing_rate",
    "spread_bps",
    "prices",
    "seed",
}
_ALPACA_KEYS = {"feed"}
_MOOMOO_KEYS = {"acc_id", "call_tool", "quote_source"}  # market is pinned to US (100)
_BROKER_KEYS = {"simulated": _SIM_KEYS, "alpaca": _ALPACA_KEYS, "moomoo": _MOOMOO_KEYS}
_REVIEW_KEYS = {"judge", "auditor", "timeout_seconds"}
_SECRET_HINTS = ("key", "secret", "token", "password")


class ConfigError(ValueError):
    """The configuration file is missing, malformed or asks for something unsupported."""


@dataclass(frozen=True)
class Config:
    """A parsed configuration. Paths are absolute."""

    path: Path
    state: Path
    strategy: str | None = None
    data: Path | None = None
    broker: str = "simulated"
    broker_options: Mapping[str, Any] = field(default_factory=dict)
    limits: RiskLimits = field(default_factory=RiskLimits)
    judge: str | None = None
    auditor: str | None = None
    review_timeout: float | None = None

    @property
    def base(self) -> Path:
        return self.path.parent


def _check_keys(section: str, raw: Mapping[str, Any], allowed: Iterable[str]) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise ConfigError(f"[{section}] has unknown keys: {', '.join(unknown)}")


def _table(raw: Mapping[str, Any], key: str, section: str) -> dict[str, Any]:
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{section}] must be a table")
    return dict(value)


def _text(raw: Mapping[str, Any], key: str, section: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{section}.{key} must be non-empty text")
    return value.strip()


def parse_limits(raw: Mapping[str, Any]) -> RiskLimits:
    """``RiskLimits`` from a ``[limits]`` table. ``max_quote_age_minutes`` sets
    ``max_quote_age``. Invalid values raise ``ConfigError``."""

    known = {f.name for f in fields(RiskLimits)} | {"max_quote_age_minutes"}
    _check_keys("limits", raw, known)
    values = dict(raw)
    if "max_quote_age" in values:
        raise ConfigError("use limits.max_quote_age_minutes (a number of minutes)")
    if "max_quote_age_minutes" in values:
        minutes = values.pop("max_quote_age_minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int | float):
            raise ConfigError("limits.max_quote_age_minutes must be a number")
        values["max_quote_age"] = timedelta(minutes=float(minutes))
    try:
        return RiskLimits(**values)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"[limits]: {exc}") from exc


def parse_config(raw: Mapping[str, Any], path: Path) -> Config:
    """Validate a decoded TOML document. ``path`` anchors relative paths."""

    path = path.resolve()
    _check_keys("top level", raw, _TOP_KEYS)
    state = _text(raw, "state", "top level") or "foundry-state"
    data = _text(raw, "data", "top level")
    broker = _table(raw, "broker", "broker")
    kind = broker.pop("kind", "simulated")
    if kind not in BROKERS:
        raise ConfigError(f"broker.kind must be one of {', '.join(BROKERS)}; got {kind!r}")
    options = {k: broker.pop(k) for k in list(broker) if k in BROKERS}
    _check_keys("broker", broker, ())
    # Every [broker.<name>] table present is checked, selected or not: credentials and
    # typos are refused wherever they appear.
    for name, table in options.items():
        if not isinstance(table, dict):
            raise ConfigError(f"[broker.{name}] must be a table")
        allowed = _BROKER_KEYS[name]
        lowered = {k: str(k).lower() for k in table}
        secrets = [
            k for k in table if k not in allowed and any(h in lowered[k] for h in _SECRET_HINTS)
        ]
        if secrets:
            raise ConfigError(
                f"[broker.{name}] must not hold credentials ({', '.join(sorted(secrets))}); "
                "Alpaca keys come from APCA_API_KEY_ID and APCA_API_SECRET_KEY"
            )
        if name == "moomoo" and "market" in table:
            raise ConfigError("[broker.moomoo] market is not configurable: US paper (100) only")
        _check_keys(f"broker.{name}", table, allowed)
    chosen = dict(options.get(kind, {}))
    if kind == "moomoo":
        for needed in ("acc_id", "call_tool"):
            if not chosen.get(needed):
                raise ConfigError(f"[broker.moomoo] needs {needed}")
    review = _table(raw, "review", "review")
    _check_keys("review", review, _REVIEW_KEYS)
    timeout = review.get("timeout_seconds")
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0
    ):
        raise ConfigError("review.timeout_seconds must be a positive number")
    return Config(
        path=path,
        state=(path.parent / state).resolve(),
        strategy=_text(raw, "strategy", "top level"),
        data=(path.parent / data).resolve() if data else None,
        broker=kind,
        broker_options=chosen,
        limits=parse_limits(_table(raw, "limits", "limits")),
        judge=_text(review, "judge", "review"),
        auditor=_text(review, "auditor", "review"),
        review_timeout=float(timeout) if timeout is not None else None,
    )


def load_config(path: str | Path) -> Config:
    """Read and validate a TOML configuration file."""

    file = Path(path)
    if not file.is_file():
        raise ConfigError(f"no config file at {file} (run `foundry-exec init` to write one)")
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{file}: {exc}") from exc
    return parse_config(raw, file)


# ------------------------------------------------------------------ loading objects


def load_object(spec: str, base: Path | None = None) -> Any:
    """Import ``file.py:attr`` or ``package.module:attr``.

    A relative ``file.py`` is looked up under ``base``; ``base`` is also put on
    ``sys.path`` so a strategy file can import its neighbours.
    """

    target, _, attr = spec.rpartition(":")
    if not target or not attr:
        raise ConfigError(f"{spec!r} must look like my_strategy.py:MyStrategy or pkg.mod:attr")
    if base is not None and str(base) not in sys.path:
        sys.path.insert(0, str(base))
    if target.endswith(".py"):
        file = Path(target)
        if not file.is_absolute() and base is not None:
            file = base / file
        file = file.resolve()
        if not file.is_file():
            raise ConfigError(f"no such file: {file}")
        module_spec = importlib.util.spec_from_file_location(file.stem, file)
        if module_spec is None or module_spec.loader is None:
            raise ConfigError(f"cannot load {file}")
        module = importlib.util.module_from_spec(module_spec)
        if str(file.parent) not in sys.path:
            sys.path.insert(0, str(file.parent))
        try:
            module_spec.loader.exec_module(module)
        except Exception as exc:
            raise ConfigError(f"{file} failed to import: {type(exc).__name__}: {exc}") from exc
    else:
        try:
            module = importlib.import_module(target)
        except ImportError as exc:
            raise ConfigError(f"cannot import {target}: {exc}") from exc
    try:
        return getattr(module, attr)
    except AttributeError as exc:
        raise ConfigError(f"{target} has no attribute {attr!r}") from exc


def _instance(obj: Any) -> Any:
    """Classes are instantiated with no arguments; anything else is used as is."""

    return obj() if isinstance(obj, type) else obj


def load_strategy(spec: str, base: Path | None = None) -> Strategy:
    """A strategy from ``file.py:Class`` or ``module:Class`` (built with no args), or a
    module-level strategy instance."""

    strategy = _instance(load_object(spec, base))
    for needed in ("name", "universe", "target_weights"):
        if not hasattr(strategy, needed):
            raise ConfigError(f"{spec} has no `{needed}`: see foundry_exec.Strategy")
    return strategy  # type: ignore[no-any-return]


def load_callable(spec: str, base: Path | None = None) -> Callable[..., Any]:
    """A reviewer or tool callable from ``module:attr`` (classes are instantiated)."""

    obj = _instance(load_object(spec, base))
    if not callable(obj):
        raise ConfigError(f"{spec} is not callable")
    return obj  # type: ignore[no-any-return]


def load_reviewers(config: Config) -> tuple[Judge | None, Auditor | None]:
    judge = load_callable(config.judge, config.base) if config.judge else None
    auditor = load_callable(config.auditor, config.base) if config.auditor else None
    return judge, auditor


def load_data(config: Config) -> MarketData:
    if config.data is None:
        return InMemoryMarketData()
    if not config.data.is_file():
        raise ConfigError(f"no data file at {config.data}")
    return load_csv(config.data)


# ------------------------------------------------------------------------ brokers


@dataclass(frozen=True, slots=True)
class _SimMeta:
    path: Path
    disk_digest: str | None
    loaded_state: dict[str, Any] | None


_SIM_META: WeakKeyDictionary[SimulatedBroker, _SimMeta] = WeakKeyDictionary()


def _sim_path(config: Config) -> Path:
    return config.state / SIM_FILE


@contextmanager
def _sim_lock(path: Path) -> Iterator[None]:
    """Exclusive advisory file lock serialising reads and writes of ``simulated_broker.json``."""

    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _new_simulated(config: Config, clock: Clock) -> SimulatedBroker:
    opts = config.broker_options
    prices = opts.get("prices", {})
    if not isinstance(prices, dict):
        raise ConfigError("broker.simulated.prices must be a table of symbol = price")
    return SimulatedBroker(
        account_id=str(opts.get("account_id", "sim-paper")),
        cash=str(opts.get("cash", "100000")),
        prices={str(s): str(p) for s, p in prices.items()},
        clock=clock,
        seed=int(opts.get("seed", 0)),
        spread_bps=str(opts.get("spread_bps", "4")),
        fee_per_order=str(opts.get("fee_per_order", "0")),
        financing_rate=str(opts.get("financing_rate", "0")),
    )


def _restore_from_disk(path: Path, broker: SimulatedBroker) -> None:
    raw = path.read_bytes()
    saved = json.loads(raw.decode("utf-8"))
    if saved.get("account_id") != broker.account_id:
        raise ConfigError(
            f"{path} is for account {saved.get('account_id')!r}, config says "
            f"{broker.account_id!r}; use a new state folder"
        )
    try:
        broker.restore_state(saved)
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path} is not a valid saved simulated account: {exc}") from exc
    today = broker.clock().astimezone(ET).date()
    for session in sorted({o.session for o in broker.orders if o.session < today}):
        broker.close_session(session)
    _SIM_META[broker] = _SimMeta(path, hashlib.sha256(raw).hexdigest(), broker.export_state())


def load_simulated(config: Config, clock: Clock = system_clock) -> SimulatedBroker:
    """The simulated broker, restored from ``<state>/simulated_broker.json`` if saved.

    Prices always come from the config, so editing them moves the market. Day orders
    from earlier sessions that are still working are expired, as a real broker would.
    """

    broker = _new_simulated(config, clock)
    path = _sim_path(config)
    if not path.is_file():
        _SIM_META[broker] = _SimMeta(path, None, None)
        return broker
    with _sim_lock(path):
        if not path.is_file():
            _SIM_META[broker] = _SimMeta(path, None, None)
            return broker
        _restore_from_disk(path, broker)
    return broker


def refresh_simulated(config: Config, broker: SimulatedBroker) -> None:
    """Reload ``broker`` from disk under the simulator lock, keeping config prices."""

    path = _sim_path(config)
    if not path.is_file():
        return
    with _sim_lock(path):
        if path.is_file():
            _restore_from_disk(path, broker)


def save_simulated(config: Config, broker: SimulatedBroker) -> None:
    """Write the simulated account next to the engine's state (locked atomic replace).

    Refuses to overwrite a file that changed concurrently since ``broker`` was loaded,
    and skips writing when ``broker`` has no mutations relative to the loaded snapshot.
    """

    payload = broker.export_state()
    path = _sim_path(config)
    with _sim_lock(path):
        disk_digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        meta = _SIM_META.get(broker)
        if meta is not None and meta.path == path:
            if meta.loaded_state is not None and payload == meta.loaded_state and disk_digest:
                return
            if disk_digest != meta.disk_digest:
                raise StateError(
                    f"{path} changed concurrently since it was loaded; refusing to overwrite"
                )
        data = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".simulated_broker.", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        _SIM_META[broker] = _SimMeta(path, hashlib.sha256(data).hexdigest(), payload)


def build_broker(config: Config, clock: Clock = system_clock) -> Broker:
    """The configured paper broker. Alpaca and Moomoo connect at construction."""

    opts = config.broker_options
    if config.broker == "simulated":
        return load_simulated(config, clock)
    if config.broker == "alpaca":
        from foundry_exec.adapters.alpaca import AlpacaPaperBroker

        return AlpacaPaperBroker.from_env(feed=str(opts.get("feed", "iex")), clock=clock)
    from foundry_exec.adapters.moomoo import MoomooPaperAdapter, MoomooPaperBroker

    call_tool = load_callable(str(opts["call_tool"]), config.base)
    source = opts.get("quote_source")  # optional: default is the MCP quote tool
    quote_source = load_callable(str(source), config.base) if source else None
    adapter = MoomooPaperAdapter(call_tool, acc_id=str(opts["acc_id"]), clock=clock)
    return MoomooPaperBroker(adapter, quote_source)


def persist_broker(config: Config, broker: Broker) -> None:
    """Save the simulated broker's account; a no-op for real paper brokers."""

    if isinstance(broker, SimulatedBroker):
        save_simulated(config, broker)


# ---------------------------------------------------------------- starter files

STARTER_CONFIG = """\
# foundry-exec configuration. Paper trading only.
# Docs: https://github.com/JWHaan/foundry-exec

state = "foundry-state"                 # claims.sqlite and state.sqlite live here
strategy = "my_strategy.py:MyStrategy"  # file.py:Class or package.module:Class
# data = "closes.csv"                   # optional date,symbol,close CSV for ctx.history()

[broker]
kind = "simulated"                      # simulated | alpaca | moomoo

[broker.simulated]                      # in memory; saved to <state>/simulated_broker.json
account_id = "sim-paper"
cash = 100000
fee_per_order = "0.99"
prices = { AAPL = 230.0, MSFT = 440.0, GOOGL = 175.0 }

# [broker.alpaca]                       # paper only; keys from APCA_API_KEY_ID and
# feed = "iex"                          # APCA_API_SECRET_KEY, never from this file

# [broker.moomoo]                       # paper only, over your MCP client
# acc_id = "your paper account id"
# call_tool = "my_mcp:call_tool"        # callable(name, arguments) -> dict
# quote_source = "my_mcp:quotes"        # optional: callable(symbols) -> {symbol: Quote};
#                                       # default is the MCP quote_market_snapshot tool

[limits]                                # any foundry_exec.RiskLimits field
max_position_weight = 0.05
max_order_notional = 10000.0
max_quote_age_minutes = 5

# [review]                              # optional reviewers: plain callables
# judge = "my_reviewers:judge"          # JudgeContext -> JudgeDecision
# auditor = "my_reviewers:auditor"      # AuditContext -> AuditDecision
# timeout_seconds = 60
"""

STARTER_STRATEGY = '''\
"""A starter strategy. Change ``target_weights``; the engine does everything else.

The strategy only describes the book it wants, as weights of book value. The engine
sizes orders, applies hard limits, prices from fresh quotes, claims each order durably,
sends it at most once and reconciles. It cannot trade names outside ``universe`` (plus
names already held, so it can always exit).
"""

from __future__ import annotations

from collections.abc import Mapping

from foundry_exec import StrategyContext


class MyStrategy:
    name = "my-strategy"  # part of every intent id: keep it stable
    universe = ("AAPL", "MSFT", "GOOGL")

    def target_weights(self, ctx: StrategyContext) -> Mapping[str, float]:
        # ctx.history(symbol, n) gives closes strictly before today (no lookahead);
        # ctx.prices, ctx.positions and ctx.book_value describe the account now.
        return {symbol: 0.04 for symbol in self.universe}
'''


__all__ = [
    "BROKERS",
    "DEFAULT_CONFIG",
    "STARTER_CONFIG",
    "STARTER_STRATEGY",
    "Config",
    "ConfigError",
    "build_broker",
    "load_callable",
    "load_config",
    "load_data",
    "load_object",
    "load_reviewers",
    "load_simulated",
    "load_strategy",
    "parse_config",
    "parse_limits",
    "persist_broker",
    "refresh_simulated",
    "save_simulated",
]
