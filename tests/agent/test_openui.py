"""Tests for the OpenUI Lang v1 integration (agent/openui.py).

Covers the cases enumerated in the implementation spec:

- plain text path remains unchanged when OpenUI is disabled
- OpenUI path is selected only when expected
- invalid OpenUI payloads fall back safely
- adapter serialization / parse round-trip for a sample payload
- financial-report routing chooses OpenUI when structured data is present
- fallback to text occurs when financial data is missing or malformed

These tests are pure Python (no I/O) except where they exercise the API
server helper seam, which reads real ``config.yaml`` via the standard
``hermes_cli.config.load_config`` path with HERMES_HOME redirected to a
tempdir by the global conftest.
"""

from __future__ import annotations

import json
import os

import pytest

from agent import openui
from agent.openui import (
    ALLOWED_COMPONENTS,
    OPENUI_LANG_VERSION,
    OpenUIValidationError,
    build_envelope,
    build_financial_report,
    is_openui_enabled,
    parse_openui_lang,
    route_response,
    validate_envelope,
    validate_node,
)


# ---------------------------------------------------------------------------
# Sample payloads
# ---------------------------------------------------------------------------

_FINANCIAL_PAYLOAD = {
    "summary": "Q3 2026 watchlist snapshot",
    "tickers": [
        {"symbol": "AAPL", "price": 182.4, "change_pct": 1.2, "change": 2.16,
         "market_cap": "2.8T"},
        {"symbol": "NVDA", "price": 119.0, "change_pct": -0.4, "change": -0.48,
         "market_cap": "2.9T"},
    ],
    "metrics": {"pe_ratio": 28.4, "dividend_yield": 0.6, "eps": 6.41},
    "perf": [
        {"period": "1M", "return": 2.1},
        {"period": "3M", "return": 5.4},
        {"period": "YTD", "return": 12.8},
    ],
}


# ---------------------------------------------------------------------------
# 1. Plain text path unchanged
# ---------------------------------------------------------------------------

class TestPlainTextPathUnchanged:
    """When OpenUI is disabled (the default), responses are byte-identical."""

    def test_disabled_defaults_to_text(self) -> None:
        text, env = route_response("hi there")
        assert text == "hi there"
        assert env is None

    def test_disabled_even_with_structured_payload(self) -> None:
        text, env = route_response(
            "summary text", config={"openui": {"enabled": False}},
            structured=_FINANCIAL_PAYLOAD,
        )
        assert text == "summary text"  # original, untouched
        assert env is None

    def test_disabled_block_absent(self) -> None:
        # No `openui` key in config -> treated as disabled.
        text, env = route_response(
            "ans", config={"display": {"compact": False}},
            structured=_FINANCIAL_PAYLOAD,
        )
        assert text == "ans"
        assert env is None

    def test_is_openui_enabled_default_false(self) -> None:
        assert is_openui_enabled(None) is False
        assert is_openui_enabled({}) is False
        assert is_openui_enabled({"openui": {}}) is False
        assert is_openui_enabled({"openui": {"enabled": False}}) is False


# ---------------------------------------------------------------------------
# 2. OpenUI path is selected only when expected
# ---------------------------------------------------------------------------

class TestOpenUIRouting:
    """OpenUI is opt-in and only triggers for structured payloads."""

    def test_enabled_with_financial_payload_emits_envelope(self) -> None:
        cfg = {"openui": {"enabled": True, "advisory_text": False}}
        text, env = route_response(
            "summary text", config=cfg, structured=_FINANCIAL_PAYLOAD,
        )
        assert env is not None
        assert env["openui"]["version"] == OPENUI_LANG_VERSION
        assert env["openui"]["validated"] is True
        assert "Stack" in env["openui"]["lang"]
        # Text body should be the safe text fallback (with summary etc.)
        assert "AAPL" in text

    def test_enabled_with_non_financial_payload_no_envelope(self) -> None:
        cfg = {"openui": {"enabled": True}}
        text, env = route_response(
            "ans", config=cfg, structured={"unrelated": "data"},
        )
        assert env is None
        assert text == "ans"

    def test_route_response_explicit_kind_hint(self) -> None:
        """Routing stays conservative — non-financial kind never triggers
        OpenUI even when enabled."""
        cfg = {"openui": {"enabled": True}}
        text, env = route_response(
            "ans", config=cfg, structured={"x": 1}, structured_kind="other",
        )
        assert env is None
        # If kind hint is financial_report but data has no financial keys,
        # the adapter still rejects it (fall back to text).
        text, env = route_response(
            "ans", config=cfg, structured={"foo": "bar"},
            structured_kind="financial_report",
        )
        assert env is None
        assert text == "ans"


# ---------------------------------------------------------------------------
# 3. Invalid payloads fall back safely
# ---------------------------------------------------------------------------

class TestInvalidPayloadFallback:
    """The adapter never raises through the router; invalid payloads fall
    back to text."""

    def test_router_catches_validation_errors(self) -> None:
        cfg = {"openui": {"enabled": True}}
        # Direct adapter call raises:
        with pytest.raises(OpenUIValidationError):
            build_financial_report({"unrelated": "data"})
        # Router turns the same failure into a safe fallback.
        text, env = route_response(
            "ans", config=cfg, structured={"unrelated": "data"},
        )
        assert env is None and text == "ans"

    def test_envelope_wrong_version_rejected(self) -> None:
        bad = {"openui": {"version": "openui-lang-v9",
                          "lang": "x = Text()", "text_fallback": "x",
                          "validated": True}}
        with pytest.raises(OpenUIValidationError):
            validate_envelope(bad)

    def test_envelope_missing_lang_rejected(self) -> None:
        bad = {"openui": {"version": OPENUI_LANG_VERSION,
                          "text_fallback": "x", "validated": True}}
        with pytest.raises(OpenUIValidationError):
            validate_envelope(bad)

    def test_envelope_unparseable_lang_rejected(self) -> None:
        bad = {"openui": {"version": OPENUI_LANG_VERSION,
                          "lang": "totally not openui lang",
                          "text_fallback": "x", "validated": True}}
        with pytest.raises(OpenUIValidationError):
            validate_envelope(bad)

    def test_validate_node_rejects_unknown_component(self) -> None:
        with pytest.raises(OpenUIValidationError):
            validate_node({"type": "Malicious", "text": "x"})

    def test_validate_node_rejects_non_dict(self) -> None:
        with pytest.raises(OpenUIValidationError):
            validate_node("hello")
        with pytest.raises(OpenUIValidationError):
            validate_node(["x"])

    def test_validate_node_partial_validity(self) -> None:
        """A node with one bad prop keeps the safe props and drops bad."""
        n = validate_node({"type": "Text", "text": "hi",
                            "variant": "body", "should_be_dropped": 99})
        assert n["type"] == "Text"
        assert n["text"] == "hi"
        assert n["variant"] == "body"
        assert "should_be_dropped" not in n

    def test_validate_node_drops_bad_typed_prop(self) -> None:
        n = validate_node({"type": "Text", "text": 123})  # text must be str
        # bad prop dropped; node survives (partial-validity policy)
        assert n["type"] == "Text"
        assert "text" not in n

    def test_validate_node_max_depth(self) -> None:
        """Excessive nesting safely degrades — either raises (rejected
        outright) or the overflow node is dropped (partial-validity). The
        invariant we test is that a deeply-nested Stack never produces a
        runaway-render payload: the validator must terminate bounded."""
        node = {"type": "Stack", "children": []}
        cur = node["children"]
        for _ in range(12):
            inner = {"type": "Stack", "children": []}
            cur.append(inner)
            cur = inner["children"]
        # Either outcome is acceptable per the spec's partial-validity rule;
        # both terminate bounded and never let the bad stack through intact.
        try:
            result = validate_node(node)
        except OpenUIValidationError:
            return  # accepted path: rejected outright
        # If it didn't raise, the outer node must have its children list
        # truncated (the overflow nodes were dropped, not preserved).
        assert result["type"] == "Stack"
        top_children = result.get("children", [])
        # The validator's depth budget is 8: by the time a node recurses 8
        # levels deep it must raise on the 9th. The partial-validity policy
        # then drops the over-budget subtree, so the surviving tree cannot be
        # 12-deep. Bound it at the budget plus one for the root.
        def _depth(lst: list) -> int:
            d = 1
            for c in lst:
                if isinstance(c, dict) and isinstance(c.get("children"), list):
                    d = max(d, 1 + _depth(c["children"]))
            return d
        assert _depth(top_children) <= 9, (
            "nested stack survived validation deeper than the depth budget"
        )


# ---------------------------------------------------------------------------
# 4. Adapter serialization / parse round-trip
# ---------------------------------------------------------------------------

class TestSerializationRoundTrip:
    """Build -> lang -> parse -> nodes round-trips faithfully."""

    def test_financial_report_round_trip(self) -> None:
        env = build_financial_report(_FINANCIAL_PAYLOAD)
        lang = env["openui"]["lang"]
        parsed = parse_openui_lang(lang)
        assert parsed is not None
        # Every emitted line is a recognized component.
        for node in parsed:
            assert node["type"] in ALLOWED_COMPONENTS
        # The root node is a Stack containing all previous node ids.
        root = parsed[-1]
        assert root["type"] == "Stack"
        child_args = root["args"][0]
        assert all(isinstance(c, dict) and "ref" in c for c in child_args)

    def test_build_envelope_validates(self) -> None:
        env = build_envelope(
            lang='x = Text("hi", "body")\nroot = Stack([x])',
            text_fallback="hi",
        )
        v = validate_envelope(env)
        assert v["openui"]["validated"] is True
        assert len(v["openui"]["components"]) == 2

    def test_build_envelope_rejects_unknown_component(self) -> None:
        with pytest.raises(OpenUIValidationError):
            build_envelope(
                lang='x = BadComp(1)\nroot = Stack([x])',
                text_fallback="x",
            )

    def test_build_envelope_rejects_unparseable(self) -> None:
        with pytest.raises(OpenUIValidationError):
            build_envelope(
                lang="this is not openui",
                text_fallback="x",
            )

    def test_parser_partial_validity(self) -> None:
        """Malformed lines are dropped; surviving valid lines are returned."""
        src = (
            'x = Text("a")\n'
            'not a valid line\n'
            'y = Status("p", "info", 5)\n'
            'root = Stack([x, y])\n'
        )
        parsed = parse_openui_lang(src)
        assert parsed is not None
        ids = [n["id"] for n in parsed]
        # Two named components + the root
        assert ids == ["x", "y", "root"]

    def test_parser_empty_and_comments(self) -> None:
        src = '\n# comment\n   \nx = Text("a")\n'
        parsed = parse_openui_lang(src)
        assert parsed is not None
        assert len(parsed) == 1
        assert parsed[0]["id"] == "x"

    def test_parser_unparsable_returns_none(self) -> None:
        assert parse_openui_lang("") is None
        assert parse_openui_lang(None) is None
        assert parse_openui_lang("totally invalid") is None


# ---------------------------------------------------------------------------
# 5. Financial-report routing chooses OpenUI when structured data present
# ---------------------------------------------------------------------------

class TestFinancialReportRouting:
    """The headline integration: structured financial data -> OpenUI."""

    def test_routes_to_openui_when_financial_data_present(self) -> None:
        cfg = {"openui": {"enabled": True, "advisory_text": False}}
        text, env = route_response(
            "summary text", config=cfg, structured=_FINANCIAL_PAYLOAD,
        )
        assert env is not None
        # Contains Table, Status blocks, Chart for perf, etc.
        lang = env["openui"]["lang"]
        assert "Table(" in lang, f"expected Table in: {lang}"
        assert "Status(" in lang
        assert "Chart(" in lang
        assert "root = Stack(" in lang

    def test_financial_disclaimer_appended_by_default(self) -> None:
        cfg = {"openui": {"enabled": True}}  # advisory_text defaults True
        text, env = route_response(
            "summary", config=cfg, structured=_FINANCIAL_PAYLOAD,
        )
        assert env is not None
        assert "not investment advice" in env["openui"]["text_fallback"]

    def test_financial_disclaimer_off_when_disabled(self) -> None:
        cfg = {"openui": {"enabled": True, "advisory_text": False}}
        text, env = route_response(
            "summary", config=cfg, structured=_FINANCIAL_PAYLOAD,
        )
        assert env is not None
        assert "not investment advice" not in env["openui"]["text_fallback"]

    def test_partial_financial_data_still_routes(self) -> None:
        """Even with just a watchlist+summary, OpenUI is preferred."""
        cfg = {"openui": {"enabled": True, "advisory_text": False}}
        payload = {
            "summary": "weekly watchlist",
            "watchlist": [{"symbol": "MSFT", "price": 412.3}],
        }
        text, env = route_response("ans", config=cfg, structured=payload)
        assert env is not None
        assert "Table(" in env["openui"]["lang"]

    def test_looks_financial_heuristic(self) -> None:
        # Direct heuristic check
        assert openui._looks_financial(_FINANCIAL_PAYLOAD)
        assert openui._looks_financial({"symbol": "AAPL", "price": 12})
        assert not openui._looks_financial({"unrelated": "data"})
        assert not openui._looks_financial({})
        assert not openui._looks_financial(None)


# ---------------------------------------------------------------------------
# 6. Fallback to text when financial data is missing or malformed
# ---------------------------------------------------------------------------

class TestFinancialFallback:
    """Missing / malformed financial data falls back to text."""

    def test_missing_payload_no_envelope(self) -> None:
        cfg = {"openui": {"enabled": True}}
        text, env = route_response("ans", config=cfg, structured=None)
        assert env is None
        assert text == "ans"

    def test_empty_payload_no_envelope(self) -> None:
        cfg = {"openui": {"enabled": True}}
        text, env = route_response("ans", config=cfg, structured={})
        assert env is None

    def test_malformed_payload_falls_back(self) -> None:
        cfg = {"openui": {"enabled": True}}
        text, env = route_response(
            "ans", config=cfg, structured={"not": "financial", "data": 1},
        )
        assert env is None
        assert text == "ans"

    def test_non_dict_payload_falls_back(self) -> None:
        cfg = {"openui": {"enabled": True}}
        text, env = route_response(
            "ans", config=cfg, structured="a string payload",
        )
        assert env is None

    def test_financial_report_with_no_recognized_components(self) -> None:
        """A payload that looks financial but yields no usable blocks
        raises OpenUIValidationError (caller catches)."""
        with pytest.raises(OpenUIValidationError):
            # has 'price' (looks financial) but no tickers / metrics / perf
            build_financial_report({"price": 100})

    def test_router_swallows_adapter_failure(self) -> None:
        """Adapter raises, router catches — text path wins."""
        cfg = {"openui": {"enabled": True}}
        # looks-financial (has 'price' key) but no useful blocks -> raises
        # inside adapter. Router must not propagate.
        text, env = route_response(
            "ans", config=cfg, structured={"price": 100},
        )
        assert env is None
        assert text == "ans"


# ---------------------------------------------------------------------------
# 7. API server integration seam (real config load path)
# ---------------------------------------------------------------------------

class TestApiServerIntegration:
    """Smoke tests for the api_server.py OpenUI seam against the real
    ``hermes_cli.config.load_config`` path. Sets HERMES_HOME to a per-test
    temp dir so we write a real config.yaml that load_config will pick up.
    """

    def _setup_home_with_config(
        self, tmp_path, enabled: bool, advisory: bool = True
    ):
        os.environ["HERMES_HOME"] = str(tmp_path)
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "openui:\n"
            f"  enabled: {'true' if enabled else 'false'}\n"
            f"  advisory_text: {'true' if advisory else 'false'}\n"
        )

    def test_no_openui_section_means_disabled(self, tmp_path, monkeypatch) -> None:
        self._setup_home_with_config(tmp_path, enabled=False)
        from gateway.platforms.api_server import (
            _maybe_build_openui_envelope,
            _maybe_attach_openui_content_part,
        )
        body = {"messages": [{"role": "user", "content": "hi"}],
                "metadata": {"openui": {"financial_report": _FINANCIAL_PAYLOAD}}}
        env = _maybe_build_openui_envelope(body)
        assert env is None
        msg = {"role": "assistant", "content": "ans"}
        out = _maybe_attach_openui_content_part(msg, None)
        assert out is msg and out["content"] == "ans"

    def test_enabled_emits_envelope_and_attaches(self, tmp_path, monkeypatch) -> None:
        self._setup_home_with_config(tmp_path, enabled=True, advisory=False)
        from gateway.platforms.api_server import (
            _maybe_build_openui_envelope,
            _maybe_attach_openui_content_part,
        )
        body = {"messages": [{"role": "user", "content": "hi"}],
                "metadata": {"openui": {"financial_report": _FINANCIAL_PAYLOAD}}}
        env = _maybe_build_openui_envelope(body)
        assert env is not None, "expected envelope when openui.enabled=true + structured payload"
        assert env["openui"]["version"] == OPENUI_LANG_VERSION
        msg = {"role": "assistant", "content": "plain ans"}
        out = _maybe_attach_openui_content_part(msg, env)
        assert isinstance(out["content"], list)
        types = [p["type"] for p in out["content"]]
        assert types == ["text", "openui"]
        text_part = out["content"][0]
        assert text_part["text"] == "plain ans"
        openui_part = out["content"][1]
        assert openui_part["version"] == OPENUI_LANG_VERSION
        assert "Stack" in openui_part["lang"]

    def test_no_metadata_disabled(self, tmp_path, monkeypatch) -> None:
        self._setup_home_with_config(tmp_path, enabled=True)
        from gateway.platforms.api_server import _maybe_build_openui_envelope
        body = {"messages": [{"role": "user", "content": "hi"}]}
        assert _maybe_build_openui_envelope(body) is None

    def test_non_dict_payload_falls_back(self, tmp_path, monkeypatch) -> None:
        self._setup_home_with_config(tmp_path, enabled=True)
        from gateway.platforms.api_server import _maybe_build_openui_envelope
        body = {"messages": [{"role": "user", "content": "hi"}],
                "metadata": {"openui": {"financial_report": "not a dict"}}}
        assert _maybe_build_openui_envelope(body) is None
