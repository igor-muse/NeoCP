"""NeoCP server – exposes Steinberg Cubase / Nuendo to MCP clients (Claude etc.).

The tools live in neocp.tools.* (one module per area) and register themselves on neocp.app.mcp when imported.
This module imports them all, in the order they are listed to MCP clients, and re-exports their names so that
`neocp.server.<tool>` keeps working.
"""
from __future__ import annotations

from . import __version__  # noqa: F401
from .app import (configure_logging, DATA, INSTRUCTIONS, TrackRef, bridge, current_bridge, logger, mcp,  # noqa: F401
                  set_bridge, tool, _ok)
from .bridge import CubaseBridge, CubaseError  # noqa: F401

from .clients.mixer import (  # noqa: F401
    _fader_db, _flag, _set_level, _set_toggle, _val)

from .clients.directaccess import (  # noqa: F401
    _da_channels, _mixer_tracks, _norm_title, _plugin_param_object, _read_all_params, _selected_channels)

from .clients.transport import (  # noqa: F401
    _bar_of, _is_musical, _locate, _position_string, _set_locators)

from .clients.commands import (  # noqa: F401
    QUICK, _best_command, _command_checked, _observable_state, _search, commands)

from .tools.common import (  # noqa: F401
    _bpm_or_none, _channel_summary, _export_dir, _plugin, _resolve_track, _save_json, _select, _select_exclusive,
    _sends, _sync_tracks, _track_count_hint, _wait_restored, _wait_vanished)

from .tools.session import (  # noqa: F401
    _SETTINGS_RELOAD_FROM_BR, _expected_build, _reload_via_settings, _wait_new_boot, connection_status,
    clear_time_check_block, get_selected_track_info, get_session_info, get_track_info, list_tracks, reconnect,
    reload_bridge_script,
    review_project)

from .tools.transport import (  # noqa: F401
    get_transport_state, set_cycle, set_loop_range, set_metronome, set_position, set_tempo, transport)

from .tools.selftest import (  # noqa: F401
    run_selftest)

from .tools.mixer import (  # noqa: F401
    bank, channel_meters, get_meters, mixer_overview, select_track, set_send, set_track_pan, set_track_state, set_track_volume)

from .tools.tracks import (  # noqa: F401
    MIXER_TRACK_TYPES, NO_DIALOG_TYPES, TRACK_TYPES, create_track, remove_tracks, track_operation)

from .tools.commands import (  # noqa: F401
    bind_new_command, execute_command, list_command_categories, project_action, search_commands, set_quantize_grid)

from .tools.strip import (  # noqa: F401
    _target, instrument_parameter_bank, set_eq_band, set_insert_state, set_instrument_parameter, set_pre_filter,
    set_quick_control, set_strip_module)

from .tools.host_objects import (  # noqa: F401
    explore_host_objects, find_host_objects, get_object_parameters, host_object_changes, parameter_edit_lock,
    set_object_parameter)

from .tools.routing import (  # noqa: F401
    _routing_targets, get_track_routing, probe_parameter_values)

from .tools.controls import (  # noqa: F401
    control_room, control_room_channel, control_room_source, list_controls, set_control, set_cue_send)

from .tools.compose import (  # noqa: F401
    _notes_result, export_midi_file, generate_arpeggio, generate_bassline, generate_chord_progression,
    generate_drum_pattern, generate_melody, music_theory, transform_notes)

from .tools.notes import (  # noqa: F401
    _active_stops, create_song_sketch, play_notes, record_notes_to_track, stop_notes)

from .tools.listening import (  # noqa: F401
    DEFAULT_ANALYSES, _bars_from_seconds, _finish_analysis, _last_listen, analyze_audio_file, compare_to_reference,
    list_audio_inputs, listen, listen_to_cubase, listen_to_meters)

from .tools.render import (  # noqa: F401
    find_speech_segments, render_range)

from .tools.voice import (  # noqa: F401
    _insert_slots_with_plugins, _render_for_analysis, _slice, _voice_report, compare_chain, level_voice,
    master_check, voice_report)

from .tools.markers import (  # noqa: F401
    DEFAULT_KINDS, SEVERITY, mark_report_events, plan_markers)
from .tools.editing import (  # noqa: F401
    OPERATIONS, edit_range, fix_spot, plan_pause_cuts, shorten_pauses)
from .tools.episode import export_episode  # noqa: F401
from .tools.journal import edit_journal  # noqa: F401


from .tools.snapshots import (  # noqa: F401
    _diff_params, _find_snapshot, _match_chain, _read_chain, _snapshot_dir, list_plugin_snapshots, plugin_snapshot,
    plugin_snapshot_diff, plugin_snapshot_restore)

from .tools.transcription import (  # noqa: F401
    transcribe_audio, transcribe_polyphonic)

from .tools.genres import (  # noqa: F401
    check_mix_against_genre, list_genre_profiles, transcribe_drums)

from .tools.mixing import (  # noqa: F401
    _nudge_fader, _output_bus_prefix, _source_audio, analyze_song_structure, auto_mix_pass, fix_resonances,
    gain_stage_tracks, match_loudness, show_spectrogram)

from .tools.plugins import (  # noqa: F401
    _load_into, _plugin_slots, _plugin_slots_raw, _rank_plugins, create_instrument_track, insert_viewer,
    list_available_plugins,
    list_plugin_slots, load_effect, load_instrument, load_plugin, remove_plugin, search_plugins,
    set_plugin_parameter)

from .tools.automation import (  # noqa: F401
    _automation_target, _calib, _calibrate, _db_to_norm, clear_automation, set_automation_mode, write_automation)

from .tools.producer import (  # noqa: F401
    DEFAULT_INSTRUMENTS, GENRE_PRESETS, produce_song)

from .tools.resources import (  # noqa: F401
    mix_check, produce_track, resource_commands, resource_drum_map, transcribe_reference)



def main() -> None:
    configure_logging()
    mcp.run()


if __name__ == "__main__":
    main()
