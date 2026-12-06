# NeoCP: coverage of the MIDI Remote API and DirectAccess

Checked against the official API description that ships with Cubase 16.0.5: `midiremote_api_v1.d.ts` in `Documents\Steinberg\Cubase\MIDI Remote\Driver Scripts\.api\v1`. On the NeoCP side, the `NeoCP_Bridge.js` script and the fork's tools were checked (December 2026, 114 tools).

How to read the tables:
- **Status.** ✓ done, ◐ partly, ✗ not done.
- **MCP tool.** Exact name of the NeoCP tool Claude calls, comma-separated when there are several. "—" means there is no dedicated tool.
- **Note.** A plain-language explanation where one is needed.

## 1. Transport

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| mStart, mStop | Start and stop | ✓ | `transport` | |
| mRecord | Record | ✓ | `transport` | |
| mRewind, mForward | Rewind and fast forward | ✓ | `transport` | |
| mCycleActive | Cycle mode | ✓ | `set_cycle` | |
| mMetronomeActive | Metronome on/off | ✓ | `set_metronome` | |
| mMetronomeClickLevel | Click level | ✓ | `set_metronome` | |
| mTimeDisplay (primary and secondary format) | Cursor and locator positions | ✓ | `get_transport_state` | |
| mTransportLocator, mCycleLocatorLeft/Right | Set the cursor and locators | ✓ | `set_position`, `set_loop_range` | |
| setTempoBPM, mOnChangeTempoBPM | Tempo | ✓ | `set_tempo` | |

## 2. Mixer channels

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| includeAudio / Instrument / Sampler / MIDI / FX / Group / VCA Channels | Which tracks NeoCP sees | ✓ | `list_tracks`, `mixer_overview` | All types are visible, groups, FX and VCA included |
| includeInput / OutputChannels | Input and output busses | ✓ | `get_meters` | |
| includeWindowZoneMain / Left / Right | Channels by MixConsole window zone | ✗ | — | |
| setFollowVisibility | Only visible channels | ✗ | — | |
| mPrevBank, mNextBank, mShiftLeft/Right, mResetBank | Page through tracks when there are more than 32 | ✓ | `bank` | |
| mPrevTrack, mNextTrack | Select the neighbouring track | ✓ | `select_track` | |
| mVolume | Volume | ✓ | `set_track_volume` | |
| mPan | Pan | ✓ | `set_track_pan` | |
| mMute, mSolo | Mute and solo | ✓ | `set_track_state` | |
| mRecordEnable, mMonitorEnable | Record arm, monitoring | ✓ | `set_track_state` | |
| mAutomationRead, mAutomationWrite | Automation read and write | ✓ | `set_track_state`, `set_automation_mode`, `write_automation` | |
| mEditorOpen, mInstrumentOpen | Open the channel or instrument window | ✓ | `set_track_state` | |
| mSelected | Track selection | ✓ | `select_track` | |
| mVUMeter, mVUMeterPeak, mVUMeterClip | Level meter, peak, clip | ✓ | `get_meters`, `listen_to_meters` | |
| mVUMeterMax | Held maximum | ✓ | `channel_meters`, `get_meters` | |
| getVUChannelMeterByChannelIndex, getVUMeterMaxByChannelIndex | Meter and maximum of each speaker channel of a track (L, R, ...) | ✓ | `channel_meters` | |
| mSends (On, Level, PrePost) | Sends | ✓ | `set_send` | |
| mCueSends (On, Level, Pan, PrePost) | Control Room cue sends | ✓ | `set_cue_send` | Selected track only, 4 sends. Values arrive only when Control Room has cue channels |

## 3. Processing on the selected track

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| mPreFilter | Pre: gain, phase, high/low cut | ✓ | `set_pre_filter` | |
| mChannelEQ (4 bands) | Built-in channel EQ | ✓ | `set_eq_band` | |
| Insert viewer: On, Bypass, Edit, Automation | Insert slots 1–16 | ✓ | `set_insert_state`, `list_plugin_slots` | |
| Insert viewer: parameter bank | Parameters of an insert plug-in | ✓ | `insert_viewer`, `set_plugin_parameter`, `plugin_snapshot` | The bank is bound for the plug-in in focus; other slots' parameters go through DirectAccess |
| includeEmptySlotsOnly, excludeEmptySlots, followPluginWindowInFocus | Filters: empty slots only, no empty slots, plug-in in focus | ✓ | `insert_viewer` | Checked live: walks the loaded slots and finds the first free one |
| mOnChangePluginIdentity | Which plug-in is in a slot | ✓ | `list_plugin_slots` | |
| mStripEffects | Channel Strip modules (Gate, Compressor, Tools, Saturator, Limiter) | ✓ | `set_strip_module` | |
| mStripEffects: parameter bank | Strip module parameters | ◐ | `set_object_parameter` | Through DirectAccess |
| mInstrumentPluginSlot | Instrument slot and 16 of its parameters | ✓ | `instrument_parameter_bank`, `set_instrument_parameter` | |
| mQuickControls | Track quick controls | ✓ | `set_quick_control` | |
| mFocusedQuickControls | Quick controls of the focused window | ✓ | `set_quick_control` | With `focused=True` |
| mMouseCursor | Parameter under the mouse pointer | ◐ | `set_control` | Bound, but there is no dedicated tool |

## 4. Control Room (Cubase Pro / Nuendo)

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| Main channel: Level, Mute, Dim, Click, Reference level | Main monitor output | ✓ | `control_room` | |
| Main channel: insert bypass, Listen | Rest of the main channel | ✓ | `control_room` | |
| Main channel: source selection, Listen level, click pan | Source of the main output and the rest | ✓ | `control_room_source`, `control_room` | |
| mTalkbackActiveValue | Talkback on/off | ✓ | `control_room` | |
| General: Alert dim, dim levels, reference level, downmix | General Control Room settings | ✓ | `control_room` | Checked live (Main Dim −30, Talkback Dim −40, Ref. −20) |
| getPhonesChannelByIndex | Phones: level, mute, source, click, listen, dim | ✓ | `control_room_channel` | kind=phones, up to 4 channels |
| getCueChannelByIndex | Cue mixes: level, source, talkback, click | ✓ | `control_room_channel` | kind=cue, up to 4 channels |
| Monitor, External input, Talkback by index | Speaker sets, external inputs, talkback | ✓ | `control_room_channel` | kind=monitor, extin, talkback. Channels not set up in Control Room report no values |
| Monitor and external input selection | Switch speaker sets and sources | ✓ | `control_room_source` | |

## 5. Commands

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| makeCommandBinding | Any command from Key Commands (about 1250) | ✓ | `execute_command`, `search_commands` | |
| A command missing from the catalogue | Add a new command | ✓ | `bind_new_command` | |
| makeActionBinding | Page through tracks, banks, parameters, insert slots | ✓ | `bank`, `select_track`, `instrument_parameter_bank`, `insert_viewer` | |
| HostDefaults | Application name, number of slots | ✓ | `connection_status` | |

## 6. DirectAccess (Cubase 13.0.50+)

| API feature | What it does | Status | MCP tool | Note |
|---|---|---|---|---|
| Walking the object tree | Find any mixer object | ✓ | `explore_host_objects`, `find_host_objects` | |
| Object information (name, type, colour, ID) | What the object is | ✓ | `explore_host_objects` | |
| Mixer channels (visibility, index, zone) | Checking the track list | ✓ | `list_tracks`, `remove_tracks` | |
| Parameter list of an object | Every parameter of a plug-in or channel | ✓ | `get_object_parameters`, `plugin_snapshot` | |
| Reading values (number, text, units) | Current value | ✓ | `get_object_parameters`, `get_track_routing` | |
| Writing values (number or text) | Change a parameter | ✓ | `set_object_parameter`, `set_plugin_parameter`, `plugin_snapshot_restore` | |
| Default values | Initial value of a parameter | ◐ | `get_object_parameters` | Shown, but there is no one-call reset to it |
| Parameter type and automatability | Whether it can be automated | ◐ | `get_object_parameters` | Shown in the reply |
| Conversion to plain units | E.g. normalized value to dB | ◐ | `set_object_parameter` | Writing in plain units works, reading does not |
| Parameter edit lock | Protect a parameter from changes | ✓ | `parameter_edit_lock` | Checked live: locked, read back, unlocked |
| Change events | Learn about changes at once | ✓ | `host_object_changes` | |
| "Object will be removed" event | Learn about removals | ✓ | `host_object_changes` | Bound; not tested live, to avoid deleting anything |
| Catalogue of installed plug-ins | List and search plug-ins | ✓ | `list_available_plugins`, `search_plugins` | |
| Loading a plug-in into a slot (Cubase 15+) | Insert a plug-in | ✓ | `load_plugin`, `load_effect`, `load_instrument`, `create_instrument_track` | |
| Removing a plug-in from a slot | Remove a plug-in | ✓ | `remove_plugin` | |
| Writing routing (input, output, sends) | Change the bus | ✗ | `get_track_routing` | Read only: Cubase sets *No Bus* on any write |

## 7. Not in the API at all

| What | Workaround | MCP tool | Note |
|---|---|---|---|
| Events and parts on tracks | ◐ | `voice_report`, `find_speech_segments`, `edit_range`, `shorten_pauses`, `fix_spot`, `edit_journal` | Events cannot be read; NeoCP keeps a journal of its own edits. Analysis works on the audio files on disk, editing with range commands on one track |
| Markers as objects | ◐ | `mark_report_events`, `execute_command`, `transport` | Markers are placed at given times and can be navigated, but cannot be read or named |
| Export without a dialog | ◐ | `render_range`, `export_episode`, `master_check` | Through Render in Place; the file is then written by NeoCP (WAV/FLAC/MP3, tags, chapters) |
| Renaming tracks, track colours | ✗ | — | |
| Inserting MIDI notes | ◐ | `record_notes_to_track` | Notes are recorded in real time |
| Importing audio | ✗ | — | Only through Cubase's dialog |
| Reloading the NeoCP script in Cubase | ✓ | `reload_bridge_script` | Presses the button in Settings |

## Summary

Almost everything the MIDI Remote API and DirectAccess offer is covered: transport, mixer, processing of the selected track, the whole Control Room, per-channel meters, insert slot filters, parameter edit lock and object tree events.

Still open:
1. Resetting a parameter to its default in one call, and reading values in plain units.
2. A dedicated tool for the parameter under the mouse (today through `set_control`).
3. Channels by MixConsole window zone and the "visible only" mode.

What the API does not offer at all: writing routing, reading events and markers, renaming tracks and setting their colours, importing audio without a dialog.
