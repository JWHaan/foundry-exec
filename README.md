# foundry-exec

**A fail-closed execution layer for trading strategies and agents. Bring your own
strategy and broker.**

Your strategy decides *what* the book should hold. This package decides *whether* each
order may go. It came out of Foundry, a multi-agent system built for the Moomoo x Qoder
AI Trading Agent Challenge, where the rule was: **agents decide what, code decides
whether.**

What you get around your strategy:

| Guarantee | How |
|---|---|
| Your strategy never sizes or sends an order | It returns target weights. Code sizes every order. |
| A bug can stop trading, never trade past limits | Bad output (NaN, unknown symbol, an exception) means no orders that session. Hard limits on position size, gross and net exposure, order size, turnover and order count. |
| No order is ever sent twice | A durable claim is written *before* each broker call and never released, even on a crash or timeout. |
| Unclear replies are never retried | A timeout is recorded `uncertain`; reconciliation finds the order by its intent id. |
| The broker is the source of truth | The ledger is reconciled before and after every session. An unexplained break **suspends**; an order nobody authorised **kills**. |
| Only a human clears a halt | `foundry-exec resume --by NAME --reason WHY`. Automation can raise a halt, never lower one. |
| Optional AI reviewers can only remove risk | Vetoes, a 1.0 / 0.5 / 0.0 book scale, shrinking or rejecting orders. Anything else fails closed. |

Python 3.11+, **no dependencies** (standard library only). Paper trading only. Not investment advice.

## Install

```bash
pip install "git+https://github.com/JWHaan/foundry-submission#subdirectory=reusable"
foundry-exec demo     # five simulated trading days, offline, no keys
```

The demo injects the failures that matter (a lost broker reply, a crashed data source,
an order nobody placed) and shows the engine handle each one.

## Bring your own strategy

A strategy is any class with a `name`, a `universe` and a `target_weights` method that
returns signed weights of book value:

```python
# my_strategy.py
from foundry_exec import StrategyContext

class Momentum:
    name = "momentum-v1"
    universe = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL")

    def target_weights(self, ctx: StrategyContext) -> dict[str, float]:
        weights = {}
        for symbol in self.universe:
            closes = ctx.history(symbol, 20)      # daily closes before today, oldest first
            if len(closes) == 20 and closes[-1] > closes[0]:
                weights[symbol] = 0.04            # 4% long; negative weights are shorts
        return weights                            # anything held but not listed is closed
```

`ctx` also gives you `session`, `now`, `book_value`, `positions`, `prices` and
`weight(symbol)`. Two ready-made strategies live in `foundry_exec.examples`
(`EqualWeight`, `SmaTrend`).

### Run it on Alpaca paper trading

[Alpaca](https://alpaca.markets) paper accounts are free. Create one, copy the paper keys, then:

```bash
export APCA_API_KEY_ID=...  APCA_API_SECRET_KEY=...
foundry-exec check                                   # read-only: account, positions, a quote
foundry-exec init   --state ./state                  # adopt the account as the ledger baseline
foundry-exec run    --state ./state --strategy my_strategy.py:Momentum \
                    --data closes.csv --dry-run      # plan and price, send nothing
foundry-exec run    --state ./state --strategy my_strategy.py:Momentum --data closes.csv
foundry-exec status --state ./state                  # halt state + recent events
```

- `--data` is a CSV of `date,symbol,close` feeding `ctx.history()`. Leave it out if your
  strategy doesn't need history, or implement `MarketData` to load from anywhere.
- `--limits limits.json` overrides any `RiskLimits` field, e.g.
  `{"max_position_weight": 0.03, "max_order_notional": 5000}`.
- Run once per trading day while the market is open (cron, systemd timer, GitHub Actions).
  Rerunning within a session is safe: claimed orders are never resent and dust trades
  below the minimum order size are skipped.
- The trading host is fixed to Alpaca's **paper** endpoint and cannot be changed.

### Use it as a library, with any broker

```python
from foundry_exec import Engine, StateStore
from foundry_exec.brokers.paper import PaperBroker   # or AlpacaPaperBroker, MoomooBroker

engine = Engine(Momentum(), PaperBroker(prices={"AAPL": 230.0, "MSFT": 440.0}),
                StateStore("./state"))
engine.initialise()                  # once per state folder
print(engine.run_session().summary())
```

Any other broker needs four things (see `foundry_exec/broker.py`): an `account_id`, and
`snapshot(session)`, `quotes(symbols)` and `place(order)`. `place` must tag the order
with `order.intent.intent_id` and must never retry. That is the whole contract.

### Add an AI reviewer (optional)

```python
from foundry_exec import JsonReviewer

reviewer = JsonReviewer(lambda prompt: my_llm(prompt))   # any text-in, text-out call
engine = Engine(Momentum(), broker, StateStore("./state"), reviewer=reviewer)
```

The model sees the targets and the sized orders and replies in JSON. It can veto names,
halve or zero the book, pause, or shrink and reject orders. It cannot add a name, grow an
order or exceed a limit, and malformed output pauses the session or rejects the order.

## What's inside

```
reusable/
├── foundry_exec/
│   ├── engine.py        the session runner: guard → strategy → reviewer → gate → guard
│   ├── strategy.py      Strategy protocol, StrategyContext, output validation, market data
│   ├── broker.py        Broker protocol (4 members)
│   ├── review.py        Reviewer protocol, ApproveAll, JsonReviewer
│   ├── store.py         state folder: claims, ledger, halts, event log (SQLite)
│   ├── brokers/         paper simulator, Alpaca paper (REST), Moomoo paper (MCP)
│   ├── core/            recon guard, write-ahead order gate, Moomoo adapter
│   ├── examples.py      EqualWeight, SmaTrend
│   ├── demo.py          the five-day offline demo
│   └── cli.py           foundry-exec
├── templates/           Foundry's four Qoder agent seats + JSON Schemas
├── examples/            fake Moomoo server + the original mock cycle
├── skills/              compatibility imports for the old module paths
└── tests/               100 tests
```

## Using Foundry's Qoder agent seats (Moomoo)

The four LLM seats Foundry ran in the competition are here as templates:

| Seat | Card | Decides | Model | Tools |
|---|---|---|---|---|
| Researcher v6 | [researcher_v6.md](templates/agents/researcher_v6.md) | keep or veto each signal name, with cited evidence | `qmodel_latest`, high | 9 read |
| PM v4 | [pm_v4.md](templates/agents/pm_v4.md) | rule on vetoes; book scale 1.0 / 0.5 / 0.0 or pause | `ultimate`, high | 1 read |
| Risk Auditor v6 | [risk_auditor_v6.md](templates/agents/risk_auditor_v6.md) | approve, shrink or reject each order; may request a kill | `ultimate`, high | 4 read |
| Executor v2 | [executor_v2.md](templates/agents/executor_v2.md) | nothing: copies approved orders to the broker | `fast` | 6 read + 2 paper writes, each `always_ask` |

Every seat: MCP default deny, real-money and crypto order tools explicitly denied,
built-in tools off, no skills, no child agents. Only the Executor holds a trade-scoped
vault.

### Build the four agent definitions (seconds)

From a clone of this repository, inside `reusable/`:

```bash
python tools/build_definitions.py
```

This writes `build/<seat>.definition.json`: the seat config, the pinned prompt as
`system`, and the submit tool with its JSON Schema. Inside the Foundry repository a test
checks that these are identical to the definitions deployed for the competition.

### Create the agents in Qoder Cloud (a few minutes)

Review each file first: creating an agent sends its prompt and schema to Qoder. Then
create each one with the endpoint Foundry's own deployer uses:

```bash
curl -sS -X POST https://api.qoder.com/api/v1/cloud/agents \
  -H "Authorization: Bearer $QODER_ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  --data @<(python -c "import json;print(json.dumps(json.load(open('build/researcher.definition.json'))['definition']))")
```

Repeat for `pm`, `risk_auditor` and `executor`, and record each returned agent ID and
version. Then set up two Moomoo vaults:

- a **read** vault (OAuth scopes `quote:read trade:read`) for Researcher, PM and Auditor;
- a **trade** vault for the Executor only.

Never share one vault between the two roles.

### Wire your own orchestrator, or use the engine

`foundry_exec.Engine` with `MoomooBroker` runs the code side of the cycle for you; plug
your seats in as a `Reviewer`. If you write your own orchestrator instead, it needs to:

1. run each seat in its **own session** with the inputs listed on its card;
2. validate each submission against its schema, plus the card's cross-field rules;
3. feed the results through `OrderGate` (`plan`, `audit`, `risk_check`, `price`);
4. answer every Executor `always_ask` confirmation with `OrderGate.confirm`;
5. reconcile with `ReconGuard` before the cycle, after execution and at end of day.

## Architecture

```mermaid
flowchart LR
    subgraph Qoder["Qoder Cloud: one session per seat"]
        R["Researcher v6<br/>keep / veto"]
        P["PM v4<br/>scale / pause"]
        A["Risk Auditor v6<br/>approve / shrink / reject"]
        E["Executor v2<br/>copies orders"]
    end
    subgraph Code["Your process: deterministic"]
        G0["ReconGuard<br/>pre-trade"]
        PL["OrderGate.plan<br/>code sizes"]
        AU["OrderGate.audit"]
        RC["OrderGate.risk_check<br/>+ price"]
        CF["OrderGate.confirm<br/>claim first"]
        G1["ReconGuard<br/>post-trade, EOD"]
    end
    M[("Moomoo<br/>paper account")]
    RO["moomoo-read vault"] -.-> R & P & A
    TR["moomoo-trade vault"] -.-> E
    G0 -->|CLEAN| R --> P --> PL --> A --> AU --> RC --> E
    E -->|"always_ask per order"| CF
    CF -->|"allow once"| E
    E -->|sim_trade_input_order| M
    M -->|positions, orders, cash| G1
    M --> G0
    G0 -->|"SUSPEND / KILL"| X["stop: owner reconciles"]
    G1 -->|"SUSPEND / KILL"| X
```

What each seat can touch:

```
                 news  quotes  flows  options  paper read  paper order  real money
Researcher        ●      ●       ●       ●          ·           ✕            ✕
PM                ·      ●       ·       ·          ·           ✕            ✕
Risk Auditor      ·      ●       ●       ●          ·           ✕            ✕
Executor          ·      ●       ·       ·          ●         ask ✓          ✕
● allowed   · default deny   ✕ explicitly denied   ask = each call confirmed by code
```

## The safety core

### `foundry_exec.core.recon` (was `skills/skill_recon_guard.py`)

```python
from foundry_exec.core.recon import ReconGuard, SessionCalendar, Verdict

guard = ReconGuard(SessionCalendar({date(2026, 11, 27): time(13, 0)}))
result = guard.check(ledger_state, broker_state, now)
for adjustment in result.adjustments:  # a fee or a financing entry, if any
    ledger_state = ledger_state.with_adjustment(adjustment)  # persist before trusting
if result.verdict is not Verdict.CLEAN:
    halt(result.verdict)  # SUSPEND or KILL
```

- **KILL** when the broker holds an order no claim authorised.
- **SUSPEND** on any other break: position, cash, a claim missing past its 10-minute
  grace, an order that disagrees with its claim, an intraday order still working after
  its session closed.
- Claims are judged against **their own session**, never the reconciling run's. After
  the session closes, a refused claim with no broker order cannot fill and stops
  counting as missing.
- Cash tolerance stays at cent rounding (`$0.02 + $0.005` per fill). Two narrow cases
  are explained and returned as ledger entries:
  - **fees** on newly filled orders, up to `max($5, 0.5%)` per fill;
  - **financing**, once per ET date, when nothing filled and
    `|delta| ≤ $0.50 + short notional × 10%/yr × days`.

### `foundry_exec.core.gate` (was `skills/skill_wal_order_gate.py`)

```python
gate = OrderGate(RiskLimits(), ClaimLog("claims.sqlite"), acc_id="...")
intents = gate.plan(
    session=d,
    targets=w,
    positions=p,
    prices=px,
    book_value=nav,
    judgment=Judgment(vetoes=..., gross_scale=1.0),
)
audited = gate.audit(intents, auditor_verdicts)
checked = gate.risk_check(audited.allowed, positions=p, prices=px, book_value=nav)
pricing = gate.price(checked.allowed, quotes)
allow, why = gate.confirm("sim_trade_input_order", executor_tool_arguments)
```

- Agents can only **subtract**. A veto removes a name; the scale must be 1.0, 0.5 or
  0.0, and anything else pauses. A shrink must be a strictly smaller positive integer.
  A missing or malformed verdict rejects the order.
- Limits are applied in a fixed order:
  - 5% per name, refused outright if configured above the 40% concentration ceiling;
  - gross 100% and net 20%;
  - $500 to $10,000 per order;
  - turnover 50%;
  - 150 orders per session.
- Price is a marketable limit, `ask + 10 bps` or `bid − 10 bps`, from a quote at most 5
  minutes old. The order is withheld if it lands more than 3% from the reference price.
- **Write-ahead claims.** A SQLite row (WAL mode, `BEGIN IMMEDIATE`) is written before
  the broker call and is never released. A timeout is recorded as `uncertain` and never
  retried. Only reconciliation decides what happened.

### `foundry_exec.core.moomoo_adapter` (was `skills/skill_moomoo_mcp_adapter.py`)

```python
adapter = MoomooPaperAdapter(my_mcp_client.call_tool, acc_id="...")
adapter.verify_account()
snapshot = adapter.snapshot(session)  # positions, orders, cash → ReconGuard
result = adapter.place_limit_order(args)  # submitted / rejected_by_broker / uncertain
```

- Reads retry with exponential backoff when your transport raises `TransientError`.
- Writes go out exactly once.
- `trading_*`, `crypto_*` and `sim_trade_modify_order` are refused by name.
- Cash is `total_asset − long_mv − short_mv`. Moomoo's `balance` holds back part of
  short proceeds, so it is not the cash a ledger projects.
- An unverified response shape raises `BrokerProtocolError` instead of being guessed.

## Walkthrough: the mock cycle

`python -m examples.mock_cycle` runs two sessions against `examples/fake_moomoo.py`, a
fake that uses Moomoo's wire shapes:

| Step | What happens | Who decides |
|---|---|---|
| S2–S3 | Researcher vetoes CCC; PM accepts and keeps full scale | agents |
| S4 | Code plans 6 orders from target weights | code |
| S5 | Auditor shrinks BBB 33 → 20. Its "shrink" of DDD 20 → 50 would *grow* the order, so the gate rejects DDD | agent proposes, code disposes |
| S6 | FFF's quote is 20 minutes old: withheld | code |
| S7 | 4 orders claimed, then sent once each: AAA and BBB fill; the broker refuses the YYY short before creating an order; ZZZ reaches the broker but the reply is lost → `uncertain` | code + broker |
| S7 | A simulated restart re-sends everything: every claim refuses (`already_claimed`) | code |
| S8 | Reconcile: ZZZ's order is found by its intent text, so the lost reply is resolved without resending. The $2.97 of fees ($0.99 × 3) is booked as a fee entry → **CLEAN** | code |
| Day 2, 07:33 | The broker charged $0.64 of overnight short financing; yesterday's refused YYY claim has no order. Financing is booked; the claim belongs to a closed session → **CLEAN** | code |
| Drill | $250 vanishes from cash → **SUSPEND** | code |
| Drill | An order appears that nobody claimed → **KILL** | code |

At the end the script asserts its invariants: every broker order except the injected
drill order was claimed first, and no intent reached the broker twice.

## How it stays in sync

`tools/sync_templates.py --check` fails if any template drifts from Foundry's deployed
seats (`agents/`, `schemas/`). That covers each prompt byte for byte and the
`Prompt SHA-256` row on every card. A test runs the same check and also compares the
built definitions with the deployment registry. In a standalone copy both are skipped.

## Verified and not verified

| Claim | Status |
|---|---|
| Templates and definitions equal the deployed Foundry seats | tested against `agents/registry.json` |
| Recon guard replays the 27 Nov 2026 incident: clean, with $5.819 financing against a ≈ $16.73 cap | tested |
| Reintroducing the 27 Nov session-scoping bug fails the replay tests | checked by mutation |
| Claim log admits exactly one of 8 concurrent claimers | tested |
| Adapter parsing of positions, cash and order history | matches the shapes observed live on 2026-11-19 |
| Adapter's `sim_trade_input_order` success shape (`data.order_id`) | **not verified** here; Foundry places orders through the Executor seat. Anything else is reported `uncertain` |
| Moomoo order status codes beyond 2, 4 and 5 | **not observed**; classified from fill quantities |
| `AlpacaPaperBroker` request and response shapes | follow Alpaca's documented v2 API and pass a fake-server test suite; **not yet run against a live paper account**. Run `foundry-exec check`, then `run --dry-run`, before trusting it |
| `JsonReviewer` with a real model | prompt and parsing tested with scripted replies; output quality depends on your model |
| Financing cap of 10%/yr | a policy choice above the competition's stated 6.0% short rate; Moomoo has not itemised the charge |

Paper trading only. Nothing in this kit is investment advice.
