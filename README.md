<p align="center">
  <img src="docs/img/hero.png" alt="Production Patterns. One payment webhook is delivered ten times at once, and the ledger shows one charge." width="100%">
</p>

[![CI](https://github.com/andrewbolaji/production-patterns/actions/workflows/ci.yml/badge.svg)](https://github.com/andrewbolaji/production-patterns/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Three small, complete examples, written for this repo, of backend rules that are easy to state and easy to get wrong. Each one comes with the test that fails when the rule breaks.

[**Take out a rule and see what breaks**](https://andrewbolaji.github.io/production-patterns/) · [Sealed bids](sealed_bids/schema.sql) · [Webhooks](idempotent_webhook/processor.py) · [MCP traces](mcp_trace/client.py)

## Problem

| Pattern | What goes wrong without it | What the test proves |
|---|---|---|
| **Sealed bids** in Postgres | A missing filter in the app, or a curious project owner, reads a price before the reveal | 15 checks on a real Postgres, run as the bidder, the owner and the role that owns the table |
| **Payment webhooks** that arrive twice | Two workers both see "not processed yet" and both charge | 10 deliveries at the same moment, each on its own connection, leave one charge |
| **MCP tool failures** inside HTTP 200 | A monitor that reads status codes counts every refusal as a success | The trace marks it as an error and joins the caller's trace |

## Architecture

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "16px", "primaryColor": "#1d2521", "primaryTextColor": "#f4f5f2", "primaryBorderColor": "#5b6a62", "lineColor": "#8b949e", "edgeLabelBackground": "#1d2521", "tertiaryTextColor": "#f4f5f2"}}}%%
flowchart TB
    W[Webhook delivery] --> V{Signature and<br/>time valid?}
    V -->|no| X[Rejected<br/>nothing written]
    V -->|yes| C{Event id<br/>claimed?}
    C -->|already there| R[Repeat<br/>nothing to do]
    C -->|new| M[Write the charge]
    M -->|commit| T[(Claim and charge<br/>saved together)]
    M -->|crash| B[Both undone<br/>the retry works]

    classDef step fill:#1d2521,stroke:#5b6a62,color:#f4f5f2,stroke-width:1.5px
    class W,M step
    classDef store fill:#17324a,stroke:#4d86b3,color:#f4f5f2,stroke-width:1.5px
    class T store
    classDef guard fill:#c4245a,stroke:#ff8fb0,color:#ffffff,stroke-width:2px
    class V,C guard
    classDef good fill:#1b5e40,stroke:#5fd39a,color:#ffffff,stroke-width:1.5px
    class R,B good
    classDef stop fill:#4a1f2e,stroke:#ff7fa6,color:#ffffff,stroke-width:1.5px
    class X stop
```

The webhook flow is drawn because its order matters. Pink boxes are the checks. The claim and the charge share one transaction, so a crash can never leave only one of them.

An MCP failure hides one layer down:

<img src="docs/img/trace.svg" alt="One request seen two ways. The status code says 200 OK. The trace marks the call as an error. The reply says why: the scope was denied." width="100%">

## Key trade-offs

| Decision | Why | What it costs |
|---|---|---|
| Bid privacy is a database policy | A query that forgets to filter leaks nothing | The database trusts the user id the app sets, and superusers and BYPASSRLS roles skip the policy |
| The app cannot change `reveal_at` | An owner who could move the date could open the bids early | Reveals run as a separate role, which should lock the project row first so a bid in flight is counted |
| The webhook handler gets the open transaction | The claim and the charge succeed or fail together | Emails and calls to other APIs need a queue, or an idempotency key of their own |
| SQLite in the webhook example | The test needs no server | It allows one writer at a time, which hides some races. On Postgres, use the same insert at the default isolation level |
| The tracing client reads the response body | The status code cannot show a failed tool | The official Python SDK does this from version 2.4, so this is for gateways and hand-written clients |

These are examples to read and copy from, and they are not a library.

## Verified test command

Needs Python 3.10 or newer. The sealed bid checks also need Docker.

```bash
git clone https://github.com/andrewbolaji/production-patterns.git && cd production-patterns
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest -v
./sealed_bids/run.sh
```

| Check | Last result, 30 December 2026 |
|---|---|
| Webhooks and MCP traces | 9 passed on Python 3.10 and 3.14 |
| Sealed bids on Postgres 17 | 15 passed |

## Read next

- [Reckon](https://github.com/andrewbolaji/reckon): the same MCP trace check on a server that refuses to answer from stale data
- [Custos](https://github.com/andrewbolaji/custos): access rules enforced inside the database query for a document assistant

Built by [Andrew Bolaji](https://andrewbolaji.com). MIT license.
