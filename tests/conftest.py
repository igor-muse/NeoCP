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
