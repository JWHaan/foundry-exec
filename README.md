# Foundry reusable kit

Four Qoder Cloud agent seats and three fail-closed trading skills, taken from Foundry's
entry to the Moomoo x Qoder AI Trading Agent Challenge. Clone it, run the offline demo,
then build the agent definitions for your own Qoder account.

The one rule the kit is built around: **agents decide what, code decides whether.** The
LLM seats give judgments. Deterministic code sizes orders, enforces limits, writes a
claim before any order leaves, and reconciles against the broker before trusting
anything.

Python 3.11+, standard library only. Tests need `pytest`.

## What's inside

```
reusable/
├── templates/
│   ├── agents/            four seat cards (role, boundaries, inputs, outputs, tools,
│   │                      pinned prompt) + the exact Qoder agent configs
│   └── schemas/           JSON Schemas for each seat's submit tool
├── skills/
│   ├── skill_recon_guard.py         ledger vs broker → CLEAN / SUSPEND / KILL
│   ├── skill_wal_order_gate.py      plan → audit → limits → price → claim → send once
│   └── skill_moomoo_mcp_adapter.py  strict Moomoo MCP paper wrapper
├── examples/              fake Moomoo server + a full mock cycle
├── tools/
│   ├── build_definitions.py   templates → Qoder agent definitions (no network)
│   └── sync_templates.py      keeps templates identical to Foundry's deployed seats
└── tests/                 56 tests
```

| Seat | Card | Decides | Model | Tools |
|---|---|---|---|---|
| Researcher v6 | [researcher_v6.md](templates/agents/researcher_v6.md) | keep or veto each signal name, with cited evidence | `qmodel_latest`, high | 9 read |
| PM v4 | [pm_v4.md](templates/agents/pm_v4.md) | rule on vetoes; book scale 1.0 / 0.5 / 0.0 or pause | `ultimate`, high | 1 read |
| Risk Auditor v6 | [risk_auditor_v6.md](templates/agents/risk_auditor_v6.md) | approve, shrink or reject each order; may request a kill | `ultimate`, high | 4 read |
| Executor v2 | [executor_v2.md](templates/agents/executor_v2.md) | nothing: copies approved orders to the broker | `fast` | 6 read + 2 paper writes, each `always_ask` |

Every seat: MCP default deny, real-money and crypto order tools explicitly denied,
built-in tools off, no skills, no child agents. Only the Executor holds a trade-scoped
vault.

## Quickstart

### 1. See it work, offline (about a minute)

```bash
cd reusable
python -m examples.mock_cycle
python -m pytest            # needs pytest
```

### 2. Build the four agent definitions (seconds)

```bash
python tools/build_definitions.py
```

This writes `build/<seat>.definition.json`: the seat config, the pinned prompt as
`system`, and the submit tool with its JSON Schema. Inside the Foundry repository a test
checks that these are identical to the definitions deployed for the competition.

### 3. Create the agents in Qoder Cloud (a few minutes)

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

### 4. Wire your orchestrator (longer, and yours to write)

The kit does not include a session runner. Foundry's lives in `src/foundry/ops/cycle.py`
and `src/foundry/cloud/runner.py` and is specific to Foundry. Your orchestrator needs to:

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

## The skills

### `skill_recon_guard.py`

```python
from skills.skill_recon_guard import ReconGuard, SessionCalendar, Verdict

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

### `skill_wal_order_gate.py`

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

### `skill_moomoo_mcp_adapter.py`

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
| Financing cap of 10%/yr | a policy choice above the competition's stated 6.0% short rate; Moomoo has not itemised the charge |

Paper trading only. Nothing in this kit is investment advice.
