# NeoCP — AI co-producer for Cubase

> 📘 **Full setup guide** (Cubase, MIDI ports, updating, Render in Place for voice work, note recording, listening via BlackHole, VoiceMeeter or loopback): [docs/SETUP_CUBASE.md](docs/SETUP_CUBASE.md)
>
> 🗺️ **API coverage**: what the MIDI Remote API and DirectAccess offer, and which NeoCP tool covers each part: [docs/COVERAGE.md](docs/COVERAGE.md)

An **MCP (Model Context Protocol)** server for **Steinberg Cubase / Nuendo 13+** that lets Claude (or any MCP client) **see and control the project in real time**: transport, tempo, locators, the full mixer, channel strip, inserts and plug-in parameters, more than 1400 Cubase commands, music generation and writing notes to tracks.

The project grew out of an analysis of existing servers: [hedidjs/cubase-mcp](https://github.com/hedidjs/cubase-mcp), which only sends one-way MIDI CC through a *Generic Remote*, and [ahujasid/ableton-mcp](https://github.com/ahujasid/ableton-mcp), the reference. The goal was to redesign the Cubase one until it matched or beat the Ableton one.

> This is a fork of [neox69/NeoCP](https://github.com/neox69/NeoCP). What the fork adds is listed in [Fork additions](#fork-additions) at the end.

## Why it is different (and better)

| | hedidjs/cubase-mcp | ableton-mcp | **neocp (this one)** |
|---|---|---|---|
| Communication | One-way MIDI CC | Bidirectional TCP socket | **Bidirectional SysEx JSON-RPC + 14-bit NRPN** |
| Reads DAW state | ✗ | ✓ | **✓, with a live event-driven mirror** |
| Setup in the DAW | Map every CC by hand in Generic Remote | Remote Script | **A single MIDI Remote script, detected automatically** |
| Tracks | 8 fixed, unnamed | ✓ | **Banks of 32, with names and colours, pageable** |
| Volume / pan / mute / solo / arm / monitor | partial, no feedback | ✓ | **✓, in real dB, checked against the value Cubase displays** |
| Sends, EQ, pre-filter, strip modules | ✗ | partial | **✓** |
| Plug-ins: what is loaded | ✗ | ✓ | **✓ (name and vendor in every slot)** |
| Plug-in parameters | ✗ | ✓ | **✓ (DirectAccess: any parameter, by name)** |
| Loading plug-ins | ✗ | ✓ (browser) | **✓ (Cubase 15, plug-in manager)** |
| Menu commands | 5 | ~10 | **1454 commands with search** |
| Tempo / position / locators / cycle | ✗ | ✓ | **✓** |
| Writing notes | .mid export only | ✓ | **✓ recorded live, in sync, faster than real time and quantized** |
| Music generation | basic | ✗ | **Chords, Roman numerals, voice leading, 15 drum styles, basslines, arpeggios, melodies and full songs** |
| VU meters (per speaker channel, held maximum), full Control Room (main, phones, cue, monitors, external inputs, talkback, source selection, cue sends) | ✗ | ✗ | **✓** |
| Focused plug-in and its parameters, parameter edit lock, object change events | ✗ | ✗ | **✓** |
| **Listening to the audio** | ✗ | ✗ | **✓ LUFS, true peak, spectrum, resonances, key, chords, tempo, stereo and mix advice** |
| **Spoken-voice report** (sibilance, plosives, breaths, clicks, noise, loudness, with time codes) | ✗ | ✗ | **✓ `voice_report`, problems placed as markers in the project** |
| Podcast delivery check (LUFS, true peak, noise) | ✗ | ✗ | **✓ `master_check`** |
| Before/after of a plug-in chain | ✗ | ✗ | **✓ `compare_chain`** |
| Plug-in snapshots and rollback | ✗ | ✗ | **✓ every parameter of every plug-in on a track** |
| Editing a time range of one track (split, delete time, crop...) | ✗ | ✗ | **✓ `edit_range` with crossfaded joins; long pauses shortened from a voice report; spot fixes with `fix_spot`** |
| Episode export (WAV/FLAC/MP3, mono/stereo, loudness, tags, chapters) | ✗ | ✗ | **✓ `export_episode`** |
| Humming → notes on a track | ✗ | ✗ | **✓** |
| **Drums to MIDI** (kick, snare, hi-hat) | ✗ | ✗ | **✓ with grid and swing, recorded onto your drum track** |
| Mix profiles by genre | ✗ | ✗ | **✓ 15 genres** |
| Producing a song end to end | ✗ | ✗ | **✓ `produce_song`** |
| Self-test of your installation | ✗ | ✗ | **✓ `run_selftest`** |
| **Polyphonic transcription** (audio → MIDI chords, bass and melody) | ✗ | ✗ | **✓ with chord names, recorded onto your tracks** |
| Seeing the sound (spectrogram) | ✗ | ✗ | **✓ image with a bar grid** |
| Song structure | ✗ | ✗ | **✓ intro/verse/chorus/bridge, with markers in the project** |
| Closed-loop mixing | ✗ | ✗ | **✓ listen → adjust faders/EQ → listen again** |
| Automation (curves, fades, LFO, sidechain, trance gate) | ✗ | ✗ | **✓ volume, pan, sends, quick controls, any plug-in parameter** |
| Loading an instrument or effect by name | ✗ | ✓ | **✓ "add a Retrologue", "add a reverb" (Cubase 15)** |
| MCP tools | 13 | ~20 | **114, plus resources and prompts** |
| Tests | ✗ | partial | **End to end: the real script runs inside a Cubase simulator** |

## Architecture

```
Claude ──MCP(stdio)──> neocp (Python)
                          │  "NeoCP to Cubase"   SysEx requests + NRPN writes
                          │  "NeoCP from Cubase" SysEx replies + state events
                          │  "NeoCP Notes"       notes to play or record on tracks
                          ▼
              Cubase ── MIDI Remote script "NeoCP - Bridge" (JS, MIDI Remote API v1.1–1.3)
```

* The MIDI Remote script ([`neocp/midi_remote/NeoCP/Bridge/NeoCP_Bridge.js`](neocp/midi_remote/NeoCP/Bridge/NeoCP_Bridge.js)) creates about 3600 virtual controls. Each is bound to a Cubase value (volume, send, EQ, parameter, command...) and also to a 14-bit NRPN. The server moves them the way a hardware controller would, which is the most reliable way to write. When a value changes in Cubase, the script sends it back over SysEx together with its display text (for example, `-6.02 dB`).
* Requests (tempo, locators, bank actions and **DirectAccess**) travel as JSON in 7-bit chunked SysEx. The script handles them in `mOnIdle`, where the API guarantees the context (`activeMapping`).
* **DirectAccess** (API 1.2+, Cubase 13.0.50+) walks Cubase's internal object tree, reads and writes any plug-in parameter, and in Cubase 15 (API 1.3) loads plug-ins into slots.

### Python package layout

Imports only go downwards:

| Layer | Modules | What it does |
|---|---|---|
| Entry point | `neocp/server.py` | Imports every tool module (registering the tools) and re-exports their names; `main()` runs the MCP server. |
| Tools | `neocp/tools/*.py` | The MCP tools, one module per area: `session`, `transport`, `mixer`, `tracks`, `commands`, `strip`, `plugins`, `host_objects`, `routing`, `controls`, `render`, `voice`, `snapshots`, `listening`, `mixing`, `automation`, `notes`, `compose`, `transcription`, `genres`, `producer`, `resources`. Shared helpers (track resolution, selection, export folder) are in `tools/common.py`. |
| Clients | `neocp/clients/*.py` | Thin clients over the bridge: `mixer` (values of the control mirror), `directaccess` (the `DirectAccess` class for the `da_*` operations, channels, selection, parameter pages), `transport` (positions, locators), `commands` (key-command catalogue, checked execution). |
| App | `neocp/app.py` | The MCP server object, the `@tool` decorator (error handling, one Cubase operation at a time) and the shared bridge. |
| Bridge | `neocp/bridge.py`, `protocol.py`, `link.py` | The MIDI Remote client: SysEx JSON-RPC, NRPN writes and the mirror of the script's controls over the MIDI ports. |
| Models | `neocp/models.py` | Shapes of the data the clients return (channels, plug-in slots, parameters, snapshots). |
| Analysis | `audio.py`, `voice.py`, `music.py`, `transcribe.py`, `genres.py`, ... | Pure functions over audio files and notes; they never talk to Cubase. |

`tests/test_architecture.py` guards this: the name, description and parameters of every tool are compared with `tests/data/tool_contract.json` (update it on purpose when a tool changes), and the direction of imports is checked.

## Installation

### This fork (recommended)

```bash
uv tool install --python 3.12 "neocp @ git+https://github.com/igor-muse/NeoCP@main"
neocp-install
```

To update later without breaking a running server (on Windows `uv tool install --force` fails while `neocp.exe` is in use and leaves the environment broken):

```bash
uv pip install --reinstall-package neocp --python "%APPDATA%\uv\tools\neocp\Scripts\python.exe" "neocp @ git+https://github.com/igor-muse/NeoCP@main"
```

Then ask Claude for `reload_bridge_script` (copies the new MIDI Remote script into Cubase and reloads it) and restart Claude so new tools load. Details: [docs/SETUP_CUBASE.md](docs/SETUP_CUBASE.md#updating).

### Double-click installer (upstream)

The installers in the upstream Releases install the original NeoCP, without this fork's additions. They are handy for a first setup (uv, loopMIDI, Claude configuration); afterwards switch to the fork with the commands above.

1. Download the ZIP for your system from **[Releases](https://github.com/neox69/NeoCP/releases/latest)**:
   * `NeoCP-x.y.z-macOS.zip`: unzip it and double-click **Install NeoCP (macOS).command**. If macOS blocks it, right-click → Open.
   * `NeoCP-x.y.z-Windows.zip`: unzip it and double-click **Install NeoCP (Windows).bat**.
2. The installer does everything, without admin rights or a pre-installed Python:
   * installs [uv](https://docs.astral.sh/uv/) and its own Python 3.12;
   * installs NeoCP;
   * copies the script into Cubase and Nuendo;
   * configures **Claude Desktop** and **Claude Code**;
   * on Windows, offers to install loopMIDI;
   * if you already have BlackHole, VoiceMeeter or VB-Cable, sets up listening.
3. Restart Claude Desktop and Cubase. On Windows, also create the 3 ports in loopMIDI.

To diagnose the installation:

```bash
neocp-install --check
```

To uninstall:

```bash
neocp-install --uninstall
```

Detailed guide: **[docs/SETUP_CUBASE.md](docs/SETUP_CUBASE.md)**.

### Manual option

```bash
uv tool install --python 3.12 neocp-1.0.0-py3-none-any.whl
```

You can also install with pip:

```bash
pip install git+https://github.com/igor-muse/NeoCP.git
```

Then run the installer for the script and the Claude configuration:

```bash
neocp-install
```

> If you install with pip and `python-rtmidi` fails, use Python 3.10–3.12 or `uv`. On Linux, install `libasound2-dev` and `libjack-dev` first.

### MIDI ports

* **macOS / Linux**: nothing to do. The server creates the virtual ports `NeoCP to Cubase`, `NeoCP from Cubase` and `NeoCP Notes`. If you prefer them to always exist, create three IAC buses with those names (Audio MIDI Setup → MIDI Studio → IAC Driver).
* **Windows**: create those three ports with [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html), with the same names.

### MIDI Remote script (if you don't use the installer)

```bash
neocp-install
```

If you use Nuendo:

```bash
neocp-install --app Nuendo
```

The script is copied to `Documents/Steinberg/Cubase/MIDI Remote/Driver Scripts/Local/NeoCP/Bridge/`. In Cubase, open the **MIDI Remote** tab in the lower zone and press **Reload Scripts**, or restart Cubase. With the ports in place, the **NeoCP – Bridge** controller is detected automatically. If it does not appear, add it by hand with **+** in the same tab: input `NeoCP to Cubase`, output `NeoCP from Cubase`.

> Cubase automatically removes the ports used by a MIDI Remote from "All MIDI Inputs". `NeoCP Notes` is the port that reaches the tracks.

### MCP client (`neocp-install` does this automatically)

**Claude Desktop** (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "neocp": { "command": "neocp" }
  }
}
```

**Claude Code**:

```bash
claude mcp add neocp -- neocp
```

Then ask Claude: *"what's in my Cubase project?"*

## Tools (114)

**Connection and session**: `connection_status`, `reconnect`, `reload_bridge_script` (fork), `get_session_info`, `review_project` (instant review: forgotten solos, armed tracks, faders too high or unbalanced, everything panned centre, no sends…), `list_tracks`, `get_track_info`, `get_selected_track_info`

**Transport**: `transport` (play, stop, record, go to start/end/locators/markers...), `get_transport_state`, `set_tempo`, `set_position`, `set_loop_range`, `set_cycle`, `set_metronome`

**Mixer**: `select_track`, `set_track_volume` (dB), `set_track_pan`, `set_track_state` (mute, solo, arm, monitor, automation read/write, open editor or instrument), `set_send`, `mixer_overview`, `get_meters`, `channel_meters` (fork), `bank`, `control_room`, `control_room_channel` (fork: phones, cue, monitor, external input and talkback channels), `control_room_source` (fork), `set_cue_send` (fork), `get_track_routing` (fork)

**Tracks and editing**: `create_track` (audio, mono, instrument, MIDI, sampler, FX, group, folder, marker, chord, arranger, tempo, VCA...), `track_operation` (duplicate, delete, fold, freeze, colour...), `project_action` (undo, save, copy, paste, split at cursor, glue, quantize, legato, insert marker, export mixdown, render in place...), `set_quantize_grid`, `remove_tracks` (fork), `edit_range` (fork), `shorten_pauses` (fork), `fix_spot` (fork), `edit_journal` (fork), `mark_report_events` (fork)

**Commands**: `search_commands`, `list_command_categories` and `execute_command`, which gives access to all 1454 Cubase commands

**Channel strip**: `set_eq_band`, `set_pre_filter`, `set_strip_module`, `set_insert_state`, `set_quick_control`, `set_instrument_parameter`, `instrument_parameter_bank`

**Plug-ins and internal objects (DirectAccess)**: `explore_host_objects`, `find_host_objects`, `get_object_parameters`, `set_object_parameter`, `set_plugin_parameter` (by name: *"set the Compressor's Threshold to -18 dB"*), `list_available_plugins`, `load_plugin`, `remove_plugin`, `probe_parameter_values` (fork), `insert_viewer` (fork), `parameter_edit_lock` (fork), `host_object_changes` (fork)

**Music**: `music_theory`, `generate_chord_progression`, `generate_drum_pattern`, `generate_bassline`, `generate_arpeggio`, `generate_melody`, `transform_notes`, `export_midi_file`, `play_notes`, `stop_notes`, `record_notes_to_track`, `create_song_sketch`

**Listening**: `listen_to_cubase`, `listen_to_meters`, `listen`, `list_audio_inputs`, `analyze_audio_file`, `compare_to_reference`, `transcribe_audio`, `find_speech_segments` (fork), `render_range` (fork)

**Spoken voice and podcasts** (fork): `voice_report`, `compare_chain`, `level_voice`, `master_check`, `export_episode`, `plugin_snapshot`, `list_plugin_snapshots`, `plugin_snapshot_diff`, `plugin_snapshot_restore`

**Seeing and closed-loop mixing**: `show_spectrogram` (returns an image), `analyze_song_structure` (can insert markers), `gain_stage_tracks`, `fix_resonances` (finds a resonance, cuts it with the EQ and listens again), `match_loudness` (brings the master to -14 LUFS or another target) and `auto_mix_pass` (runs the full cycle and reports before and after)

**Automation**: `write_automation` (ramps, fade in/out, LFO, sidechain-style *duck*, *swell*, step *trance gate* or per-bar points, on volume, pan, mute, sends, quick controls, instrument parameters or any plug-in parameter), `clear_automation`, `set_automation_mode`

**Instruments and effects by name** (Cubase 15+): `load_instrument`, `load_effect`, `create_instrument_track`, `search_plugins`, `list_plugin_slots`

**Polyphonic transcription**: `transcribe_polyphonic` turns audio with chords, bass and melody at the same time into MIDI. It separates the parts, names the chords per bar, exports a `.mid` per part and can record them straight onto your tracks.

**Production and reference**: `produce_song` (genre tempo → tracks and instruments → drums, bass, chords and melody recorded → loop → listen and check against the genre), `transcribe_drums`, `check_mix_against_genre`, `list_genre_profiles`. `transform_notes` adds Cubase 16-style *strum* and *stretch*.

**Diagnostics and Cubase 16**: `run_selftest` checks every feature in your Cubase and undoes the changes it makes. `bind_new_command` adds any new command (Cubase 16 or later) without waiting for a release.

**Advanced**: `list_controls` and `set_control`, which give direct access to any bridge control

Resources: `neocp://commands` and `neocp://drum-map`. Prompt: `produce_track`.

## Polyphonic transcription

Examples of what you can ask Claude:
* *"Get the chords and bass out of this audio and record them on the Keys and Bass tracks"*.
* *"Listen to bars 1-8 of the piano and turn it into MIDI"*.

How it works, all in numpy with no heavy models:
1. Builds a semitone-scale spectrogram.
2. Applies NMF with harmonic templates of the piano keys.
3. Detects onsets with high time resolution, so notes start where they sound and repeated notes are separated.
4. Removes false harmonics (phantom octaves and fifths) and spectral leakage in the low end.

Accuracy on test signals:
* **Chords with bass**: 100 %.
* **Pad + melody + percussion**: ~87 % precision and ~90 % recall.

It works best on clean material: piano, guitar, pads or synths. With loud drums or dense mixes it is less accurate; in those cases use `threshold` and check the result.

## Automation

`write_automation` works like an engineer riding the fader. It puts Cubase in *Auto-Latch*, arms automation writing on the track and plays from a little before the given bar. While it plays, it sends the curve at 40 values per second, closes the write with *Punch Out* and leaves the track in *Read* mode so you can hear the result. Before recording, `dry_run=True` shows a preview of the curve without touching anything.

Some examples of what you can ask Claude:
* *"Fade in the pad over 8 bars from bar 1"*: `target="volume"`, `shape="fade_in"`.
* *"Sidechain-style pumping on the bass, every quarter note, 12 dB"*: `shape="duck"`, `depth=12`, `rate_beats=1`.
* *"Open the synth filter from bar 17 to 25"*: `target="plugin:Retrologue/Cutoff"`, `shape="ramp"`, `start=0.1`, `end=0.9`.
* *"Pan that sweeps side to side every 2 bars"*: `target="pan"`, `shape="lfo"`, `rate_beats=8`.

To convert dB to fader position, NeoCP calibrates the fader curve once per session, in a few seconds.

## Claude can listen to Cubase

There are three ways, from least to most setup:

1. **`listen_to_meters`**: needs no setup. It plays and samples the VU meters of every track, and says which one dominates, which one clips and which one is silent.
2. **`listen_to_cubase`**: listens to the real audio. It places the cursor, plays N bars (or `start_s`/`seconds` in project seconds; `fix_resonances` and `match_loudness` take them too), records Cubase's output and analyses it:
   * integrated loudness (LUFS, BS.1770 with gating), short-term, loudness range (LRA) and true peak (dBTP);
   * dynamics (crest factor, RMS, clipping, DC offset), stereo image (correlation, width, mono compatibility);
   * spectral balance by band, tilt, resonances with their musical note;
   * tempo, **key**, **chords with bar numbers**;
   * concrete **mix advice** (for example, "resonance at 312 Hz: narrow cut").

   With `solo_track` it listens to a single track. The audio is saved as WAV, and `compare_to_reference` compares it with a reference track.
3. **`transcribe_audio`**: listens to the microphone, or a file, and turns a hummed, sung or played melody into notes. If you ask, it records them onto a track (`record_to_track`).

**How to get Cubase's audio to the server (only for option 2):**
* **macOS**: install [BlackHole 2ch](https://existential.audio/blackhole/). In Cubase, under *Studio → Audio Connections → Outputs*, create an output bus to BlackHole and send the Stereo Out to it; you can also create a multi-output device (speakers + BlackHole) in Audio MIDI Setup.
* **Windows**: install [VB-Audio Virtual Cable](https://vb-audio.com/Cable/) and create an output bus in Cubase to "CABLE Input". The server listens to "CABLE Output".
* The server detects loopback devices automatically. To pin a specific one, use `NEOCP_LISTEN_DEVICE=<name>`.

The analysis is pure numpy and is verified against reference signals. A 1 kHz sine at 0 dBFS in stereo gives 0.0 LUFS (the value from the standard), and the C–Am–F–G progression is recognised as C major with its four chords.

## How notes are written into Cubase

The MIDI Remote API does **not** allow inserting MIDI events into parts; this is a Steinberg limitation. `record_notes_to_track` solves it the way a musician would:

1. selects the track and arms it for recording;
2. places the cursor with pre-roll;
3. optionally raises the tempo (`speed=2` records at double speed and musical positions don't change) and starts recording;
4. plays the notes through `NeoCP Notes` with high-precision timing;
5. stops, restores tempo and arming, and quantizes if asked (`quantize_after=True`).

Requirements: **precount off** and the track input set to *All MIDI Inputs* or `NeoCP Notes`. As an alternative, `export_midi_file` writes a multi-track `.mid` to `~/Documents/NeoCP` that you can drag into the project.

## Environment variables

| Variable | Default | Use |
|---|---|---|
| `NEOCP_WRITE_MODE` | `nrpn` | `sysex` makes the script call `setProcessValue` instead of using NRPN |
| `NEOCP_PORT_TO_CUBASE` / `_FROM_CUBASE` / `_NOTES` | names above | port names |
| `NEOCP_RECORD_LATENCY_MS` | `0` | compensates latency when recording notes |
| `NEOCP_EXPORT_DIR` | `~/Documents/NeoCP` | folder where `.mid` files and renders are exported |
| `NEOCP_PROJECT_DIR` | from Cubase's `Defaults.xml` | project folder used by `render_range` and `find_speech_segments` (fork) |
| `NEOCP_LISTEN_DEVICE` | auto (looks for a loopback) | audio device used to listen to Cubase |
| `NEOCP_LISTEN_LATENCY_MS` | `300` | Largest delay from Cubase's transport to the sound reaching that device (output + loopback latency); `listen_to_cubase` keeps this much off the start of a measured section, so set it at least as high as the real delay (measured: Cubase → Voicemeeter Virtual ASIO → B1 at 48 kHz, 152–207 ms) |
| `NEOCP_LOG` | `INFO` | log level (`DEBUG` to diagnose) |

## Cubase 16

NeoCP works with **Cubase 16** (released 4 November 2026). Cubase 16 still uses MIDI Remote API 1.3, so everything from Cubase 15 is still available. In addition:
* **16 sends per channel in Pro**: the script detects how many the host has and mirrors all of them (`set_send` from 0 to 15).
* **New Cubase 16 commands**, such as 6-stem separation, Strum, Stretch Selection or Instrument Stacks. First look up the exact name in *Edit → Key Commands*. Then ask Claude for `bind_new_command("<category>", "<command>")`, or from the terminal:

  ```bash
  neocp-install --add-command "<Category>/<Command>"
  ```

  Finally, ask Claude for `reload_bridge_script` (or press *Reload Scripts* in Cubase).
* `transform_notes` includes `strum_beats` and `stretch_factor` to generate notes with the same effect before recording them.

## Compatibility

* **Cubase / Nuendo 12** (API 1.0): mixer, transport and commands. There are no idle callbacks; a fallback mode is used.
* **13.0+** (API 1.1): everything except DirectAccess.
* **13.0.50+** (API 1.2): DirectAccess (object tree and plug-in parameters).
* **15.0.20+** (API 1.3): plug-in loading, parameter types and `canPerform` on commands.

## Development

```bash
pip install -e ".[dev]"
```

Regenerate the JS with the command catalogue:

```bash
python scripts/build_midi_remote.py
```

Run the tests, which need Node.js (the full suite takes about 2 minutes):

```bash
pytest
```

`tests/mock_cubase/harness.js` simulates the MIDI Remote API and runs **the real script**, so the tests cover the whole chain: Python → SysEx/NRPN → script → "Cubase" → events → Python. The simulator is not Cubase: final behaviour has to be validated in a real Cubase. If something fails, the log shows up in the MIDI Remote script console (Script Console).

## Known limitations (of the Cubase API)

* Tracks cannot be renamed and notes cannot be written directly; notes are recorded, as explained above.
* Some commands open dialogs (for example, Add Instrument Track or Import MIDI).
* The API does not expose markers or project events. Markers can be inserted at the cursor (`mark_report_events`) and navigated with commands such as `Locate Next Marker`, but not read or named.
* Track routing (input/output bus, send destination) can be read but not set; see [Fork additions](#fork-additions).
* Events (clips) are not visible to the API: their position, mute state or clip gain cannot be read, and key commands that act on selected events cannot be verified.

The full map of what the API offers and what NeoCP covers is in [docs/COVERAGE.md](docs/COVERAGE.md).

## Publishing a release (maintainers)

Bump `__version__` in `neocp/__init__.py` and in `pyproject.toml`. Create the version tag:

```bash
git tag v1.0.1
```

Push it to GitHub:

```bash
git push origin v1.0.1
```

The `.github/workflows/release.yml` workflow runs the tests, builds the wheel and publishes the release with the macOS and Windows ZIPs, the `.midiremote` and the `.js` script. To build the packages locally:

```bash
python -m build
```

```bash
python scripts/make_release.py
```

## Fork additions

Changes made in this fork ([igor-muse/neocp](https://github.com/igor-muse/neocp)) on top of upstream v1.3.4, tested on Cubase Pro 16.0.5 (Windows).

| Feature | Tool | Status |
|---|---|---|
| Plug-in names in the slot list | `list_plugin_slots` now returns a `plugin` field for every insert slot (taken from the DirectAccess tree), the `section` it belongs to (Inserts, Strip...) and the track name as Cubase reports it. Modulator slots are hidden unless `include_modulators=True` | ✓ |
| Safe track removal | `remove_tracks`: by exact name; without `confirm` it only lists what would go. With `confirm=True` it removes one track at a time, refreshing the bank, selecting the track with the exclusive Select Track: Prev/Next commands (MIDI Remote selection and the Project window focus can differ), checking through DirectAccess that exactly that track is selected and that only it is gone afterwards. If Cubase removed anything else, it runs Edit > Undo at once and checks the restore. It stops at the first failed check | ✓ |
| Key commands fire once | Every key command (`execute_command` and the tools built on it) is sent as a SysEx request; the script presses the binding and releases it on its next idle cycle. The NRPN path wrote press and release as separate MSB/LSB messages, and Remove Selected Tracks fired twice. Repeats of the same command are spaced by at least 150 ms, so `times` works | ✓ |
| Track list stays current | Tools that take a track name compare the mirrored bank with the channels Cubase reports through DirectAccess and redo the handshake when they differ (the bank kept old names after tracks were added or removed). The script's `da_channels` returns all mixer channels with their Selected flag in one request. Bank slots left empty by removed tracks (title cleared, colour `[0,0,0,0]`) are not listed, and the `track` field of tool replies about the selected track is read through DirectAccess, since the mirrored selection title could lag by one track | ✓ |
| `create_track` checks the result | On Cubase 16.0.5 only `audio_mono` (now the default) is added directly; `audio`, `midi`, `group` and `instrument` open the Add Track dialog. Mixer track types are checked through DirectAccess, and the call stops with a clear message instead of opening more dialogs. `track_operation("remove")` goes through `remove_tracks` | ✓ |
| `execute_command` sees selection | `changes` reports `selected_tracks` and `mixer_channels` read from DirectAccess after the wait, instead of the bank mirror's selected track, which lagged | ✓ |
| `set_loop_range` | Uses the same locator routine as `render_range`: moves them in an order Cubase accepts and checks them (it sometimes needed two calls). `render_range` reports the name of the `(R)` track it added | ✓ |
| Reading track routing | `get_track_routing`: input bus, output bus, send and cue-send destinations | ✓ (read-only) |
| Parameter diagnostics | `probe_parameter_values`: writes a list of raw values or display strings to a DirectAccess parameter and reports what Cubase reads back | ✓ |
| Finding speech in long recordings | `find_speech_segments`: streams an hours-long voice file and picks representative fragments (loudest, quietest, most sibilant, with pauses) | ✓ |
| Offline render of a fragment | `render_range`: renders a time range of a track through its whole channel with Render in Place, copies the file to the NeoCP export folder, analyses it and restores locators. Only that track is rendered: *Select in Loop* covers every visible track, so the track is shown alone (*Show Only Selected Tracks*) while the range is made and rendered, then the previous visibility is restored (*Undo Visibility Change*). The rendered `<track> (R)` track is left in the project on purpose | ✓ |
| Checked commands | `track_operation` (duplicate / remove) waits for the track list to change and reports an error instead of silently doing nothing, e.g. when Cubase shows a confirmation dialog. `remove` first asks Cubase (DirectAccess) which tracks are selected and refuses unless it is exactly one | ✓ |
| Script reload without touching Cubase | `reload_bridge_script`: copies the MIDI Remote script shipped with the server into Cubase's folder, reloads MIDI Remote scripts and waits until the script reports a new boot id, then reconnects. Cubase runs the *Scripting Tools: Reload Scripts* key command only while the lower zone's MIDI Remote tab has keyboard focus, so on Windows the tool opens *Settings → External Devices → MIDI Remote Scripts* with the *MIDI Remote Manager* key command, clicks its *Reload Scripts* button (the mouse pointer jumps there for a moment and comes back; nothing is clicked if another window covers the button) and closes Settings. Elsewhere, or if that fails, the key command is tried. The script reports `boot_id` (new on every load) and `script_build` (content hash); `connection_status` shows `script_up_to_date` | ✓ |
| Feedback from key commands | `execute_command` compares what the API can see before and after (transport, locators, cursor, selected track, number of mixer channels) and returns `changes`, with a note when nothing visible changed | ✓ |
| Spoken-voice report | `voice_report`: streams a voice file (or a render of the track) and reports, with file/project time codes and bars: speech and long pauses; integrated loudness, LRA and true peak with podcast delivery checks (-16 LUFS stereo / -19 mono, <= -1 dBTP); sibilance (count, harsh ones, de-esser frequency); plosives; breaths and how loud they are against the voice; mouth/edit clicks in pauses and in speech; bumps and other noises between phrases; phrase loudness spread, jumps and spikes; loudness per minute; timbre changes (mic distance/angle); noise floor, SNR, hum, rumble, hiss and noisier minutes; room reverberation (an RT60 estimate from how fast the voice falls after phrase ends, a measurement only); clipping; DC offset; then recommendations. The full event list is saved as JSON. About a minute per hour of audio | ✓ |
| Before/after of the plug-in chain | `compare_chain`: renders a fragment with the inserts bypassed (all, or chosen slots) and active, or compares the raw recording with one render, and reports what changed (loudness, sibilance, breaths, clicks, noise, dynamics, band balance). Bypass states are restored | ✓ |
| Plug-in snapshots | `plugin_snapshot`, `list_plugin_snapshots`, `plugin_snapshot_diff`, `plugin_snapshot_restore`: save every parameter of every plug-in on a track (DirectAccess), see what changed since, and roll back (all or chosen plug-ins, with a dry run and a read-back check) | ✓ |
| Levelling a voice | `level_voice`: measures every phrase and moves each one toward the median (limited gain, small changes ignored). `method='automation'` writes volume automation in real time when `dry_run=False` (limited to `max_minutes`); `method='event_gain'` works offline: each run of phrases is split out of the event (cuts in the middle of the pauses) and its event volume changed in whole dB, joins crossfaded. `max_boost_db` limits boosts separately from cuts: a phrase that needs more is left alone (no cut) and listed in `skipped_quiet`, since very quiet phrases are often rustle or mumbling and a boost lifts the room noise with them | ✓ |
| Episode export | `export_episode`: a file or a render of the track written as WAV, FLAC or MP3 (constant bitrate), mono or stereo, brought to `target_lufs` or by `gain_db` (no limiter: the resulting true peak is reported with a warning above -1 dBTP), with title/artist/album/date/comment/genre tags and chapters (ID3 chapters in the MP3 and a `.chapters.txt` for podcast hosts) | ✓ |
| Episode delivery check | `master_check`: the podcast delivery checks and the main remaining voice problems for an exported episode file or a render of the processed track | ✓ |
| Markers from a voice report | `mark_report_events`: puts the worst events of a voice report (clipping, clicks, plosives, sibilance, spikes, jumps, breaths, bumps) on the Marker track, taking the worst of each kind in turn and keeping them apart; dry run by default. Markers get no names (Cubase names them only through a dialog), so the list of what each one marks is returned and saved next to the report. Without a Marker track Cubase asks once to add one | ✓ |
| Cue sends and Control Room channels | `set_cue_send`: on/off, level, pan and pre/post of the selected track's Control Room cue sends. `control_room_channel`: level, mute, click, talkback and source of the phones and cue channels. `control_room` also reports Listen and the main channel's insert bypass. When Control Room has no such channel, Cubase sends no values and the tools say so | ✓ |
| Rest of the Control Room | `control_room` now also covers alert dim, listen level and dim, talkback dim, reference level value, click pan, insert bypass and stepping to the next downmix preset, and lists the Control Room channels. `control_room_channel` handles monitor (speaker set), external input and talkback channels as well. `control_room_source`: main mix, external input or cue mix as the source of the main or a phones channel, and speaker set selection | ✓ |
| Meters of one track | `channel_meters`: meter, peak, clip and held maximum, plus the meter and held maximum of each speaker channel of the track. `get_meters` also returns the held maximum | ✓ |
| Filtered insert slots | `insert_viewer`: the plug-in whose window has focus with its parameter bank (paged), a walker over loaded slots only, and the first free slot; each can be switched on, bypassed or opened | ✓ |
| Parameter edit lock and change events | `parameter_edit_lock` reads or sets the DirectAccess edit lock of a parameter. `host_object_changes` lists what changed in the object tree since the last call: parameter tags, changed objects and objects about to be removed | ✓ |
| Editing a range of one track | `edit_range`: split, delete, delete time, insert silence or crop between two times (seconds or bars) on one track; joins after Delete Time get a crossfade (`fade_ms`, 20 ms by default), a deleted gap gets fades. `shorten_pauses`: cuts every pause longer than `min_pause_s` in a voice report down to `keep_s`, from the last to the first. `fix_spot`: one short place (click, bump, too loud word) is split out of the event and its event volume changed in 1 dB steps, or muted, with crossfades/fades. All are dry runs by default. In Cubase 16 a range spans every track even after *Select All on Tracks* on one track, so range commands run under a lock guard: every event of the project is locked, the target track's events are unlocked, the command runs, then all events are unlocked (events locked before end up unlocked too). If Cubase opens the Crossfade editor (a crossfade already there) it is closed and the Project window refocused, otherwise Cubase ignores the following key commands. Edits run as batches (see below): `fix_spot` and `level_voice` `event_gain` take about 0.35 s per piece (75 pieces in 28 s on Cubase 16.0.5); with `fade_mode='track'` (default) every join of the track then gets Cubase's default crossfade in one command, `fade_mode='exact'` gives each cut a `fade_ms` crossfade under the lock guard (about 1.5 s per piece) | ✓ |
| Batches of key commands | The MIDI Remote script runs a list of commands and cursor moves (`seq` request) in as few Cubase idle cycles (~0.1 s) as possible: Cubase runs several different commands of one cycle in order. A key command binding fires at most every second cycle, so the commands edits repeat (split, select, event volume, Select None...) have six bindings each. Seen on Cubase 16.0.5: a new cursor position is used only from the next cycle, and selecting a piece with the cursor exactly on a cut picks the piece before it | ✓ |
| Journal of edits | `edit_journal`: Cubase does not let scripts read events, so every edit NeoCP makes (cuts, removed time, event volume, mutes, fades) is written to `edit_journal.jsonl` in the export folder, per project. A voice report older than an edit that moved time on the track is refused by `shorten_pauses`, `mark_report_events` and `level_voice` with `source_file` (`ignore_stale=True` overrides, e.g. after Undo); `fix_spot` warns. `remove_render=True` on `export_episode`, `voice_report`, `master_check` and `level_voice` deletes the '(R)' track their render added | ✓ |
| Values set by their display (dB, Hz) | `set_track_volume` with `db`, `set_eq_band` gain/freq/Q and `set_pre_filter` gain/cuts search the value whose display shows the target. Cubase sends the display string later than the value echo (sometimes several idle cycles), and the old search read it 30 ms after the write, so it compared the target with the display of the previous step and drifted to the end of the range (pre gain 4.3 dB came out +24.1 dB, 0 dB came out -42 dB). The script now counts display callbacks per control; every search step waits for a display that came after its own write and for it to settle, a timeout is an error. The search starts at the current value (pre gain: at `0.5 + dB / 96`) and moves by secant / false-position steps of at most 0.25, instead of jumping to the middle and the ends of the range. At the end the control is read again and compared with the target; on any failure the previous value is restored and the tool returns an error | ✓ |
| Confirmed targets and writes | Before a tool writes to the selected track (`sel.*`, DirectAccess `root="selected"`) the selection is confirmed through DirectAccess. Confirmations have three states (confirmed / rejected / unavailable): the MIDI Remote selection mirror is used only when Cubase cannot list mixer channels at all, never when the list contradicts the target or is incomplete. Commands that act on every selected track (`clear_automation`, `track_operation` with `track`) first make the track the only selected one. Track names are resolved over the whole project: empty, duplicate and ambiguous partial names, and digit names that look like indices, are refused with the candidates. The bank mirror is compared with Cubase's channel order before resolving and after every bank movement, and the bank slot must be the track Cubase lists at that index. Toggles (mute, solo, record arm, monitor, automation read/write, sends, cycle) must be echoed by Cubase or the call fails. Locators and the record start position are checked to the tick on the display they were written to. `record_notes_to_track` needs a known transport state (record, play, cycle, tempo) before it changes anything, refuses while recording or when any other track is (or may be) record-armed (every bank page, values read fresh after each move), pauses cycle when the take crosses the cycle range, and plays on schedule. Its answer has `outcome` (`completed`, `cancelled`, `partial`; `failed` comes as an error with the same fields), `notes_sent` counted note by note, and the tempo / arm / cycle state after the restore; Quantize runs only after a take that completed and stopped. Composite tools (`create_song_sketch`, `produce_song`, `transcribe_*`, `transcribe_drums`) return that whole result per part and stop after a failed or cancelled take. `load_effect` uses only empty Inserts slots unless `replace=True`. `set_plugin_parameter` and `plugin:` automation targets refuse empty or ambiguous plug-in or parameter names; `instance` (pick among identical plug-ins) exists only on `set_plugin_parameter`; display writes are confirmed with units and words (100 Hz is not 100 kHz, On is not Off). Every tool answer, errors included, names the writes Cubase did not confirm in `unconfirmed_writes`. Volume/send calibration for automation caches a curve only with enough fresh display reads and a smooth curve, and restores the fader and automation write independently. **Breaking change:** `record_notes_to_track` returns `notes_sent` instead of `recorded_notes`: it counts notes sent while Cubase confirmed recording, not notes read back from the part (the API cannot read parts); `produce_song` steps carry the full recording result under `result`. Snapshots list slots whose content cannot be read, are never `identical` with such slots, reject files with duplicate rack positions, never restore into an ambiguous plug-in instance and report missing, added and unreadable parameters | ✓ (mock), checked live in Cubase 16.0.5 |
| Operation life cycle and protocol | Script protocol 2. The handshake reads the script's identity, the whole slot table and a state dump from one script load (boot id) and checks the protocol and capabilities; an older script can still be read and reloaded (`reload_bridge_script`), every other write is refused. Each request carries a nonce the script echoes (a late reply is never taken for another request) and the session's boot id (the script refuses a write prepared for an earlier load); request ids skip ids still waiting or recently timed out. A batch of key commands (`seq`) carries an operation id and a deadline the script checks right before every host call (a slow call that crosses it stops the rest of the cycle; a wall clock that goes back ends the batch): no step is pressed after it, after a cancel or after a host error; an operation id runs at most once per script load, and a cancel that arrives before its batch leaves a tombstone that refuses it, and the reply names the state (completed, failed, cancelled, expired) and how many steps were *dispatched* (pressed, not confirmed by Cubase). Without a reply the server cancels the batch; the same happens after a send failure or an interruption. If no terminal record of exactly that batch from the same script load comes back, the outcome is unknown and every write is refused until it does, or until the script load is proven gone (`connection_status` asks again; nothing is replayed). A new session becomes writable only after the script's batch state was read and no batch runs (an earlier unresolved operation is reconciled first, a running one is cancelled; an unreadable or malformed state keeps writes refused). The fence goes up before the cancel is sent, an unresolved operation keeps its identity across reconnects, and a reconciliation that meets another script load invalidates the session (writes wait for a new handshake), and so does a stream barrier answered by another load. While a batch runs the script refuses every other write; at connect the server asks whether a batch is still running (left by an earlier server) and fences and cancels it. Which requests are read-only is one shared list (`neocp/data/protocol.json`, built into the script). NRPN value writes carry no session token, so only the server-side guard checks them; writes that must be confirmed (`set_and_wait`, `set_flag`) go over SysEx with the session's boot id. Fade groups that may open an editor run in batches of their own and are never replayed; the edit journal marks entries `dispatched`, and an edit whose batch failed after it may have run is journaled too (`partial` or `outcome_unknown`), so a time-moving edit still makes older voice reports stale. A one-track edit cleans up (unlock, deselect) also when its lock setup failed, reports `cleanup_problems`, and sends no cleanup while a batch outcome is unknown (it names the recovery steps instead). SysEx framing has shared limits (chunk count, partial-message lifetime in elapsed time, also across a stalled host, bounded buffers) on both sides; the script's fallback JSON parser is strict. Plug-in automation streams match failure replies by request id and nonce, keep their ids until the stream is reconciled, and end with a barrier also when they fail (no barrier: writes are fenced and the stream raises OutcomeUnknown); they land on a confirmed final value. `stop_notes` cannot be followed by a note-on, and each playback has its own stop token, registered before any preparation: a recording stopped while it is prepared is abandoned before Record (outcome `cancelled`, the project restored); the last check and the Record write share a lock with `stop_notes`, so a stop that returned either prevented Record or came after it (the take is then stopped and restored). `play_notes` is fenced like a write. `connection_status` reports writes allowed only for a healthy, compatible session with no unknown batch. Every tool runs under one operation lock, also the first one; timeouts use a monotonic clock | ✓ |
| Setting track routing | — | ✗ not possible, see below |
| Reading events (clips) | — | ✗ not possible: neither the MIDI Remote API nor DirectAccess exposes events. Editing works only through range and key commands, as above |

**Render notes.** Tracks are never deleted automatically: right after Render in Place the bank mirror can lag behind Cubase, and a selection based on it once removed the source track together with the render (undo restored it). `render_range` uses *Render in Place → Render (with Current Settings)*, so set Render Settings once in Cubase: *Processing → Channel Settings* for a processed voice, and *Source Events → Keep Source Events Unchanged*. With *Mute Source Events* every render mutes the source events, and the next render of the same place comes out silent (`render_range` warns about a silent result). The Project window must have keyboard focus (click its track list once); the render is checked by the length of the new file, so a range selection that Cubase ignored is reported instead of silently rendering the wrong part. `find_speech_segments` gives times in the file: pass `file_offset_s` (project time minus file time) when the event does not start at the start of the file. Seconds are converted to bars with the project tempo (constant tempo and 4/4 assumed; use `unit="bars"` otherwise). The project folder is taken from `project_dir`, `NEOCP_PROJECT_DIR` or the last project in Cubase's `Defaults.xml`. Typical podcast flow: `find_speech_segments` on the raw recording → `render_range` for each pick → compare loudness, peaks, sibilance and noise.

**Why routing cannot be set.** The channel `Input` / `Output` parameters (tags 4101 / 4102) and the send `Out` parameter (tag 4099) are visible through DirectAccess and report the bus id (for example `Mono In` = 29, `Stereo Out` = 31). Writing them was tested exhaustively on Cubase 16.0.5: raw ids above 1 are ignored, any value from 0 to 1 sets *No Bus*, and display strings (`"Mono In"`, `"Stereo Out"`, even `"No Bus"`) are ignored, through both the selected-channel and the MixConsole DirectAccess roots. In practice routing can only be read or disconnected. The same behaviour is reported on the [Steinberg forum](https://forums.steinberg.net/t/direct-access-and-output-routing/1006907), where Steinberg staff call this part of the API unofficial.

Licence: MIT.
