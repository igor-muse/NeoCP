"""MCP resources and prompts."""
from __future__ import annotations

import json

from .. import music as M
from ..app import mcp
from ..clients.commands import commands


@mcp.resource("neocp://commands")
def resource_commands() -> str:
    """Full catalog of Cubase key commands (category/command/label)."""
    return json.dumps(commands(), ensure_ascii=False)


@mcp.resource("neocp://drum-map")
def resource_drum_map() -> str:
    """General MIDI drum map used by the generators."""
    return json.dumps(M.DRUMS)


@mcp.prompt()
def produce_track(idea: str = "a melancholic synthwave groove at 100 BPM") -> str:
    """Guide Claude through producing an idea in Cubase."""
    return (f"Produce this in Cubase: {idea}.\n"
            "1. get_session_info to inspect the project.\n"
            "2. set_tempo, then create_track (midi/instrument) for drums, bass, chords, lead; load instruments "
            "with load_plugin (Cubase 15) or ask me to pick them.\n"
            "3. generate_* tools for parts, then record_notes_to_track for each (speed=2 is fine).\n"
            "4. Balance with set_track_volume / set_track_pan, add EQ with set_eq_band, sends with set_send.\n"
            "5. listen_to_cubase (or listen_to_meters if no loopback device) to HEAR the result: fix level, EQ and "
            "balance problems it reports, listen again, then project_action('save').")


@mcp.prompt()
def mix_check(genre: str = "pop") -> str:
    """Listen to the project and fix the mix for a genre."""
    return (f"Check and improve my mix for {genre}:\n"
            "1. run_selftest if anything fails; get_session_info.\n"
            "2. listen_to_cubase over the chorus (ask me the bars if unknown, or analyze_song_structure first).\n"
            f"3. check_mix_against_genre('{genre}') and show_spectrogram; explain the 3 biggest problems.\n"
            "4. Fix them step by step (gain_stage_tracks, fix_resonances, set_eq_band, set_send, match_loudness), "
            "listening again after each change, and report before/after numbers.")


@mcp.prompt()
def transcribe_reference(path: str = "~/Music/reference.wav") -> str:
    """Turn a reference song into MIDI parts in Cubase."""
    return (f"Transcribe {path}: analyze_audio_file for key/tempo, analyze_song_structure, then transcribe_drums "
            "(drums) and transcribe_polyphonic (bass/chords/melody). Ask me which tracks to record into, set the "
            "project tempo to the detected one and record the parts with record_notes_to_track.")
