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
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Union

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from .bridge import OP_LOCK, CubaseBridge, CubaseError, SETUP_HINT

TrackRef = Union[int, str]


logging.basicConfig(level=os.environ.get("NEOCP_LOG", "INFO"),
                    format="%(asctime)s %(name)s %(levelname)s %(message)s")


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
            from .link import MidoLink
            try:
                link = MidoLink()
            except Exception as e:
                raise CubaseError(f"cannot open MIDI ports: {e}. " + SETUP_HINT) from e
            _bridge = CubaseBridge(link)
        b = _bridge
    if handshake:
        b.ensure()
    return b


def set_bridge(b: Optional[CubaseBridge]) -> None:
    """Inject a bridge (tests / alternative transports)."""
    global _bridge
    _bridge = b


def _ok(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=1, default=str)


def tool(fn):
    """Register an MCP tool that converts errors into readable messages."""
    import functools

    # Every tool runs under the process-wide operation lock, also the first one that creates the bridge.
    # Exempt: stop_notes (emergency cancellation, must reach a running playback) and the two pure catalog tools.
    exempt = fn.__name__ in ("stop_notes", "search_commands", "list_command_categories")

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        from .outcome import operation, unconfirmed

        def diag(d: Dict[str, Any]) -> Dict[str, Any]:
            # every write whose echo did not arrive is named in the answer, success or failure
            w = unconfirmed()
            return {**d, "unconfirmed_writes": w} if w and "unconfirmed_writes" not in d else d

        with operation():
            try:
                if exempt:
                    res = fn(*a, **kw)
                else:
                    with OP_LOCK:
                        res = fn(*a, **kw)
                if isinstance(res, dict):
                    res = diag(res)
                if isinstance(res, (str, list)) or type(res).__name__ == "Image":
                    return res
                return _ok(res)
            except CubaseError as e:
                return _ok(diag({"error": str(e), **(getattr(e, "details", None) or {})}))
            except (ValueError, KeyError, TypeError, IndexError) as e:
                return _ok(diag({"error": f"{type(e).__name__}: {e}"}))
            except FileNotFoundError as e:
                return _ok(diag({"error": f"file not found: {e.filename or e}"}))
            except Exception as e:  # never surface a bare "Error executing tool": explain what failed
                logger.exception("tool %s failed", fn.__name__)
                return _ok(diag({"error": f"{type(e).__name__}: {e}", "tool": fn.__name__,
                                 "hint": "unexpected error; details are in the NeoCP log (stderr of the MCP server)"}))
    # Tools return JSON text (or Image content). Disable structured output: newer mcp versions (>= 1.10)
    # would otherwise build an output schema from the wrapped function's "-> Dict" annotation and reject
    # the string result ("Error executing tool ...").
    try:
        return mcp.tool(structured_output=False)(wrapper)
    except TypeError:  # mcp < 1.10 has no structured_output parameter
        return mcp.tool()(wrapper)


def current_bridge() -> Optional[CubaseBridge]:
    """The bridge if one was created (connected or not), without connecting."""
    return _bridge
