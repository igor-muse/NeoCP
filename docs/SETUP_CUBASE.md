# Setup guide: what Cubase needs so that Claude can control it and listen to it

This guide walks through everything to prepare on the computer and in Cubase. It is split into levels, and each level adds capabilities. Stop at the level you need.

| Level | What Claude can do | What to set up |
|---|---|---|
| 1. Control | See the project, mixer, transport, plug-ins, Control Room, 1454 commands, range editing of one track | Server + 2 MIDI ports + MIDI Remote script |
| 2. Write notes | Record chords, drums, basslines and melodies onto tracks | + `NeoCP Notes` port + 3 recording settings |
| 3. Listen through meters | Know which track is loud, clipping or silent | Nothing more |
| 4. Render and analyse | Render a range of one track and analyse it: voice report, delivery check, before/after of a plug-in chain | + 2 Render in Place settings (section 6) |
| 5. Listen to the real audio | LUFS, spectrum, key, chords, structure, spectrogram, automatic mixing | + a loopback audio device |
| 6. Listen to the microphone | Hum a melody and turn it into notes | A microphone |

---

## 0. Requirements

* **Cubase Pro, Artist or Elements, or Nuendo, version 12 or later.** Features depend on the *MIDI Remote API* version that comes with each release:

  | Cubase version | API | What it enables |
  |---|---|---|
  | 12.0 | 1.0 | Mixer, transport, commands. *No idle callbacks: works less smoothly.* |
  | 13.0 | 1.1 | All the basics, running smoothly |
  | 13.0.50 or later | 1.2 | **DirectAccess**: see and change any plug-in parameter by name, parameter edit lock, object change events |
  | 15.0.20 or later | 1.3 | **Loading plug-ins** into slots from Claude |

  The fork is used daily on **Cubase Pro 16.0.5 on Windows**. Control Room exists only in Cubase Pro and Nuendo.
* **Python 3.10–3.12**, recommended because prebuilt `python-rtmidi` packages exist for those versions. On macOS install it with `brew install python@3.12`; on Windows, from python.org, or let `uv` bring its own.
* **Claude Desktop** or **Claude Code**.

## 1. Install NeoCP

**Install this fork with uv** (recommended; uv brings its own Python):

```bash
uv tool install --python 3.12 "neocp @ git+https://github.com/igor-muse/NeoCP@main"
```

With pip:

```bash
pip install git+https://github.com/igor-muse/NeoCP.git
```

Two commands are installed: `neocp`, the server, and `neocp-install`, which installs the script into Cubase, configures Claude and, with `--check`, diagnoses the installation.

> The double-click installers in the [upstream Releases](https://github.com/neox69/NeoCP/releases/latest) install the original NeoCP, without this fork's additions. They are still handy for a first setup (they install uv, loopMIDI and the Claude configuration); afterwards update to the fork as described below.

### Updating

You do not need to close Claude: update the package in place, then reload the script and restart Claude.

```bash
uv pip install --reinstall-package neocp --python "<uv tools dir>/neocp/<Scripts|bin>/python" "neocp @ git+https://github.com/igor-muse/NeoCP@main"
```

On Windows the uv tools dir is `%APPDATA%\uv\tools`, so the Python is `%APPDATA%\uv\tools\neocp\Scripts\python.exe`.

> **Windows: do not use `uv tool install --force` while Claude is running.** `neocp.exe` is locked by the running server, the reinstall fails half way and leaves the environment without its `Lib` folder. Use the `uv pip install --reinstall-package` command above instead.

After an update:
1. Ask Claude to run `reload_bridge_script`. It copies the new MIDI Remote script into Cubase, presses **Reload Scripts** in *Settings > MIDI Remote Scripts* for you and waits until the script reports a new boot id. `up_to_date: true` means Cubase runs the script shipped with the installed server.
2. Restart Claude Desktop (or Claude Code) so that new or changed tools are loaded.

## 2. MIDI ports (the "cable" between Claude and Cubase)

Three ports with these exact names are used:

| Port | Direction | What it is for |
|---|---|---|
| `NeoCP to Cubase` | server → Cubase | Requests and value changes |
| `NeoCP from Cubase` | Cubase → server | Replies and live state |
| `NeoCP Notes` | server → tracks | Notes to play or record |

### macOS
Nothing to do: the server creates the virtual ports when it starts.

> Virtual ports exist only while the server is running. If you start Cubase before Claude, press **Reload Scripts** in the MIDI Remote tab afterwards (or ask Claude for `reload_bridge_script`). If you prefer permanent ports:
> 1. Open **Audio MIDI Setup → Window → Show MIDI Studio** and double-click **IAC Driver**.
> 2. Tick **"Device is online"** and create three buses with the names in the table.
>
> The server detects that they exist and uses them.

### Windows
Windows does not let Python create virtual ports, so:
1. Install **loopMIDI** (free): https://www.tobias-erichsen.de/software/loopmidi.html
2. Create the three ports by typing each name from the table and pressing **+**.
3. Make loopMIDI start with Windows (option in its tray icon menu).

Keep Cubase, loopMIDI and Claude on the same Windows virtual desktop if Claude also uses computer use on the Cubase window.

### Linux
The server creates the ports with ALSA. There is no native Cubase on Linux; this is for development and tests only.

## 3. MIDI Remote script in Cubase

1. Run:

   ```bash
   neocp-install
   ```

   For Nuendo:

   ```bash
   neocp-install --app Nuendo
   ```

   The script is copied to:
   * macOS: `~/Documents/Steinberg/Cubase/MIDI Remote/Driver Scripts/Local/NeoCP/Bridge/`
   * Windows: `Documents\Steinberg\Cubase\MIDI Remote\Driver Scripts\Local\NeoCP\Bridge\`
2. In Cubase press **Reload Scripts**, or restart Cubase. The button is in the **MIDI Remote** tab of the lower zone and in **Settings > MIDI Remote Scripts** (Details panel, circular arrows). Later, Claude can do this itself with `reload_bridge_script`.
3. With the ports in place, the **NeoCP – Bridge** controller is detected automatically. If it does not appear:
   * Press **+ (Add MIDI Controller Surface)** → Vendor **NeoCP** → Model **Bridge**.
   * MIDI input: `NeoCP to Cubase`. MIDI output: `NeoCP from Cubase`.
4. Check it in **Studio → MIDI Remote Manager**: the device must be listed as active.
5. To see the script's messages, open **MIDI Remote → menu → Script Console**. On activation it prints `[NeoCP] activated, NNNN slots`.

> Cubase automatically removes the ports assigned to a MIDI Remote from *All MIDI Inputs*. That is why the server's requests never play as notes on your tracks.

## 4. Connect Claude

**Claude Desktop**: edit `claude_desktop_config.json`.
* macOS: `~/Library/Application Support/Claude/`
* Windows: `%APPDATA%\Claude\`

```json
{
  "mcpServers": {
    "cubase": {
      "command": "neocp",
      "env": {
        "NEOCP_LISTEN_DEVICE": "BlackHole 2ch",
        "NEOCP_PROJECT_DIR": "D:/Projects/My podcast/cubase"
      }
    }
  }
}
```

Both variables are optional (see section 9).

**Claude Code**:

```bash
claude mcp add cubase -e NEOCP_LISTEN_DEVICE="BlackHole 2ch" -- neocp
```

To try it, ask: *"what's in my Cubase project?"*. Claude should list your tracks and the tempo.

## 5. So that Claude can write notes

The Cubase API cannot insert notes directly, so Claude **records** them by playing them through the `NeoCP Notes` port. These settings are needed:

1. **Precount off**: in the transport bar, turn off the precount icon. It is also in *Transport → Metronome Setup → Use Count-in*.
2. **Input of the MIDI or instrument track**: *All MIDI Inputs* (the default) or `NeoCP Notes` directly.
3. Recommended **MIDI record mode**: *New Parts*, in the transport bar or *Transport → MIDI Record Mode*. Turn off *Auto-Quantize*: Claude quantizes when you ask.
4. Optional: **Preferences → MIDI → MIDI Thru Active** on. Then you hear what Claude plays with `play_notes` without recording; the track must be selected and armed, or monitoring.
5. To record faster than real time (`speed=2`), the **tempo track must be off**: Claude changes the fixed project tempo during the take and restores it afterwards.

If notes land slightly off, adjust `NEOCP_RECORD_LATENCY_MS` (for example `-10` or `15`) or ask for `quantize_after=True`.

## 5b. Automation and instruments

* **Automation** (`write_automation`, `level_voice`): nothing to set up. NeoCP switches the automation mode to *Auto-Latch* while writing and back to *Touch* when done. The first time takes a few seconds longer, because it calibrates the fader curve to convert dB into a position. Writing happens in real time, so 8 bars of automation take as long as those 8 bars plus one bar of pre-roll.
* **Loading instruments or effects by name** (`load_instrument`, `load_effect`, `create_instrument_track`): needs **Cubase / Nuendo 15.0.20 or later** (MIDI Remote API 1.3). When an instrument track is created, Cubase may show its *Add Track* dialog: accept it, with any instrument or none, and NeoCP loads the one you asked for. On older versions load the instrument by hand; its parameters stay accessible.
* **Creating tracks without a dialog**: only *Audio Mono* tracks are created without a dialog (`create_track` default). Stereo audio, MIDI and group tracks open *Add Track*.

## 6. Rendering a range and analysing a voice (podcast workflow)

`render_range` renders a time range of **one** track with *Render in Place*, and the voice tools (`voice_report`, `compare_chain`, `master_check`, `find_speech_segments`, `level_voice`) analyse that render or a file on disk. Set Render in Place once in Cubase: select any event, open *Edit → Render in Place → Render Setup...* and choose:

* **Processing → Channel Settings**, so the render includes the track's inserts and fader;
* **Source Events → Keep Source Events Unchanged**. With *Mute Source Events* every render mutes the source, and the next render of the same place comes out silent (`render_range` warns about a silent result).

Other things to know:

* The Project window must have keyboard focus (click its track list once).
* The render becomes a new track `<name> (R)`. NeoCP **never deletes tracks on its own**; `remove_tracks` is a dry run unless you confirm it.
* The project folder (where renders are written) is taken from `project_dir`, `NEOCP_PROJECT_DIR` or the last project in Cubase's `Defaults.xml`.
* Times found in a file are file times. When the event on the track does not start at the start of its file, pass `file_offset_s` (project time minus file time).
* Seconds are converted to bars with the project tempo (constant tempo and 4/4 assumed; use `unit="bars"` otherwise).

**Editing a range of one track** (`edit_range`, `shorten_pauses`, `fix_spot`, `level_voice` with `method='event_gain'`): all are dry runs by default. Range commands run with every other event locked (Edit → Lock, then the target track's events unlocked); at the end all events are unlocked, so events you had locked yourself end up unlocked too. Edit → History shows every step (lock, edit, crossfade, unlock). Try them on a copy of the track first. If Cubase opens a Crossfade editor window, NeoCP closes it: while it is open Cubase ignores key commands. `fix_spot` and `level_voice` (`event_gain`) crossfade with `fade_mode='track'` by default: after the pieces are changed, every join of the track gets Cubase's default crossfade in one command (its length is set in Cubase's Crossfade editor, *Default*); use `fade_mode='exact'` for `fade_ms` crossfades on each cut, which is slower. Every edit is written to `edit_journal.jsonl` (see `edit_journal`); after an edit that removes time, make a new voice report before using report-based tools.

**Episode export** (`export_episode`): writes WAV, FLAC or MP3 with tags and chapters from a file or from a render of the voice track. It applies only the gain you ask for (`target_lufs` or `gain_db`), no limiter, so put a limiter on the track in Cubase if the reported true peak is above -1 dBTP.

**Markers** (`mark_report_events`): markers are placed on the Marker track at the worst events of a voice report. Without a Marker track Cubase asks once to add one. Markers cannot be named through the API; the list of what each marker points at is returned and saved next to the report. Open the list with *Project > Markers* (Ctrl+M).

## 7. So that Claude can listen

### Level 3: listening through meters (no setup)
`listen_to_meters` plays the project and reads each track's VU meters. `channel_meters` reads one track's meter, peak, clip and held maximum, also per speaker channel. They always work.

### Level 5: listening to the real audio
Claude records what comes out of Cubase through a **loopback device**, a virtual sound card whose output can be recorded again as an input. Tools that use it: `listen_to_cubase`, `show_spectrogram`, `analyze_song_structure`, `gain_stage_tracks`, `fix_resonances`, `match_loudness`, `auto_mix_pass` and `compare_to_reference`. The voice tools in section 6 do not need it.

#### macOS, with BlackHole (free)
1. Install **BlackHole 2ch**: https://existential.audio/blackhole/ or `brew install blackhole-2ch`.
2. Open **Audio MIDI Setup** and press **+ → Create Multi-Output Device**:
   * Tick your interface or speakers **and** BlackHole 2ch.
   * Make your interface the *primary device*.
   * Turn on *Drift Correction* for BlackHole.
3. In **Cubase**, go to **Studio → Studio Setup → Audio System** and choose the **multi-output device** as the driver.
4. In **Studio → Audio Connections → Outputs**, *Stereo Out* must go to channels 1-2 of that device.
5. Check that the server sees **BlackHole 2ch** as an input. Ask Claude: *"list my audio inputs"* (`list_audio_inputs`). BlackHole is marked as loopback and used by default.

> **Lower-latency alternative (Cubase Pro and an aggregate device)**:
> 1. Create an *Aggregate Device* with your interface and BlackHole and use it as the driver.
> 2. In **Audio Connections → Control Room**, add a *Monitor* routed to the BlackHole channels, or use *Studio Sends* to send the mix to those outputs.

#### Windows
On Windows Cubase uses ASIO, which usually takes the sound card exclusively. Three options, from simplest to most involved:

**A) Your interface has loopback.** Many do: Steinberg UR (*Loopback* in dspMixFx), Focusrite Scarlett 3rd/4th gen (*Loopback 1-2* inputs), RME (TotalMix *Loopback*), MOTU, Audient EVO, etc.
1. Turn loopback on in the interface's software.
2. Pick that device with `NEOCP_LISTEN_DEVICE` (for example `"Loopback"`).

**B) VoiceMeeter Banana (free)**: https://vb-audio.com/Voicemeeter/banana.htm
1. Select **Voicemeeter Virtual ASIO** as Cubase's driver.
2. In VoiceMeeter, send the virtual input to **A1** (your interface) and to **B1**.
3. The server listens to `Voicemeeter Out B1` (`NEOCP_LISTEN_DEVICE="Voicemeeter Out B1"`).

**C) VB-Cable with Cubase's *Generic Low Latency ASIO Driver***: https://vb-audio.com/Cable/
1. In *Studio Setup → Generic Low Latency ASIO Driver*, enable your sound card and **CABLE Input** as outputs.
2. In **Audio Connections → Outputs**, create a stereo bus to CABLE Input and make Stereo Out use it. In Pro you can also use Control Room.
3. The server listens to `CABLE Output`.

#### Without loopback: use a file
`File → Export → Audio Mixdown` (or `project_action('export_mixdown')`), or `render_range` for one track. Then ask: *"analyse the file …/Mixdown.wav"* (`analyze_audio_file`, `voice_report`, `master_check`). All analysis features work, without the automatic loop.

### Level 6: the microphone (humming → notes)
`transcribe_audio` uses the system's default input or the one you name with `device`. On macOS, the first time the system asks for microphone permission for the app that starts the server (Claude or Terminal). For accurate notes, sing or play **a single voice** with Cubase's metronome running.

## 8. Quick check (self-test)

The quickest way to check everything is:

```bash
neocp-install --selftest
```

You can also ask Claude (*"run the NeoCP self-test"*). The self-test checks in your Cubase:
* the connection;
* that events arrive;
* tracks and tempo (reads and writes it, then restores it);
* writing values over NRPN and SysEx (moves a pan and puts it back);
* display strings;
* commands;
* DirectAccess and the plug-in manager;
* the notes port and the audio devices.

For each failure it tells you how to fix it. If NRPN does not work on your machine but SysEx does, it switches to SysEx for the session; to make it permanent, set `NEOCP_WRITE_MODE=sysex`.

To test by hand, ask Claude, in order:
1. *"Connection status with Cubase"* (`connection_status`): should report the script, the number of controls and whether DirectAccess is available.
2. *"Set the tempo to 100 and press play"*.
3. *"Show the plug-ins on the selected track"* (`list_plugin_slots`).
4. *"Listen to bars 1 to 8"* (`listen_to_cubase`, needs level 5) or *"render bars 1 to 8 of this track and make a voice report"* (`render_range`, `voice_report`).

## 9. Environment variables

| Variable | Default | Description |
|---|---|---|
| `NEOCP_LISTEN_DEVICE` | auto (looks for a loopback) | Audio device the server listens to (partial name or id; one input listed under several Windows audio APIs counts once and is opened through WASAPI) |
| `NEOCP_LISTEN_LATENCY_MS` | `300` | Largest delay from Cubase's transport to the sound reaching that device (output + loopback latency); `listen_to_cubase` keeps this much off the start of a measured section, so set it at least as high as the real delay (measured: Cubase → Voicemeeter Virtual ASIO → B1 at 48 kHz, 152–207 ms) |
| `NEOCP_EXPORT_DIR` | `~/Documents/NeoCP` | Where captured WAVs, exported MIDI, reports and plug-in snapshots are stored |
| `NEOCP_PROJECT_DIR` | last project in Cubase's `Defaults.xml` | Cubase project folder, used to find renders |
| `NEOCP_WRITE_MODE` | `nrpn` | `sysex` if controls do not respond to NRPN |
| `NEOCP_RECORD_LATENCY_MS` | `0` | Timing compensation when recording notes |
| `NEOCP_PORT_TO_CUBASE` / `_FROM_CUBASE` / `_NOTES` | standard names | Alternative port names |
| `NEOCP_LOG` | `INFO` | Log level (`DEBUG` to diagnose) |

## 10. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| "timeout waiting for Cubase" | The script is not active or the ports are assigned wrongly | Reload Scripts, check MIDI Remote Manager and that the ports match (section 3) |
| New tools do not appear after an update | Claude still runs the old server | Restart Claude Desktop / Claude Code |
| `reload_bridge_script` reports `up_to_date: false` | Cubase runs an older copy of the script | Run it with `install=True` (the default), or copy the script by hand and press Reload Scripts |
| Claude reads the project but changes are not applied | Cubase does not process NRPN | Set `NEOCP_WRITE_MODE=sysex` and restart Claude |
| "cannot open MIDI ports" on Windows | loopMIDI ports missing | Create them with the exact names |
| `uv tool install --force` failed and NeoCP no longer starts (Windows) | The server's exe was locked; the environment lost its `Lib` folder | Close Claude, run `uv tool install --force` again, start Claude; next time update with `uv pip install --reinstall-package` (section 1) |
| `render_range` result is silent | Render Settings mute the source events | *Source Events → Keep Source Events Unchanged* (section 6); unmute the event in the info line |
| `render_range` rendered nothing or the wrong part | The Project window had no keyboard focus | Click the track list once and repeat |
| Control Room values are empty (`null`) | Control Room is off, or the phones/cue/monitor channel is not set up | Add the channels in *Studio → Audio Connections → Control Room* |
| `listen_to_cubase` says "silence captured" | Cubase's output does not reach the loopback | Check section 7 and try `listen` while something plays |
| Recorded notes start late or early | Precount on, or latency | Turn precount off and adjust `NEOCP_RECORD_LATENCY_MS` |
| Notes are not recorded | The track input does not receive `NeoCP Notes` | Set the track input to All MIDI Inputs or NeoCP Notes |
| `load_plugin` fails | Cubase older than 15.0.20 | Load the plug-in by hand; parameters are accessible from 13.0.50 |
| Tracks missing from the list | The project has more than 32 channels | Use `list_tracks(page=1)` or `bank('next')` |
| Volumes in dB are not exact | The fader curve is used | The server adjusts iteratively; the tolerance is 0.1 dB |

## 10b. Cubase 16: new commands

The bundled command catalogue is from Cubase 13–15. To use a new Cubase 16 command, such as stem separation, Strum, Stretch Selection or Instrument Stacks:
1. Find its category and exact name in *Edit → Key Commands*.
2. Run:

   ```bash
   neocp-install --add-command "Category/Command"
   ```

   Or ask Claude: `bind_new_command`.
3. Ask Claude for `reload_bridge_script`, or press *Reload Scripts* and ask Claude to `reconnect`.

Added commands are saved in `~/.neocp/extra_commands.json` and kept across installations.

## 11. What cannot be done (limits of Steinberg's API)

* **Setting track routing.** Input, output and send destinations can be read (`get_track_routing`) but not set: Cubase sets *No Bus* on any write through DirectAccess.
* **Reading events, parts and markers.** Neither the MIDI Remote API nor DirectAccess exposes them. Ranges of one track can still be edited (`edit_range`, `fix_spot`) and markers placed (`mark_report_events`), by position.
* **Renaming tracks or markers, setting track colours**, and writing or deleting single notes inside a part.
* **Audio export without a dialog.** *Export Audio Mixdown* needs a click; `render_range` (Render in Place) is the dialog-free way.
* Some commands open dialogs that need a click: Add Track (except Audio Mono), Import MIDI, Export Mixdown, deleting a track that has events (unless "don't ask again" is set in Cubase).

For the full map of what the API offers and what NeoCP covers, see [COVERAGE.md](COVERAGE.md).
