import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from neocp.link import Link  # noqa: E402

SCRIPT = ROOT / "neocp" / "midi_remote" / "NeoCP" / "Bridge" / "NeoCP_Bridge.js"
HARNESS = ROOT / "tests" / "mock_cubase" / "harness.js"


class SubprocessLink(Link):
    """Talks to the Node mock that runs the real MIDI Remote script."""

    def __init__(self):
        super().__init__()
        self.proc = subprocess.Popen(["node", str(HARNESS), str(SCRIPT)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.notes = []
        self.info_lines = []
        self._info_evt = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        for line in self.proc.stdout:
            if line.startswith("sx "):
                self._deliver(list(bytes.fromhex(line[3:].strip())))
            elif line.startswith("info "):
                self.info_lines.append(line[5:])
                self._info_evt.set()

    def _w(self, s):
        with self._lock:
            self.proc.stdin.write(s + "\n")
            self.proc.stdin.flush()

    def send_sysex(self, data):
        self._w("sx " + bytes(data).hex())

    def send_cc(self, channel, cc, value):
        self._w(f"cc {channel} {cc} {value}")

    def send_note(self, kind, channel, note, velocity):
        self.notes.append((kind, channel, note, velocity))

    def send_notes_raw(self, kind, channel, a, b=0):
        pass

    def display_delay(self, min_ms, max_ms=None):
        """Make the mock send display strings min_ms..max_ms after the value (like a busy Cubase)."""
        self._w(f"dd {min_ms} {min_ms if max_ms is None else max_ms}")

    def mixer(self, cmd):
        """Drive the mock's DirectAccess mixer list: "on", "sel 0,2", "follow 0", "name 1 Drums"."""
        import time
        self._w("mx " + cmd)
        time.sleep(0.05)

    def query(self):
        import json
        self._info_evt.clear()
        self._w("q")
        self._info_evt.wait(3)
        return json.loads(self.info_lines[-1])

    def close(self):
        self.proc.kill()


@pytest.fixture
def mock_bridge():
    if not shutil.which("node"):
        pytest.skip("node not installed")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "build_midi_remote.py")], check=True, capture_output=True)
    from neocp.bridge import CubaseBridge
    from neocp import server
    link = SubprocessLink()
    b = CubaseBridge(link, write_mode="nrpn")
    b.connect(timeout=10)
    server.set_bridge(b)
    yield b
    server.set_bridge(None)
    link.close()


@pytest.fixture(autouse=True)
def _isolated_export_dir(tmp_path, monkeypatch):
    """Tools write reports, renders and the edit journal to NEOCP_EXPORT_DIR: keep tests out of the user's folder."""
    monkeypatch.setenv("NEOCP_EXPORT_DIR", str(tmp_path / "neocp_export"))


@pytest.fixture(autouse=True)
def _no_pending_time_inputs(monkeypatch):
    """Typed times left unresolved by one test's time check must not hold up the next test."""
    from neocp.clients import timeline
    monkeypatch.setattr(timeline, "_PENDING", {"since": None, "inputs": 0})


class LockSim:
    """Cubase's event locks as the lock guard sees them (seen live on 16.0.5): Edit > Lock on a selection holding
    any locked event opens the Lock Event Attributes dialog and changes nothing (NeoCP cancels it); otherwise it
    locks the selection. Replays the mock's executed commands each time NeoCP looks for host windows.
    Tracks: 'Test' (the edited one, selected) and 'Other'."""

    TRACKS = ("Test", "Other")

    def __init__(self, bridge, locked=(), ignore=(), delay=0, stuck=False):
        self.b = bridge
        self.locked = set(locked)
        self.initial = set(locked)
        self.sel = {"Test"}  # whatever the user had selected before NeoCP started
        self.seen = len(bridge.link.query()["executed"]) if bridge else 0
        self.dialogs = 0
        self.ignore = set(ignore)  # commands Cubase ignores (focus elsewhere)
        self.delay = delay  # looks that pass before a dialog shows up
        self.stuck = stuck  # the dialog does not close
        self.pending = 0
        self.state = {"found": True, "enabled": True, "foreground": True}
        self.supported = True

    def windows(self):
        if self.b is None:
            return []
        ex = self.b.link.query()["executed"]
        new, self.seen = ex[self.seen:], len(ex)
        dialog = False
        for c in new:
            if c in self.ignore:
                continue
            if c == "Edit/Select All":
                self.sel = set(self.TRACKS)
            elif c == "Edit/Select All on Tracks":
                self.sel = {"Test"}
            elif c == "Edit/Select None":
                self.sel = set()
            elif c == "Edit/Lock":
                if self.sel & self.locked:
                    dialog = True
                else:
                    self.locked |= self.sel
            elif c == "Edit/Unlock":
                self.locked -= self.sel
        if dialog:
            self.pending = self.delay + 1
        if self.pending:
            self.pending -= 1
            if self.pending:
                return []
            self.dialogs += 1
            if self.stuck:
                from neocp import winui
                raise winui.WindowStillOpen(["Lock Event Attributes"])
            return ["Lock Event Attributes"]
        return []


@pytest.fixture
def lock_sim(monkeypatch):
    """Install a LockSim on the current mock bridge: returns a factory taking the initially locked tracks."""
    from neocp import app, winui
    holder = {}

    def make(locked=(), **kw):
        sim = LockSim(app.current_bridge(), locked, **kw)
        holder["sim"] = sim
        return sim

    def fake_close(prefixes, settle=0.4):
        sim = holder.get("sim")
        return sim.windows() if sim else []
    monkeypatch.setattr(winui, "close_host_windows", fake_close)
    monkeypatch.setattr(winui, "activate_project", lambda: True)
    monkeypatch.setattr(winui, "watch_supported", lambda: holder["sim"].supported if "sim" in holder else True)
    monkeypatch.setattr(winui, "project_window_state",
                        lambda: dict(holder["sim"].state) if "sim" in holder else
                        {"found": True, "enabled": True, "foreground": True})
    return make


@pytest.fixture
def seconds_display(mock_bridge):
    """The mock's secondary time display shows Seconds (4/4 at the mock tempo), as the timeline check needs."""
    import time
    mock_bridge.link._w("secs 4")
    time.sleep(0.05)
    mock_bridge.request("time", locator="cursor", value="1.1.1.0")
    mock_bridge.wait_for(lambda: mock_bridge.transport.get("cursor2") is not None, 2.0)
    return mock_bridge
