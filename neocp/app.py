"""The MCP application: server instance, the shared Cubase bridge and the @tool decorator.

Layers (imports only go downwards):
  neocp.tools.*    MCP tools, one module per area; they register themselves on `mcp` when imported
  neocp.clients.*  thin clients over the bridge: mixer mirror values, DirectAccess, key commands, transport
  neocp.bridge     the MIDI Remote client (SysEx JSON-RPC over loopMIDI, mirror of the script's controls)
  neocp.models     shapes of the data the clients return
Pure analysis (neocp.audio, neocp.voice, neocp.music, ...) never touches Cubase.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError as _ToolError
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError as _ToolError

from .bridge import OP_LOCK, CubaseBridge, CubaseError, SETUP_HINT
from .validate import find_non_finite

TrackRef = Union[int, str]


logger = logging.getLogger("neocp")


INSTRUCTIONS = """Control Steinberg Cubase/Nuendo (13+) live through its MIDI Remote API.

How Cubase thinks (important):
* Tracks are addressed by index (0 = first channel in the MixConsole, excluding input/output busses).
* Deep editing (inserts, EQ, pre-filter, strip, instrument, quick controls, plug-in parameters)
  always acts on the SELECTED track: tools that take track_index select it first.
* Anything in Cubase's menus/key commands can be run with execute_command; use search_commands
  to find the exact category/command pair (1400+ commands: add tracks, quantize, bounce, export...).
* Notes cannot be written directly into parts by the API. Use record_notes_to_track: it arms the
  track, records the notes in real time from the 'NeoCP Notes' MIDI port and stops (optionally
  faster than real time and quantized). Or export_midi_file for drag & drop.
* Plug-in parameters / loading plug-ins use DirectAccess (Cubase 13.0.50+, plug-in loading 15+).
* You can LISTEN: listen_to_cubase plays a section and analyses the audio (LUFS, spectrum, key, chords,
  tempo, mix suggestions); listen_to_meters works without any audio routing; transcribe_audio turns a hummed
  melody into notes; compare_to_reference compares with a reference track; show_spectrogram lets you SEE it;
  analyze_song_structure finds intro/verse/chorus; gain_stage_tracks, fix_resonances, match_loudness and
  auto_mix_pass close the loop (listen -> adjust -> listen again).
* transcribe_drums turns drum audio into a GM drum pattern; check_mix_against_genre compares a mix with
  typical genre ranges; run_selftest diagnoses the setup; bind_new_command exposes any new Cubase 16
  key command.
* transcribe_polyphonic turns audio with chords + bass + melody into MIDI parts (and chord names),
  and can record them into tracks.
* write_automation performs fader/pan/send/plug-in moves in real time (ramps, fades, LFO, sidechain duck,
  trance gate, breakpoints). load_instrument / load_effect / create_instrument_track load plug-ins by
  name (Cubase 15+).
* Values are reported with Cubase's own display strings (e.g. "-6.02 dB"), use them to verify.
Always call get_session_info first to see tracks and transport state.
"""


mcp = _Server("NeoCP", instructions=INSTRUCTIONS)


_bridge: Optional[CubaseBridge] = None


_bridge_lock = threading.Lock()


DATA = Path(__file__).parent / "data"


def bridge(handshake: bool = True) -> CubaseBridge:
    """Return a connected bridge (created lazily so the server starts without Cubase). handshake=False only
    creates it (diagnostics that must work while Cubase does not answer)."""
    global _bridge
    with _bridge_lock:
        if _bridge is None:
            from . import config
            from .link import MidoLink
            config.write_mode()  # an invalid NEOCP_WRITE_MODE stops here, before any port is opened
            try:
                link = MidoLink()
            except Exception as e:
                raise CubaseError(f"cannot open MIDI ports: {e}. " + SETUP_HINT) from e
            try:
                _bridge = CubaseBridge(link)
            except BaseException:
                link.close()
                raise
        b = _bridge
    if handshake:
        b.ensure()
    return b


def set_bridge(b: Optional[CubaseBridge]) -> None:
    """Inject a bridge (tests / alternative transports)."""
    global _bridge
    _bridge = b


def configure_logging() -> None:
    """Logging of the server process (called by the entry point, never on import). NEOCP_LOG = level name."""
    level = (os.environ.get("NEOCP_LOG") or "INFO").strip().upper()
    if not isinstance(logging.getLevelName(level), int):
        level = "INFO"
    # NeoCP's own logger gets its own stderr handler (the MCP SDK configures the root logger itself when
    # the server object is made, so basicConfig would do nothing here)
    log = logging.getLogger("neocp")
    if not any(getattr(h, "_neocp", False) for h in log.handlers):
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        h._neocp = True  # type: ignore[attr-defined]
        log.addHandler(h)
    log.setLevel(level)
    log.propagate = False


# Types a tool result may hold besides JSON's own; anything else is a bug of the tool (counted, logged).
_FALLBACKS: List[str] = []


def _json_default(o: Any) -> Any:
    import dataclasses
    try:
        import numpy as np
        if isinstance(o, np.generic):
            return o.item()
        if isinstance(o, np.ndarray):
            return o.tolist()
    except ImportError:  # pragma: no cover
        pass
    if isinstance(o, (set, frozenset)):
        return sorted(o, key=str)
    if isinstance(o, Path):
        return str(o)
    if dataclasses.is_dataclass(o) and not isinstance(o, type):
        return dataclasses.asdict(o)
    _FALLBACKS.append(type(o).__name__)
    logger.warning("result holds a %s: written as text", type(o).__name__)
    return str(o)


def _finite(obj: Any) -> Any:
    """NaN and +-Infinity become null (JSON has no such numbers; unmeasurable values are null), also inside
    sets, dataclasses and numpy values, which are converted here before the encoder sees them."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_finite(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return [_finite(v) for v in sorted(obj, key=str)]
    import dataclasses
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return _finite(dataclasses.asdict(obj))
    try:
        import numpy as np
        if isinstance(obj, np.floating):
            return float(obj) if np.isfinite(obj) else None
        if isinstance(obj, np.ndarray):
            return _finite(obj.tolist())
    except ImportError:  # pragma: no cover
        pass
    return obj


def _ok(data: Any) -> str:
    """Strict JSON: no NaN/Infinity tokens (they are null), known non-JSON types converted explicitly."""
    return json.dumps(_finite(data), ensure_ascii=False, indent=1, default=_json_default, allow_nan=False)


def tool_failed(res: Any) -> bool:
    """The error contract of every tool: a failure is a raised exception or a result object with a top-level
    "error" (partial results, cleanup problems and unconfirmed writes sit next to it). Over MCP such a call is
    returned with isError=True and that JSON as its text."""
    return isinstance(res, dict) and bool(res.get("error"))


def tool(fn=None, *, diagnostic: bool = False):
    """Register an MCP tool that converts errors into readable messages and flags them as MCP errors.

    Calling the tool from Python (tests, nested workflows via __wrapped__ excepted) returns the JSON text in
    both cases; the MCP entry raises the SDK's ToolError with the same text, so the client sees isError=True.
    diagnostic=True: the tool reports problems as data (connection_status, run_selftest): only exceptions are
    failures, and it runs even with invalid NEOCP_* settings (it reports them). Every other tool checks all
    settings first, so an invalid one stops it before it prepares or changes anything (and cannot surface
    half way, e.g. in a cleanup step)."""
    if fn is None:
        return lambda f: tool(f, diagnostic=diagnostic)
    import functools

    # Every tool runs under the process-wide operation lock, also the first one that creates the bridge.
    # Exempt: stop_notes (emergency cancellation, must reach a running playback) and the two pure catalog tools.
    exempt = fn.__name__ in ("stop_notes", "search_commands", "list_command_categories")

    def run(*a, **kw) -> Tuple[Any, bool]:
        from .outcome import operation, unconfirmed

        def diag(d: Dict[str, Any]) -> Dict[str, Any]:
            # every write whose echo did not arrive is named in the answer, success or failure
            w = unconfirmed()
            return {**d, "unconfirmed_writes": w} if w and "unconfirmed_writes" not in d else d

        with operation():
            try:
                if not diagnostic and not exempt:
                    from . import config
                    problems = config.check()
                    if problems:
                        raise ValueError("invalid settings: " + "; ".join(problems))
                bad = find_non_finite(list(a)) or find_non_finite(kw)
                if bad:
                    raise ValueError(f"argument {bad} must be a finite number (NaN and Infinity are not accepted)")
                if exempt:
                    res = fn(*a, **kw)
                else:
                    with OP_LOCK:
                        res = fn(*a, **kw)
                failed = not diagnostic and tool_failed(res)
                if isinstance(res, dict):
                    res = diag(res)
                    if failed and "error_type" not in res:
                        res = {**res, "error_type": "reported"}  # a failure the tool returned (with its partial results)
                if isinstance(res, (str, list)) or type(res).__name__ == "Image":
                    return res, False
                return _ok(res), failed
            except CubaseError as e:
                return _ok(diag({"error": str(e), "error_type": type(e).__name__,
                                 **(getattr(e, "details", None) or {})})), True
            except (ValueError, KeyError, TypeError, IndexError) as e:
                return _ok(diag({"error": f"{type(e).__name__}: {e}", "error_type": "invalid_request"})), True
            except FileNotFoundError as e:
                return _ok(diag({"error": f"file not found: {e.filename or e}", "error_type": "file_not_found"})), True
            except Exception as e:  # never surface a bare "Error executing tool": explain what failed
                logger.exception("tool %s failed", fn.__name__)
                return _ok(diag({"error": f"{type(e).__name__}: {e}", "error_type": "unexpected", "tool": fn.__name__,
                                 "hint": "unexpected error; details are in the NeoCP log (stderr of the MCP server)"})), True

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return run(*a, **kw)[0]

    @functools.wraps(fn)
    def mcp_entry(*a, **kw):
        out, failed = run(*a, **kw)
        if failed:
            raise _ToolError(out)  # isError=True; the text is the same JSON (after the SDK's "Error executing tool" prefix)
        return out
    # Tools return JSON text (or Image content). Disable structured output: newer mcp versions (>= 1.10)
    # would otherwise build an output schema from the wrapped function's "-> Dict" annotation and reject
    # the string result ("Error executing tool ...").
    try:
        mcp.tool(structured_output=False)(mcp_entry)
    except TypeError:  # mcp < 1.10 has no structured_output parameter
        mcp.tool()(mcp_entry)
    wrapper.mcp_entry = mcp_entry  # type: ignore[attr-defined]
    return wrapper


def current_bridge() -> Optional[CubaseBridge]:
    """The bridge if one was created (connected or not), without connecting."""
    return _bridge
