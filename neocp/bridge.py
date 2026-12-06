"""High level, thread-safe connection to the Cubase MIDI Remote bridge script."""
from __future__ import annotations

import itertools
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import protocol as P
from .link import Link

logger = logging.getLogger("neocp.bridge")

SETUP_HINT = (
    "Cubase is not answering. Checklist: (1) Cubase/Nuendo 13+ is running with a project open; "
    "(2) the MIDI Remote script is installed (run `neocp-install`) and Cubase was restarted "
    "or 'Reload Scripts' was pressed in the MIDI Remote tab; (3) in Studio > MIDI Remote Manager "
    "the 'NeoCP - Bridge' controller is enabled with input 'NeoCP to Cubase' and output "
    "'NeoCP from Cubase' (on Windows create these ports with loopMIDI)."
)


class CubaseError(RuntimeError):
    pass


class _Pending:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: Any = None


class CubaseBridge:
    COMMAND_REPEAT_S = 0.15  # minimum gap between two presses of the same key command

    def __init__(self, link: Link, write_mode: Optional[str] = None) -> None:
        self.link = link
        self._last_cmd: Dict[tuple, float] = {}
        self.link.on_sysex = self._on_sysex
        self.write_mode = (write_mode or os.environ.get("NEOCP_WRITE_MODE", "nrpn")).lower()
        self._reasm = P.Reassembler()
        self._ids = itertools.count(1)
        self._pending: Dict[int, _Pending] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.connected = False
        self.info: Dict[str, Any] = {}
        self.keys: List[str] = []
        self.kinds: List[str] = []
        self.key_to_id: Dict[str, int] = {}
        self.command_ids: Dict[Tuple[str, str], int] = {}
        self.state: Dict[int, List[Any]] = {}
        self.objects: Dict[str, Dict[str, Any]] = {}
        self.transport: Dict[str, Any] = {}
        self.bank_offset = 0
        self.last_event_time = 0.0
        self.script_restarted = False
        self.listeners: List[Callable[[dict], None]] = []
        self.op_lock = threading.RLock()  # serialises tool operations (bank moves + writes)

    # ------------------------------------------------------------------ wire
    def _on_sysex(self, data: List[int]) -> None:
        frame = P.parse_frame(data)
        if not frame:
            return
        done = self._reasm.feed(frame)
        if not done:
            return
        mtype, mid, obj = done
        if mtype == P.TYPE_RESPONSE:
            with self._lock:
                pend = self._pending.get(mid)
            if pend:
                pend.response = obj
                pend.event.set()
        elif mtype == P.TYPE_EVENT:
            self._apply_event(obj)

    def _apply_event(self, ev: dict) -> None:
        with self._cond:
            self.last_event_time = time.time()
            if ev.get("ev") == "hello":
                # script (re)loaded inside Cubase: slot table and bank position were reset -> resync
                self.connected = False
                self.script_restarted = True
            if ev.get("ev") == "state":
                for row in ev.get("slots") or []:
                    self.state[row[0]] = row[1:]
            if ev.get("transport"):
                self.transport.update(ev["transport"])
            if ev.get("objects"):
                self.objects.update(ev["objects"])
            self._cond.notify_all()
        for cb in list(self.listeners):
            try:
                cb(ev)
            except Exception:
                logger.exception("listener failed")

    def request(self, op: str, timeout: float = 5.0, **params: Any) -> Any:
        mid = next(self._ids) & 0x3FFF or 1
        pend = _Pending()
        with self._lock:
            self._pending[mid] = pend
        try:
            payload = {"op": op, **{k: v for k, v in params.items() if v is not None}}
            for msg in P.encode(P.TYPE_REQUEST, mid, payload):
                self.link.send_sysex(msg)
            if not pend.event.wait(timeout):
                raise CubaseError(f"timeout waiting for Cubase ({op}). " + SETUP_HINT)
        finally:
            with self._lock:
                self._pending.pop(mid, None)
        resp = pend.response
        if not resp.get("ok"):
            raise CubaseError(resp.get("error", "unknown error"))
        return resp.get("result")

    def send_nowait(self, op: str, **params: Any) -> None:
        """Fire-and-forget request (no response unless it fails) – used for fast streams."""
        mid = next(self._ids) & 0x3FFF or 1
        payload = {"op": op, "nr": 1, **{k: v for k, v in params.items() if v is not None}}
        for msg in P.encode(P.TYPE_REQUEST, mid, payload):
            self.link.send_sysex(msg)

    # ------------------------------------------------------------ handshake
    def connect(self, timeout: float = 4.0) -> Dict[str, Any]:
        info = self.request("hello", timeout=timeout)
        keys: List[str] = []
        kinds: List[str] = []
        off = 0
        while off < info["slots"]:
            page = self.request("slots", offset=off, limit=400, timeout=10)
            for k, kind in page["slots"]:
                keys.append(k)
                kinds.append(kind)
            off += len(page["slots"])
            if not page["slots"]:
                break
        with self._lock:
            self.info = info
            self.state.clear()
            self.objects.clear()
            self.transport.clear()
            self.keys, self.kinds = keys, kinds
            self.key_to_id = {k: i for i, k in enumerate(keys)}
            self.command_ids = {}
            for i, k in enumerate(keys):
                if kinds[i] == "c" and k.startswith("cmd:"):
                    cat, _, cmd = k[4:].partition("/")
                    self.command_ids[(cat, cmd)] = i
            self.bank_offset = info.get("bank_offset", 0)
        self.refresh()
        self.connected = True
        self.script_restarted = False
        return info

    def ensure(self) -> None:
        with self.op_lock:
            if not self.connected:
                self.connect()

    def key_of(self, sid: int) -> Optional[str]:
        return self.keys[sid] if 0 <= sid < len(self.keys) else None

    def poke(self) -> None:
        """Cubase 12 has no idle loop: events are only flushed when a request arrives."""
        if not (self.info.get("features") or {}).get("idle", True):
            try:
                self.request("ping", timeout=1.0)
            except CubaseError:
                pass

    def refresh(self) -> None:
        d = self.request("dump", timeout=10)
        with self._cond:
            for row in d.get("slots", []):
                self.state[row[0]] = row[1:]
            self.objects.update(d.get("objects") or {})
            self.transport.update(d.get("transport") or {})
            self.bank_offset = d.get("bank_offset", self.bank_offset)
            self._cond.notify_all()

    # ---------------------------------------------------------------- values
    def slot_id(self, key: str) -> int:
        try:
            return self.key_to_id[key]
        except KeyError:
            raise CubaseError(f"unknown control '{key}'") from None

    def has(self, key: str) -> bool:
        return key in self.key_to_id

    def get(self, key: str) -> Dict[str, Any]:
        sid = self.slot_id(key)
        row = self.state.get(sid) or [None, None, None, None, None]
        return {"value": row[0], "display": row[1], "units": row[2], "title": row[3], "value_title": row[4]}

    def value(self, key: str) -> Optional[float]:
        if key not in self.key_to_id:
            return None
        row = self.state.get(self.key_to_id[key])
        return row[0] if row else None

    def display(self, key: str) -> Optional[str]:
        if key not in self.key_to_id:
            return None
        row = self.state.get(self.key_to_id[key])
        if not row or row[1] is None:
            return None
        return f"{row[1]}{(' ' + row[2]) if row[2] else ''}".strip()

    def set(self, key: str, value: float) -> None:
        sid = self.slot_id(key)
        value = max(0.0, min(1.0, float(value)))
        if self.write_mode == "sysex":
            self.request("set", id=sid, value=value)
        else:
            ch, nrpn = P.slot_address(sid)
            for c, cc, v in P.nrpn_messages(ch, nrpn, value):
                self.link.send_cc(c, cc, v)

    def wait_for(self, pred: Callable[[], bool], timeout: float = 1.0) -> bool:
        end = time.time() + timeout
        with self._cond:
            while not pred():
                left = end - time.time()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def set_and_wait(self, key: str, value: float, timeout: float = 0.6, tol: float = 0.002) -> Dict[str, Any]:
        self.set(key, value)
        self.poke()
        self.wait_for(lambda: (self.value(key) is not None and abs(self.value(key) - value) <= tol), timeout)
        time.sleep(0.03)  # let the display string follow
        return self.get(key)

    def set_display_target(self, key: str, target: float, lo: float = 0.0, hi: float = 1.0,
                           parse: Callable[[Optional[str]], Optional[float]] = None, iterations: int = 12,
                           tolerance: float = 0.05) -> Dict[str, Any]:
        """Bisect the process value until the displayed number reaches ``target``.

        Works for any monotonically increasing parameter (volume dB, frequency, ...)."""
        parse = parse or _parse_number
        best = None
        for _ in range(iterations):
            mid = (lo + hi) / 2
            st = self.set_and_wait(key, mid)
            got = parse(self.display(key))
            if got is None:
                return st
            best = st
            if abs(got - target) <= tolerance:
                break
            if got < target:
                lo = mid
            else:
                hi = mid
        return best or self.get(key)

    def command(self, category: str, command: str) -> None:
        """Trigger a key command exactly once. Always sent as a SysEx request (the script presses the binding
        and releases it on its next idle cycle), never as NRPN: writing press and release as separate MSB/LSB
        NRPN messages made Remove Selected Tracks fire twice on Cubase 16.0.5. A repeat of the same command
        waits until the previous press has been released."""
        if (category, command) not in self.command_ids:
            raise CubaseError(f"command '{category}/{command}' is not bound by the bridge script "
                              f"(use search_commands to find the exact category/command)")
        key = (category, command)
        wait = self._last_cmd.get(key, 0.0) + self.COMMAND_REPEAT_S - time.time()
        if wait > 0:
            time.sleep(wait)
        self.request("cmd", category=category, command=command)
        self._last_cmd[key] = time.time()

    def seq(self, steps: List[List[Any]], per_idle: int = 1, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run a batch of steps in the script, in order, in as few Cubase idle cycles (~0.1 s each) as the
        command bindings allow. Steps: ["c", category, command] presses a key command, ["t", locator, value,
        display] sets the cursor or a locator (see the "time" request), ["i"] ends the current cycle.
        Cubase runs several different commands of one cycle in order, and a command sees what the previous
        ones did. A binding fires at most every second cycle; the commands edits repeat have several bindings
        in the script. per_idle: presses of the same command allowed in one cycle. The reply comes when every
        step ran. An older script without batches runs the steps one request at a time."""
        for st in steps:
            if st[0] == "c" and (st[1], st[2]) not in self.command_ids:
                raise CubaseError(f"command '{st[1]}/{st[2]}' is not bound by the bridge script")
        try:
            r = self.request("seq", timeout=timeout or 5.0 + 0.3 * len(steps), steps=steps,
                             per_idle=max(1, int(per_idle)))
        except CubaseError as e:
            if "unknown op" not in str(e):
                raise
            for st in steps:
                if st[0] == "c":
                    self.command(st[1], st[2])
                    time.sleep(0.15)
                elif st[0] == "t":
                    self.request("time", locator=st[1], value=st[2], display=st[3] if len(st) > 3 else None)
                    time.sleep(0.15)
            r = {"steps": len(steps), "idles": None, "fallback": True}
        now = time.time()
        for st in steps:
            if st[0] == "c":
                self._last_cmd[(st[1], st[2])] = now
        return r

    def action(self, name: str, times: int = 1) -> Dict[str, Any]:
        r = self.request("action", name=name, times=times)
        self.bank_offset = r.get("bank_offset", self.bank_offset)
        # Cubase applies a host action only when the script next receives MIDI (seen live with the insert viewer
        # actions): a ping right after makes the action take effect now instead of on the next request.
        try:
            self.request("ping", timeout=2.0)
        except CubaseError:
            pass
        return r

    # ---------------------------------------------------------------- tracks
    @property
    def bank_size(self) -> int:
        return int(self.info.get("bank_size", 32))

    def channel_title(self, prefix: str) -> Optional[str]:
        """Channel name: host-object title, or (fallback) the object title sent with its volume value."""
        o = self.objects.get(prefix) or {}
        if o.get("title"):
            return o["title"]
        sid = self.key_to_id.get(f"{prefix}.volume")
        row = self.state.get(sid) if sid is not None else None
        if row and len(row) > 3 and row[3]:
            return row[3]
        return None

    def bank_channels(self) -> List[Dict[str, Any]]:
        out = []
        for i in range(self.bank_size):
            o = self.objects.get(f"ch{i}") or {}
            title = self.channel_title(f"ch{i}")
            if not title:
                continue
            out.append({"bank_slot": i, "index": self.bank_offset + i, "name": title, "color": o.get("color")})
        return out

    def _bank_signature(self) -> tuple:
        try:
            r = self.request("runtime_ids", timeout=3)
            return tuple((c.get("uid"), c.get("rid")) for c in r.get("channels", []))
        except CubaseError:
            return tuple((self.objects.get(f"ch{i}") or {}).get("title") for i in range(self.bank_size))

    def move_bank(self, pages: int) -> int:
        """Reset the bank and step forward page by page, verifying with the host that it really moved.
        Returns the number of pages actually moved (stops at the last page)."""
        self.action("bank_reset")
        time.sleep(0.15)
        moved = 0
        for _ in range(max(0, pages)):
            before = self._bank_signature()
            self.action("bank_next")
            changed = False
            end = time.time() + 1.0
            while time.time() < end:
                time.sleep(0.1)
                if self._bank_signature() != before:
                    changed = True
                    break
            if not changed:
                break
            moved += 1
        self.bank_offset = moved * self.bank_size
        time.sleep(0.15)
        return moved

    def ensure_track_in_bank(self, index: int) -> int:
        """Make sure absolute track ``index`` is mirrored; return its bank slot."""
        if index < 0:
            raise CubaseError("track index must be >= 0")
        if self.bank_offset <= index < self.bank_offset + self.bank_size:
            return index - self.bank_offset
        pages = index // self.bank_size
        moved = self.move_bank(pages)
        if moved < pages:
            raise CubaseError(f"there is no track with index {index} (project has fewer channels)")
        return index - self.bank_offset

    def track_prefix(self, index: int) -> str:
        slot = self.ensure_track_in_bank(index)
        if not self.channel_title(f"ch{slot}"):
            raise CubaseError(f"there is no track with index {index}")
        return f"ch{slot}"

    def select_track(self, index: int, wait: float = 1.0) -> str:
        pre = self.track_prefix(index)
        name = self.channel_title(pre)
        self.set(f"{pre}.selected", 1.0)
        self.wait_for(lambda: self.channel_title("sel") == name, wait)
        time.sleep(0.1)
        return name


def _parse_number(s: Optional[str]) -> Optional[float]:
    """Parse a Cubase display string ('-6.02 dB', '-oo', '1.20 kHz', '1,200 Hz', 'C', 'L50', '+3.0')."""
    if s is None:
        return None
    import re
    t = str(s).strip()
    low = t.lower()
    if low.startswith(("-oo", "-inf", "-∞", "−∞", "off")) or low in ("-", "oo"):
        return float("-inf")
    t = re.sub(r"(?<=\d),(?=\d{3}(\D|$))", "", t)  # thousands separator
    t = t.replace(",", ".").replace("−", "-")
    m = re.search(r"[-+]?\d+(?:\.\d+)?", t)
    if not m:
        return None
    v = float(m.group(0))
    rest = t[m.end():].strip().lower()
    if rest.startswith("k"):  # '1.2 kHz', '1.2k'
        v *= 1000
    elif rest.startswith("m") and not rest.startswith("ms"):  # 'M' mega (rare)
        pass
    return v
