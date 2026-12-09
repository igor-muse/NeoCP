"""Call tools THROUGH the MCP server (as Claude does), not as plain Python functions.

Regression test for structured-output validation rejecting the JSON-string results
("Error executing tool ...") on mcp >= 1.10.
"""
import asyncio
import json

import numpy as np

from neocp import server as S


def _call(name, args):
    res = asyncio.run(S.mcp.call_tool(name, args))
    # mcp 2.x: CallToolResult; mcp 1.x: (content, structured) tuple or list of content
    if hasattr(res, "content"):
        assert not getattr(res, "is_error", False) and not getattr(res, "isError", False), res
        content = res.content
    elif isinstance(res, tuple):
        content = res[0]
    else:
        content = res
    return content


def _text(content):
    for c in content:
        if getattr(c, "type", None) == "text":
            return c.text
    raise AssertionError(f"no text content in {content}")


def test_offline_tool_through_mcp():
    out = json.loads(_text(_call("music_theory", {"key": "A minor"})))
    assert out["notes"][0].startswith("A")


def test_all_tools_have_no_output_schema():
    tools = asyncio.run(S.mcp.list_tools())
    bad = [t.name for t in tools if getattr(t, "outputSchema", None) or getattr(t, "output_schema", None)]
    assert not bad, bad


def test_cubase_tool_through_mcp(mock_bridge):
    out = json.loads(_text(_call("get_session_info", {})))
    assert [t["name"] for t in out["tracks"]] == ["Drums", "Bass", "Keys"]
    out = json.loads(_text(_call("set_track_volume", {"track": 1, "normalized": 0.3})))
    assert abs(out["value"] - 0.3) < 0.01


def test_image_tool_through_mcp(tmp_path):
    from neocp import audio as A
    p = tmp_path / "x.wav"
    t = np.arange(48000) / 48000
    A.save_wav(str(p), np.sin(2 * np.pi * 440 * t) * 0.3, 48000)
    content = _call("show_spectrogram", {"path": str(p)})
    types = [getattr(c, "type", None) for c in content]
    assert "image" in types and "text" in types


# --- error contract (review M-24, m-06) -----------------------------------------------------------------------

def _stdio_session(calls):
    """Run the real server (python -m neocp.server) and call tools through an MCP client session over stdio."""
    import os
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        env = {**os.environ, "NEOCP_LOG": "WARNING"}
        params = StdioServerParameters(command=sys.executable, args=["-m", "neocp.server"], env=env)
        async with stdio_client(params) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [await s.call_tool(name, args) for name, args in calls]
    return asyncio.run(go())


def _is_error(res):
    return bool(getattr(res, "is_error", None) or getattr(res, "isError", None))


def _error_object(res):
    text = _text(res.content)
    body = text.split(": ", 1)[1] if text.startswith("Error executing tool") else text
    return json.loads(body)


def test_failures_are_mcp_errors_over_a_real_client_session():
    ok, bad, nan = _stdio_session([
        ("music_theory", {"key": "A minor"}),
        ("generate_arpeggio", {"chords": ["Am"], "rate": 0}),
        ("generate_arpeggio", {"chords": ["Am"], "rate": "NaN"}),
    ])
    assert not _is_error(ok) and json.loads(_text(ok.content))["notes"][0].startswith("A")
    assert _is_error(bad)
    err = _error_object(bad)
    assert "rate" in err["error"] and err["error_type"] == "invalid_request"
    assert _is_error(nan) and "finite" in _error_object(nan)["error"]


def test_error_result_returned_by_a_tool_is_flagged(monkeypatch):
    """A tool that reports {"error": ...} (with partial results) is a failure over MCP too."""
    from neocp.app import tool

    @tool
    def _neocp_test_partial() -> dict:
        return {"created": 1, "error": "the second one failed"}
    try:
        # direct Python call: JSON text, unchanged
        assert json.loads(_neocp_test_partial())["created"] == 1
        try:
            asyncio.run(S.mcp.call_tool("_neocp_test_partial", {}))
        except Exception as e:
            assert type(e).__name__ == "ToolError"
            body = json.loads(str(e).split(": ", 1)[1])
            assert body == {"created": 1, "error": "the second one failed", "error_type": "reported"}
        else:
            raise AssertionError("not flagged")
    finally:
        try:
            S.mcp.remove_tool("_neocp_test_partial")
        except Exception:
            S.mcp._tool_manager._tools.pop("_neocp_test_partial", None)


def test_nested_workflow_failure_reaches_the_outer_tool(monkeypatch):
    """A nested call (__wrapped__) raises; the outer tool turns it into one flagged failure."""
    from neocp.tools import compose

    def boom(*a, **k):
        raise ValueError("inner failed")
    monkeypatch.setattr(compose.M, "chord_progression", boom)
    try:
        asyncio.run(S.mcp.call_tool("generate_chord_progression", {"chords": ["C"]}))
    except Exception as e:
        assert "inner failed" in str(e) and type(e).__name__ == "ToolError"
    else:
        raise AssertionError("not flagged")


def test_strict_json_results():
    from neocp.app import _ok, _FALLBACKS
    from pathlib import Path
    out = json.loads(_ok({"a": float("nan"), "b": [float("inf"), np.float32(1.5), np.float64("-inf")],
                          "c": np.arange(3), "d": Path("x"), "e": {2, 1}}))
    assert out == {"a": None, "b": [None, 1.5, None], "c": [0, 1, 2], "d": "x", "e": [1, 2]}
    n = len(_FALLBACKS)
    assert json.loads(_ok({"o": object()}))["o"].startswith("<object")
    assert len(_FALLBACKS) == n + 1


def test_non_finite_arguments_are_rejected_before_the_tool_runs(mock_bridge, monkeypatch):
    sent = []
    for name in ("send_sysex", "send_cc"):
        orig = getattr(mock_bridge.link, name)
        monkeypatch.setattr(mock_bridge.link, name, lambda *a, _o=orig, _n=name: (sent.append(_n), _o(*a))[1])
    for args in ({"track": 0, "normalized": float("nan")}, {"track": 0, "normalized": float("inf")},
                 {"track": 0, "db": float("-inf")}):
        out = json.loads(S.set_track_volume(**args))
        assert "finite" in out["error"], out
    assert sent == []
