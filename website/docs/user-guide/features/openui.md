---
sidebar_position: 15
title: "OpenUI Lang"
description: "Opt-in structured-UI rendering via OpenUI Lang v1 for the API server, with built-in financial-report support."
---

# OpenUI Lang

Hermes Agent can optionally emit **OpenUI Lang** — a compact, line-oriented language for generative UI defined by the [OpenUI spec](https://www.openui.com/docs/openui-lang) — as an extra content part in Chat Completions responses. OpenUI-aware frontends (Open WebUI with the OpenUI plugin, LobeChat, etc.) render the structured UI directly; non-OpenUI clients silently ignore the extra part and render the text body exactly as before.

:::info Backend-only in v1
This feature is **opt-in and feature-flagged**. With it disabled (the default), the API server response is byte-identical to pre-OpenUI Hermes — `openui` is pure backend post-processing of the final assistant message in `gateway/platforms/api_server.py`, with no impact on prompt caching, message alternation, the agent loop, tool schemas, or any existing client surface.
:::

## How it works

```
 client request ──┐
                  │  metadata.openui.financial_report = {...}
                  ▼
        POST /v1/chat/completions
                  │
                  ▼  (normal agent loop runs —
                  │   tools, prompt caching, alternation untouched)
                  ▼
        final_response assembled
                  │
                  ▼  IF openui.enabled: true AND metadata.openui.financial_report present
                  ▼
        agent.openui.build_financial_report()
                  │   → validated envelope (OpenUI Lang source + text fallback)
                  ▼
        response.choices[0].message.content = [
          {"type": "text",  "text": "<safe text fallback>"},
          {"type": "openui", "version": "openui-lang-v0.5", "lang": "<source>"}
        ]
```

OpenAI-compatible clients that do not understand the `openui` content-part type simply drop it and render the `text` part — the standard OpenAI SDK behavior. No special handling required on the client side unless you want to render structured UI.

## Configuration

Add an `openui:` block to `~/.hermes/config.yaml`:

```yaml
openui:
  enabled: true          # default: false (opt-in)
  advisory_text: true    # append "informational only — not investment advice"
                         #   to financial-report text fallbacks (default: true)
```

Settings:

| Key | Type | Default | Description |
|---|---|---|---|
| `enabled` | bool | `false` | Master gate. When `false`, the OpenUI code path is a complete no-op. |
| `advisory_text` | bool | `true` | Auto-append a not-investment-advice footer to the text fallback of financial-report payloads. Disable if your client already supplies its own disclaimer. |

Keys live in `config.yaml` (not `.env`) — they're behavioral settings, not secrets. Editing `.env` is not required for this feature.

## Using the financial-report path

Send a standard OpenAI Chat Completions request with an extra `metadata.openui.financial_report` slot in the body:

```json
POST /v1/chat/completions
Authorization: Bearer <API_SERVER_KEY>
Content-Type: application/json

{
  "messages": [
    {"role": "user", "content": "Summarize today's watchlist action"}
  ],
  "metadata": {
    "openui": {
      "financial_report": {
        "summary": "Q3 2026 watchlist snapshot",
        "tickers": [
          {"symbol": "AAPL", "price": 182.4, "change_pct": 1.2,
           "change": 2.16, "market_cap": "2.8T"},
          {"symbol": "NVDA", "price": 119.0, "change_pct": -0.4,
           "change": -0.48, "market_cap": "2.9T"}
        ],
        "metrics": {"pe_ratio": 28.4, "dividend_yield": 0.6, "eps": 6.41},
        "perf": [
          {"period": "1M", "return": 2.1},
          {"period": "3M", "return": 5.4},
          {"period": "YTD", "return": 12.8}
        ]
      }
    }
  }
}
```

Or via the Python OpenAI SDK:

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8642/v1", api_key="change-me-local-dev")

resp = client.chat.completions.create(
    model="hermes-agent",
    messages=[{"role": "user", "content": "Summarize today's watchlist action"}],
    extra_body={
        "metadata": {
            "openui": {
                "financial_report": {
                    "summary": "Q3 2026 watchlist snapshot",
                    "tickers": [...],
                    "metrics": {...},
                    "perf": [...],
                }
            }
        }
    },
)

# resp.choices[0].message.content will be either:
#   - a plain str  (default path, openui disabled)
#   - a list of content parts [{'type':'text', ...}, {'type':'openui', ...}]
#     when openui is enabled + structured data present
```

The structured payload accepts any subset of:

| Field | Type | Maps to |
|---|---|---|
| `summary` | str | `Text` (subtitle) header |
| `tickers` / `watchlist` | list of dicts | `Table` with Symbol/Price/Change/Change%/Market Cap columns |
| `metrics` | dict | `Status` badges (up to 6) |
| `perf` | list of `{"period","return"}` | `Chart` (bar) by period |
| `prices` | list of `{"date","close"}` | `Chart` (line) of price history |

## Sample output

Given a request with the payload above, the response carries this OpenUI Lang source (truncated for brevity):

```text
text1 = Text("Q3 2026 watchlist snapshot", "subtitle")
table2 = Table([{"key": "symbol", "label": "Symbol"}, ...],
               [{"symbol": "AAPL", "price": 182.4, ...}, ...],
               "Holdings")
status3 = Status("pe_ratio", "info", 28.4)
status4 = Status("dividend_yield", "info", 0.6)
status5 = Status("eps", "info", 6.41)
chart6 = Chart("bar", [[2.1, 5.4, 12.8]], ["1M", "3M", "YTD"], "Performance by Period")
root = Stack([text1, table2, status3, status4, status5, chart6])
```

The `text_fallback` field always carries a markdown-style plain-text equivalent (with the optional advisory footer appended when `advisory_text: true`), so clients without an OpenUI renderer still produce a useful response.

## Safety and validation

OpenUI Lang output is treated as **untrusted structured data** through the entire pipeline:

- A strict **component whitelist** enforces which OpenUI primitives are allowed (Stack, Text, Card, Table, Chart, Tabs, Status, Button, Form, Input, Select). Unknown component types are rejected.
- Every envelope is round-tripped through the parser **before** being sent — if the OpenUI Lang source does not parse cleanly, the envelope is dropped and the response falls back to plain text.
- **Partial-validity policy**: payloads with a few invalid props keep the safe props and drop the bad ones; deeply-nested component trees are bounded by a depth limit to prevent runaway renders.
- The router never raises through the chat path — `agent.openui.route_response` catches its own `OpenUIValidationError`s and returns `(final_response, None)`, keeping chat behavior identical whenever validation fails.
- The contract is **versioned** (`openui-lang-v0.5`). Future format changes bump the version string; renderers must check the version before attempting to render.

## Financial-report safety rules

Per the v1 specification:

- Content is **informational only**, not investment advice. The advisory footer is on by default (`advisory_text: true`) and always present in the `text_fallback`.
- If the structured payload is missing, malformed, or doesn't look like financial data (no recognized keys), the response falls back to the original plain text — no partial UI is rendered.
- The same validation and fallback rules as the rest of the OpenUI integration apply.

## Limitations and road map

- **Backend-only in v1.** The Hermes `web/` dashboard (the existing React/TS surface) does not yet render `openui` content parts — it renders the text part exactly as before. Adding a small OpenUI Lang renderer in `web/src/components/` is a clean v1.5 frontend follow-up because content-part parsing already happens at the API boundary.
- **Non-streaming only.** The `/v1/chat/completions` non-streaming response carries the OpenUI part. The SSE delta stream still emits text deltas as before; a v2 may attach the envelope to the final `delta` before `finish_reason="stop"`.
- **Only `financial_report` is routed in v1.** The router exposes a `structured_kind` enum so other structured kinds (dashboard summaries, comparison tables, code reviews) can be plumbed later without API-surface changes. The OpenAI endpoint only reads `metadata.openui.financial_report` today.
- **No automatic detection from free-form text.** v1 deliberately requires the caller to pass structured data — using an LLM to infer financial intent from free-form chat would risk breaking prompt-cache stability. The opt-in slot is the conservative routing choice.

## Verification

The v1 surface is verifiable end-to-end without an LLM call:

```bash
PYTHONPATH=. python3 scripts/openui_smoke.py
PYTHONPATH=. python3 -m pytest tests/agent/test_openui.py -o 'addopts=' -q
```

The smoke harness exercises all five paths: byte-identical disabled response, enabled + structured payload emitting a content-part, malformed payload fallback, advisory-footer injection, and build/parse round-trip. The pytest suite covers 38 cases across routing, adapter, parser, and the live API-server seam (against a real `config.yaml` in a temp `HERMES_HOME`).
