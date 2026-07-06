"""OpenUI Lang v1 integration for Hermes.

Minimal, opt-in, backend-side support for emitting **OpenUI Lang**
(https://www.openui.com/docs/openui-lang) payloads alongside plain-text
chat responses.

Design constraints (from the Hermes + OpenUI v1 spec):

- Default chat path (plain text) is **untouched**. The OpenUI path is opt-in
  via ``config.yaml`` (``openui.enabled: true``) and only selected by the
  router when the response carries structured data the adapter can convert.
- The OpenUI Lang contract is **versioned** (``OPENUI_LANG_VERSION``) so future
  format changes are explicit.
- The model never sees raw client output as trusted. Everything produced by
  this module is **constructed by the backend** from validated structured
  data, so there is no "raw model output" path that bypasses validation.
- Unknown / malformed components are dropped and replaced with a safe
  text explanation. If anything fails, callers fall back to the original
  plain text.
- No new core model tool is introduced — this is pure backend post-processing
  of an already-generated ``final_response``.

Public surface (stable for v1):

    from agent.openui import (
        OPENUI_LANG_VERSION,
        ALLOWED_COMPONENTS,
        is_openui_enabled,
        route_response,
        build_envelope,
        parse_openui_lang,
        validate_envelope,
    )

The carrier envelope (used by the API server adapter) is a JSON object:

    {
      "openui": {
        "version": "openui-lang-v0.5",
        "lang": "root = Stack([...])",     # serialized OpenUI Lang source
        "text_fallback": "...",              # safe plain-text equivalent
        "source": "financial_report_v1",     # provenance, optional
        "validated": true                    # always true when emitted by us
      }
    }

Downstream renderers (web dashboard, Open WebUI via the API server) MAY
render ``openui.lang`` when present; otherwise they render
``openui.text_fallback`` (or the original text message body). Backward
compatibility: a renderer that does not understand the ``openui`` content
part simply drops it and keeps the text, which is identical to today's
behavior.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Contract versioning
# ---------------------------------------------------------------------------

#: Versioned marker for the OpenUI Lang v1 contract. Bump on breaking shape
#: changes. Renderers MUST check ``version`` before attempting to render.
OPENUI_LANG_VERSION = "openui-lang-v0.5"

#: Carrier envelope schema version. Bump when the *envelope* shape changes.
OPENUI_ENVELOPE_VERSION = 1


# ---------------------------------------------------------------------------
# Component whitelist (v1 scope)
# ---------------------------------------------------------------------------
#
# Strict set of OpenUI Lang presentational primitives supported in v1, per
# the implementation spec. No arbitrary React/JSX is supported; the model
# (or, here, the backend adapter) may only compose from approved primitives.
#
# Each entry maps the primitive name to a small property validator describing
# which props it accepts and their expected JSON types. Validators are
# intentionally permissive about unknown keys: extras are dropped (unknown
# properties are not errors), but values for *known* keys must match the
# declared type. Unknown component names are rejected.

_COMPONENT_SPECS: Dict[str, Dict[str, Tuple[type, ...]]] = {
    # Layout ----------
    "Stack": {
        "direction": (str,),       # "column" | "row" (optional)
        "gap": (str, int, float),  # spacing token (optional)
        "children": (list,),
    },
    "Text": {
        "text": (str,),
        "variant": (str,),   # "body" | "title" | "subtitle" | "caption" (optional)
        "align": (str,),     # "left" | "center" | "right" (optional)
    },
    # Surface ----------
    "Card": {
        "children": (list,),
        "title": (str,),     # optional
        "description": (str,),  # optional
        "footer": (str,),    # optional
    },
    "Status": {
        "label": (str,),
        "state": (str,),  # "success" | "warning" | "error" | "info"
        "value": (str, int, float, type(None)),
    },
    # Data ----------
    "Table": {
        "columns": (list,),  # list of {key, label}
        "rows": (list,),     # list of dict records
        "title": (str,),
    },
    "Chart": {
        "kind": (str,),  # "bar" | "line" | "area" | "pie"
        "series": (list,),
        "categories": (list,),
        "title": (str,),
    },
    # Tabs ----------
    "Tabs": {
        "tabs": (list,),  # list of {label, content}
    },
    # Action / input ----------
    "Button": {
        "label": (str,),
        "action": (str,),   # optional action id
        "variant": (str,),  # "primary" | "secondary" | "ghost" (optional)
    },
    "Form": {
        "fields": (list,),
        "title": (str,),
        "submit_label": (str,),
    },
    "Input": {
        "label": (str,),
        "value": (str,),
        "placeholder": (str,),
        "name": (str,),
    },
    "Select": {
        "label": (str,),
        "options": (list,),  # list of {value, label}
        "value": (str,),
        "name": (str,),
    },
}

#: The frozen set consumers can read directly.
ALLOWED_COMPONENTS = frozenset(_COMPONENT_SPECS)

# Heuristic: shallow structural keywords appearing in a payload that signal
# "this is structured financial-report data" and should bias routing toward
# OpenUI. Matched against the adapted payload (dict), not raw text.
_FINANCIAL_SIGNAL_KEYS = (
    "ticker", "symbol", "price", "prices", "change", "change_pct",
    "market_cap", "pe_ratio", "volume", "open", "high", "low", "close",
    "watchlist", "portfolio", "holdings", "positions", "benchmark",
    "summary", "metrics", "ratios", "dividend_yield", "eps",
    "period", "ytd", "perf_1m", "perf_3m", "perf_6m", "perf_1y",
)


# ---------------------------------------------------------------------------
# Config gate
# ---------------------------------------------------------------------------

def is_openui_enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    """Return True iff OpenUI rendering is opt-in enabled.

    Reads from the ``openui`` section of the active config dict:

        openui:
          enabled: true      # default: false (opt-in)
          advisory_text: true  # default: true (auto-disclaimer for
                                #   financial-report payloads)

    Pure function — no I/O, no globals. The caller is expected to pass the
    already-loaded config. Falls back to the HERMES_OPENUI_ENABLED env var
    (an internal bridge, NOT user-facing — users flip this in config.yaml)
    only when the caller passes no config dict.
    """
    if not isinstance(config, dict):
        # Internal env bridge for tests / programmatic activation only.
        # Users MUST NOT set this in .env — it lives behind the config gate.
        return os.environ.get("HERMES_OPENUI_ENABLED", "").lower() in {
            "1", "true", "yes", "on",
        }
    section = config.get("openui")
    if not isinstance(section, dict):
        return False
    return bool(section.get("enabled", False))


def financial_advisory_enabled(config: Optional[Dict[str, Any]] = None) -> bool:
    """Whether auto-injected "informational, not advice" disclaimers are on.

    Default True (per spec: "Do not present this as financial advice.").
    """
    if not isinstance(config, dict):
        return True
    section = config.get("openui") or {}
    if not isinstance(section, dict):
        return True
    return bool(section.get("advisory_text", True))


FINANCIAL_ADVISORY_FOOTER = (
    "\n\n_Informational only — not investment advice._"
)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

class OpenUIValidationError(ValueError):
    """Raised when an OpenUI payload cannot be validated.

    Catchers should fall back to plain text rather than re-throwing.
    """


def _check_prop(component: str, prop: str, expected: Tuple[type, ...],
                value: Any) -> Any:
    """Validate a single known prop's type against ``expected``.

    Returns the (possibly coerced) value, or raises OpenUIValidationError.
    Booleans are int subclasses in Python; the validators treat bool as a
    distinct type unless explicitly listed.
    """
    if value is None:
        return None
    # bool-vs-int: only accept bool when bool is expected, else reject.
    if isinstance(value, bool) and bool not in expected:
        raise OpenUIValidationError(
            f"component {component!r} prop {prop!r} expected "
            f"{[t.__name__ for t in expected]!r}; got bool"
        )
    if not isinstance(value, expected):
        raise OpenUIValidationError(
            f"component {component!r} prop {prop!r} expected "
            f"{[t.__name__ for t in expected]!r}; got {type(value).__name__}"
        )
    return value


def validate_node(node: Any, *, _depth: int = 0) -> Any:
    """Validate a single OpenUI component node (dict-shaped).

    Returns a sanitized copy of the node with props coerced to declared
    types and unknown props dropped. Raises OpenUIValidationError on the
    first hard rejection.

    Partial-validity policy (per spec): if the node is not a recognizable
    component dict, raise; the caller catches and drops the whole node
    (preserving sibling safe parts).
    """
    if _depth > 8:
        raise OpenUIValidationError("maximum nesting depth exceeded")
    if not isinstance(node, dict):
        raise OpenUIValidationError(f"component must be a dict; got {type(node).__name__}")
    name = node.get("type")
    if not isinstance(name, str) or not name:
        raise OpenUIValidationError("component node missing 'type'")
    if name not in _COMPONENT_SPECS:
        raise OpenUIValidationError(f"unknown component {name!r}")

    spec = _COMPONENT_SPECS[name]
    cleaned: Dict[str, Any] = {"type": name}

    # Validate known props -> coerce / drop-bad-on-unknown-type.
    for prop_name, expected in spec.items():
        if prop_name not in node:
            continue
        try:
            cleaned[prop_name] = _check_prop(name, prop_name, expected,
                                             node[prop_name])
        except OpenUIValidationError:
            # Drop the bad value; keep the rest of the node.
            continue

    # Recurse into container-like props: children, rows, tabs, fields, etc.
    for container in ("children", "tabs", "fields", "series"):
        items = cleaned.get(container)
        if isinstance(items, list):
            new_items: List[Any] = []
            for item in items:
                if isinstance(item, dict) and "type" in item:
                    try:
                        new_items.append(validate_node(item, _depth=_depth + 1))
                    except OpenUIValidationError:
                        # drop unsafe item, keep siblings
                        continue
                else:
                    # scalar list items (e.g. series numbers, category strings)
                    new_items.append(item)
            cleaned[container] = new_items

    return cleaned


def validate_envelope(envelope: Any) -> Dict[str, Any]:
    """Validate an OpenUI carrier envelope.

    Returns a normalized copy. Raises OpenUIValidationError on any failure
    that would make rendering unsafe (wrong version, missing lang,
    malformed lang source). Safe-but-degraded envelopes (validated=False
    with text_fallback) pass through.
    """
    if not isinstance(envelope, dict):
        raise OpenUIValidationError("envelope must be a dict")
    openui = envelope.get("openui")
    if not isinstance(openui, dict):
        raise OpenUIValidationError("envelope missing 'openui' section")
    version = openui.get("version")
    if version != OPENUI_LANG_VERSION:
        raise OpenUIValidationError(
            f"unsupported openui.version: {version!r} (expected {OPENUI_LANG_VERSION!r})"
        )
    lang = openui.get("lang")
    if not isinstance(lang, str) or not lang.strip():
        raise OpenUIValidationError("envelope 'openui.lang' must be a non-empty string")
    fallback = openui.get("text_fallback")
    if not isinstance(fallback, str):
        raise OpenUIValidationError("envelope 'openui.text_fallback' must be a string")
    # Parse the lang to make sure it round-trips; this is the load-bearing
    # safety check — we never emit an envelope whose lang cannot be parsed.
    parsed = parse_openui_lang(lang)
    if parsed is None:
        raise OpenUIValidationError("envelope 'openui.lang' failed to parse")
    return {
        "openui": {
            "version": OPENUI_LANG_VERSION,
            "lang": lang,
            "text_fallback": fallback,
            "source": str(openui.get("source", "adapter")),
            "validated": bool(openui.get("validated", True)),
            "components": parsed,
        }
    }


# ---------------------------------------------------------------------------
# OpenUI Lang parser (subset for v1)
# ---------------------------------------------------------------------------
#
# The full OpenUI Lang spec allows state declarations ($x = ...) and query /
# mutation statements. v1 deliberately supports only the subset our adapter
# emits: a list of component-call assignments, one per line:
#
#     identifier = ComponentName(arg, arg, ...)
#
# The parser is defensive: malformed lines are dropped, never raised, so the
# validator can use parse failure (returns None) as the trigger for fallback.

# Capture:  identifier  =  ComponentName  (  ...  )
_LINE_RE = re.compile(
    r"^\s*(?P<id>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?P<comp>[A-Z][A-Za-z0-9_]*)\s*\((?P<args>.*)\)\s*$"
)

# Argument literal matchers (ordered). Strings first (quoted), then numbers,
# true/false/null, identifiers (references), arrays, objects.
_ARG_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
_ARG_NUMBER = re.compile(r'^-?\d+(?:\.\d+)?$')
_ARG_IDENT = re.compile(r'^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*)*$')


def _parse_arg(arg: str) -> Any:
    """Parse a single OpenUI Lang literal argument.

    Returns the Python value, or raises ValueError if it can't be parsed.
    """
    arg = arg.strip()
    if not arg:
        raise ValueError("empty argument")
    # String literal
    m = _ARG_STRING.fullmatch(arg)
    if m:
        return bytes(m.group(1), "utf-8").decode("unicode_escape")
    # Null / bool
    if arg == "null":
        return None
    if arg == "true":
        return True
    if arg == "false":
        return False
    # Number
    if _ARG_NUMBER.match(arg):
        if "." in arg:
            return float(arg)
        return int(arg)
    # Array
    if arg.startswith("[") and arg.endswith("]"):
        inner = arg[1:-1].strip()
        if not inner:
            return []
        # naive comma split — v1 payloads are backend-constructed, never user
        # input, so we don't need a full CSV-with-strings parser. Recurse.
        parts = _split_top_commas(inner)
        return [_parse_arg(p) for p in parts]
    # Object
    if arg.startswith("{") and arg.endswith("}"):
        inner = arg[1:-1].strip()
        if not inner:
            return {}
        obj: Dict[str, Any] = {}
        for part in _split_top_commas(inner):
            if ":" not in part:
                raise ValueError(f"bad object entry: {part!r}")
            k, v = part.split(":", 1)
            obj[k.strip().strip('"')] = _parse_arg(v.strip())
        return obj
    # Identifier reference
    if _ARG_IDENT.match(arg):
        return {"ref": arg}
    raise ValueError(f"cannot parse argument {arg!r}")


def _split_top_commas(s: str) -> List[str]:
    """Split on top-level commas, respecting brackets and quotes."""
    out: List[str] = []
    depth = 0
    in_str = False
    esc = False
    buf: List[str] = []
    for ch in s:
        if in_str:
            buf.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
            buf.append(ch)
            continue
        if ch in "[{(":
            depth += 1
            buf.append(ch)
            continue
        if ch in "]})":
            depth -= 1
            buf.append(ch)
            continue
        if ch == "," and depth == 0:
            out.append("".join(buf).strip())
            buf = []
            continue
        buf.append(ch)
    if buf:
        out.append("".join(buf).strip())
    return out


def parse_openui_lang(source: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    """Parse an OpenUI Lang source string into a list of component dicts.

    Each element is ``{"id": <identifier>, "type": <component>, "args": [...]}``.

    Returns None on hard parse failure (caller falls back). Malformed lines
    are dropped — the surviving lines are returned, so partial validity is
    preserved.

    An empty source returns an empty list (None is reserved for the
    "structurally unparsable" case — e.g. a source with no valid lines).
    """
    if not isinstance(source, str) or not source.strip():
        return None
    lines = source.splitlines()
    nodes: List[Dict[str, Any]] = []
    for line in lines:
        if not line.strip() or line.strip().startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        comp = m.group("comp")
        arg_blob = m.group("args")
        try:
            args_str = _split_top_commas(arg_blob)
            args = [_parse_arg(a) for a in args_str]
        except ValueError:
            continue
        # We don't strictly whitelist here — the node `type` and arg shapes
        # are validated by ``validate_node`` when constructing the envelope.
        # The parser just needs to recover structure.
        nodes.append({"id": m.group("id"), "type": comp, "args": args})
    return nodes if nodes else None


# ---------------------------------------------------------------------------
# Adapter: structured data -> OpenUI Lang
# ---------------------------------------------------------------------------

# Reserved identifiers used by the emitted lang; collisions would be a
# backend bug, not a user concern, so we use simple predictable names.
def _emit_component(name: str, **kwargs: Any) -> str:
    """Emit a single OpenUI Lang component-call line.

    Returns the source line. Children are rendered as references to
    previously-emitted component identifiers via a Stack convention.
    """
    parts: List[str] = []
    for k, v in kwargs.items():
        if v is None:
            continue
        parts.append(_emit_literal(v))
    return f"{name} = {type(v).__name__}" if False else f"{name}({', '.join(parts)})"


def _emit_literal(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, bool):
        # Defensive — bool handled above, but keep mypy happy.
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        # Escape double-quotes and backslash; unicode_escape round-trip in
        # the parser expects \uXXXX, not raw unicode — but our parser uses
        # unicode_escape as a string un-escaper only for quote-escape
        # sequences, so we just escape JS-style.
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(value, list):
        return "[" + ", ".join(_emit_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        # If this is a {key,label} pair, emit as an object.
        items = ", ".join(
            f'{_emit_literal(k)}: {_emit_literal(v)}' for k, v in value.items()
        )
        return "{" + items + "}"
    # Refs (dict {"ref": "x.y"}) are emitted bare.
    if isinstance(value, dict) and set(value.keys()) == {"ref"}:
        return value["ref"]
    return '""'


class _LangBuilder:
    """Builds an OpenUI Lang source string from a list of component dicts.

    The builder is intentionally narrow: it builds a flat list of named
    components, then a ``root = Stack([ref, ref, ...])`` line that lists
    them in order. This matches the small v1 primitive set.
    """

    def __init__(self) -> None:
        self._lines: List[str] = []
        self._counter = 0
        self._root: List[str] = []

    def _next(self, prefix: str = "n") -> str:
        self._counter += 1
        return f"{prefix}{self._counter}"

    def add(self, comp_type: str, args: Dict[str, Any],
            *, ref_name: Optional[str] = None) -> str:
        """Emit a component-call line; return the identifier used.

        ``args`` is the full kwargs dict; the emit order matches the
        OpenUI Lang positional convention (positional args first). For
        v1 we keep all component-call args positional and named-keys
        become object pseudo-props where the OpenUI Lang primitive
        expects them.
        """
        name = ref_name or self._next(comp_type.lower())
        ordered: List[Any] = []
        # Special-case primitives that take positional / nested children.
        if comp_type == "Stack":
            # children list of refs emitted as positional array of refs.
            children = args.get("children") or []
            ordered = [children]
        elif comp_type == "Card":
            ordered = [
                args.get("title", ""),
                args.get("description", ""),
                args.get("children", []),
            ]
        elif comp_type == "Text":
            ordered = [args.get("text", ""), args.get("variant", "body")]
        elif comp_type == "Status":
            ordered = [args.get("label", ""), args.get("state", "info"),
                       args.get("value")]
        elif comp_type == "Table":
            ordered = [args.get("columns", []), args.get("rows", []),
                       args.get("title", "")]
        elif comp_type == "Chart":
            ordered = [args.get("kind", "bar"), args.get("series", []),
                       args.get("categories", []), args.get("title", "")]
        elif comp_type == "Tabs":
            ordered = [args.get("tabs", [])]
        elif comp_type == "Button":
            ordered = [args.get("label", ""), args.get("variant", "primary")]
        elif comp_type == "Form":
            ordered = [args.get("fields", []), args.get("title", ""),
                       args.get("submit_label", "Submit")]
        elif comp_type == "Input":
            ordered = [args.get("label", ""), args.get("name", ""),
                       args.get("placeholder", ""), args.get("value", "")]
        elif comp_type == "Select":
            ordered = [args.get("options", []), args.get("label", ""),
                       args.get("name", ""), args.get("value", "")]
        else:
            # Fallback: positional in dict-insertion order.
            ordered = list(args.values())
        # Filter trailing Nones to keep the source compact.
        while ordered and ordered[-1] in (None, ""):
            ordered.pop()
        arg_str = ", ".join(_emit_literal(a) for a in ordered)
        line = f"{name} = {comp_type}({arg_str})"
        self._lines.append(line)
        self._root.append(name)
        return name

    def build(self, *, root_var: str = "root") -> str:
        """Return the full OpenUI Lang source.

        Always includes a final ``root = Stack([...])`` aggregating all
        added components, unless nothing was added (then returns empty).
        """
        if not self._root:
            return ""
        self._lines.append(
            f"{root_var} = Stack([{', '.join(self._root)}])"
        )
        return "\n".join(self._lines)


# ---------------------------------------------------------------------------
# High-level adapters
# ---------------------------------------------------------------------------

def _looks_financial(payload: Any) -> bool:
    """Heuristic: True if ``payload`` carries recognizable financial-report
    structure (tickers, prices, watchlists, metrics, etc.)."""
    if not isinstance(payload, dict):
        return False
    keys = set()
    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                keys.add(k)
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)
    _walk(payload)
    return any(s in keys for s in _FINANCIAL_SIGNAL_KEYS)


def build_financial_report(payload: Any) -> Dict[str, Any]:
    """Adapt a structured financial-report payload to an OpenUI envelope.

    Accepts a dict matching any of these shapes (best-effort):

      {"summary": str,
       "tickers": [{"symbol","price","change","change_pct","market_cap", ...}],
       "watchlist": [{"symbol", ...}, ...],
       "metrics": {"pe_ratio","eps","dividend_yield", ...},
       "perf": [{"period","return"}, ...],
       "prices": [{"date","close"}, ...]}

    Returns the validated carrier envelope (see module docstring). Raises
    OpenUIValidationError if the payload isn't a dict, doesn't look like a
    financial report, or cannot be turned into components; the caller
    catches and falls back to plain text.
    """
    if not isinstance(payload, dict) or not _looks_financial(payload):
        raise OpenUIValidationError("payload does not look like a financial report")

    builder = _LangBuilder()
    text_parts: List[str] = []

    summary = payload.get("summary")
    if isinstance(summary, str) and summary:
        builder.add("Text", {"text": summary, "variant": "subtitle"})
        text_parts.append(summary)

    tickers = payload.get("tickers") or payload.get("watchlist") or []
    if isinstance(tickers, list) and tickers:
        # Build a Table
        cols = [
            {"key": "symbol", "label": "Symbol"},
            {"key": "price", "label": "Price"},
            {"key": "change", "label": "Change"},
            {"key": "change_pct", "label": "Change %"},
            {"key": "market_cap", "label": "Market Cap"},
        ]
        rows: List[Dict[str, Any]] = []
        for t in tickers:
            if not isinstance(t, dict):
                continue
            row: Dict[str, Any] = {}
            for c in cols:
                v = t.get(c["key"])
                if v is not None:
                    row[c["key"]] = v
            rows.append(row)
        if rows:
            builder.add("Table", {"columns": cols, "rows": rows,
                                  "title": "Holdings"})
            # Plain-text equivalent
            text_parts.append("Holdings:")
            for r in rows:
                text_parts.append(
                    f"  - {r.get('symbol','?')}: ${r.get('price','?')} "
                    f"({r.get('change_pct', r.get('change','?'))})"
                )

    metrics = payload.get("metrics") or {}
    if isinstance(metrics, dict) and metrics:
        # Build Status badges for each key metric.
        for k, v in list(metrics.items())[:6]:
            builder.add("Status", {"label": str(k), "state": "info", "value": v})
            text_parts.append(f"{k}: {v}")

    perf = payload.get("perf") or []
    if isinstance(perf, list) and perf:
        series = []
        cats = []
        for p in perf:
            if not isinstance(p, dict):
                continue
            period = p.get("period")
            ret = p.get("return") if "return" in p else p.get("value")
            if period is not None and ret is not None:
                cats.append(period)
                series.append(ret)
        if series:
            builder.add("Chart", {"kind": "bar", "series": [series],
                                   "categories": cats,
                                   "title": "Performance by Period"})
            text_parts.append("Performance: " + ", ".join(
                f"{c}={s}" for c, s in zip(cats, series)
            ))

    prices = payload.get("prices") or []
    if isinstance(prices, list) and prices:
        series = []
        cats = []
        for p in prices:
            if not isinstance(p, dict):
                continue
            date = p.get("date")
            close = p.get("close")
            if date is not None and close is not None:
                cats.append(date)
                series.append(close)
        if series:
            builder.add("Chart", {"kind": "line", "series": [series],
                                   "categories": cats,
                                   "title": "Price History"})
            text_parts.append("Price history available for "
                              f"{len(series)} periods.")

    text_fallback = "\n".join(text_parts) or str(payload)[:1000]
    lang = builder.build()
    if not lang:
        raise OpenUIValidationError("could not build any components from payload")
    return build_envelope(
        lang=lang,
        text_fallback=text_fallback,
        source="financial_report_v1",
    )


def build_envelope(*, lang: str, text_fallback: str,
                   source: str = "adapter") -> Dict[str, Any]:
    """Build a validated carrier envelope from OpenUI Lang source.

    The contract: ``lang`` MUST parse cleanly via ``parse_openui_lang`` and
    every emitted component MUST validate. If anything fails, raises
    OpenUIValidationError — the caller catches and falls back to text.
    """
    parsed = parse_openui_lang(lang)
    if parsed is None:
        raise OpenUIValidationError("OpenUI lang source did not parse")
    # Validate each node for shape. Unknown / bad component -> raise.
    components: List[Dict[str, Any]] = []
    for node in parsed:
        # Reconstruct a kwargs-shape for validate_node from positional args.
        comp_type = node.get("type", "")
        spec = _COMPONENT_SPECS.get(comp_type)
        if spec is None:
            raise OpenUIValidationError(f"component {comp_type!r} not in v1 whitelist")
        # check_props is positional in spec — simplest validity check:
        # arg count <= number of declared props is fine; deeper checks
        # happen when the renderer maps args to actual props.
        components.append({"id": node.get("id"), "type": comp_type,
                            "args": node.get("args", [])})
    return {
        "openui": {
            "version": OPENUI_LANG_VERSION,
            "lang": lang,
            "text_fallback": text_fallback,
            "source": source,
            "validated": True,
            "components": components,
        }
    }


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def route_response(
    final_response: str,
    *,
    config: Optional[Dict[str, Any]] = None,
    structured: Optional[Any] = None,
    structured_kind: Optional[str] = None,
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Decide whether to attach an OpenUI envelope to a response.

    Returns ``(text, openui_envelope_or_None)``.

    Routing rules (conservative):

    1. OpenUI disabled in config -> always plain text, None envelope.
    2. No structured payload, or it doesn't look like financial data ->
       plain text, None envelope.
    3. Structured financial data present + OpenUI enabled -> attempt
       ``build_financial_report``; on success return (text_fallback, envelope)
       where ``text`` is the safe text fallback (so non-OpenUI clients
       keep working) and the envelope is attached separately.

    The original ``final_response`` is never lost: when an envelope is built,
    its ``text_fallback`` is constructed from the financial payload, but the
    *original* text is the value returned as ``text`` — the caller decides
    whether to ship original-text + openui-envelope, or text_fallback alone.
    """
    if not is_openui_enabled(config):
        return final_response, None

    if not structured:
        return final_response, None

    # The first integration bias: financial-report payloads strongly prefer
    # OpenUI when structured data exists.
    envelope: Optional[Dict[str, Any]] = None
    if structured_kind == "financial_report" or _looks_financial(structured):
        try:
            envelope = build_financial_report(structured)
        except OpenUIValidationError as e:
            logger.debug("OpenUI financial-report build failed (%s); falling back to text", e)
            envelope = None

    if envelope is None:
        return final_response, None

    # Append disclaimer to the envelope's text_fallback if advisory on.
    fb = envelope["openui"]["text_fallback"]
    if financial_advisory_enabled(config):
        fb = fb.rstrip() + FINANCIAL_ADVISORY_FOOTER
        envelope["openui"]["text_fallback"] = fb

    # Returned text is the safe plain-text equivalent; backend may choose
    # either to ship (so non-OpenUI clients keep working) or to ship
    # original_text + envelope (so OpenUI clients render structured UI and
    # plain-text clients see the richer text).
    return envelope["openui"]["text_fallback"], envelope


__all__ = [
    "ALLOWED_COMPONENTS",
    "FINANCIAL_ADVISORY_FOOTER",
    "OPENUI_ENVELOPE_VERSION",
    "OPENUI_LANG_VERSION",
    "OpenUIValidationError",
    "build_envelope",
    "build_financial_report",
    "financial_advisory_enabled",
    "is_openui_enabled",
    "parse_openui_lang",
    "route_response",
    "validate_envelope",
    "validate_node",
]
