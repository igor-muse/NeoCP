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

    def _wait_echo(self, pred: Callable[[], bool], timeout: float) -> bool:
        """Wait for a write's echo. After half the wait a ping is sent, so an echo that the script only flushes
        when it receives a message is not missed (cheap; echoes can take seconds when Cubase is busy)."""
        if self.wait_for(pred, timeout / 2):
            return True
        try:
            self.request("ping", timeout=max(0.3, timeout / 2))
        except CubaseError:
            pass
        return self.wait_for(pred, timeout / 2)

    def press(self, key: str, hold: float = 0.05) -> None:
        """Press and release a momentary control (Stop, Record...). The release is sent even when the press
        raised, so the control is never left held."""
        try:
            self.set(key, 1.0)
            time.sleep(hold)
        finally:
            self.set(key, 0.0)

    def read_values(self, keys: List[str], timeout: float = 2.0) -> Dict[str, Optional[float]]:
        """Read controls fresh from the script's mirror (one request) instead of the local copy, so values seen
        after a bank move belong to the channels now in the bank."""
        rows = self.request("get", keys=list(keys), timeout=timeout).get("slots") or []
        with self._cond:
            for row in rows:
                self.state[row[0]] = row[1:]
        got = {row[0]: row[1] for row in rows}
        return {k: got.get(self.key_to_id.get(k)) for k in keys}

    def wait_for(self, pred: Callable[[], bool], timeout: float = 1.0) -> bool:
        end = time.time() + timeout
        with self._cond:
            while not pred():
                left = end - time.time()
                if left <= 0:
                    return False
                self._cond.wait(left)
        return True

    def set_and_wait(self, key: str, value: float, timeout: float = 0.6, tol: float = 0.002,
                     strict: bool = False) -> Dict[str, Any]:
        """Write a normalized value and wait for Cubase to echo it. The result carries confirmed=False when the
        echo did not arrive in time (the value may have been rejected, snapped or simply be slow); with
        strict=True that raises instead, so a caller never builds further steps on an unconfirmed write."""
        value = float(value)
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{key}: value must be a finite number, got {value}")
        value = max(0.0, min(1.0, value))  # the value set() really sends
        self.set(key, value)
        self.poke()
        ok = self._wait_echo(lambda: (self.value(key) is not None and abs(self.value(key) - value) <= tol), timeout)
        time.sleep(0.03)  # let the display string follow
        st = self.get(key)
        # judge the final state, not only the first echo: Cubase may snap or move the value afterwards
        ok = ok and st["value"] is not None and abs(st["value"] - value) <= tol
        st["confirmed"] = ok
        if not ok:
            from .outcome import record_unconfirmed
            record_unconfirmed(key)  # surfaced in the tool's answer (app.tool)
        if strict and not ok:
            raise CubaseError(f"Cubase did not confirm {key} = {value:g} within {timeout:g} s "
                              f"(it reports {st['value']})")
        return st

    def set_flag(self, key: str, on: bool, timeout: float = 3.0) -> Dict[str, Any]:
        """Switch a toggle (mute, solo, record arm, automation read/write...) and require Cubase to report the
        new state; raises CubaseError when it does not. Measured live (Cubase 16.0.5): the echo of automation
        Write took 0.16-2.2 s, so the default wait is 3 s."""
        self.set(key, 1.0 if on else 0.0)
        self.poke()
        ok = self._wait_echo(lambda: self.value(key) is not None and (self.value(key) > 0.5) == bool(on), timeout)
        st = self.get(key)
        st["confirmed"] = ok
        if not ok:
            from .outcome import record_unconfirmed
            record_unconfirmed(key)
            raise CubaseError(f"Cubase did not switch {key} {'on' if on else 'off'} within {timeout:g} s")
        return st

    # Display-driven writes (set_display_target) ---------------------------------------------------------
    DISPLAY_TIMEOUT_S = 2.0   # a step whose display does not follow within this time is an error
    DISPLAY_QUIET_S = 0.12    # no further display callback for this long = the display has settled
    MAX_STEP = 0.25           # largest jump of the normalized value in one search step
    VALUE_RES = 1.0 / 16383   # NRPN resolution

    def display_count(self, key: str) -> Optional[int]:
        """Number of display callbacks the script saw for this control (None with a bridge script from before the counters were added)."""
        row = self.state.get(self.key_to_id.get(key, -1))
        return row[5] if row and len(row) > 5 and isinstance(row[5], int) else None

    def settle_display(self, key: str, quiet: Optional[float] = None, timeout: Optional[float] = None) -> bool:
        """Wait until the display of ``key`` stops changing for ``quiet`` seconds."""
        quiet = self.DISPLAY_QUIET_S if quiet is None else quiet
        end = time.time() + (self.DISPLAY_TIMEOUT_S if timeout is None else timeout)
        while time.time() < end:
            before = (self.display_count(key), self.display(key))
            self.wait_for(lambda: (self.display_count(key), self.display(key)) != before, quiet)
            if (self.display_count(key), self.display(key)) == before:
                return True
        return False

    def write_and_read_display(self, key: str, value: float, prev_value: Optional[float] = None,
                               timeout: Optional[float] = None, require_fresh: bool = False) -> Dict[str, Any]:
        """Write ``value`` and return the state once Cubase has shown the display of THIS value.

        The value echo of a NRPN write comes back at once, while Cubase may send the display string much later
        (an idle cycle or more). Reading the display too early returns the string of the previous value. So the
        step waits for the value to match and for a display callback that came after the write, then for the
        display to settle. Raises CubaseError on timeout instead of returning a stale display."""
        timeout = self.DISPLAY_TIMEOUT_S if timeout is None else timeout
        value = max(0.0, min(1.0, float(value)))
        n0 = self.display_count(key)
        self.set(key, value)
        self.poke()
        value_ok = lambda: self.value(key) is not None and abs(self.value(key) - value) <= 0.002  # noqa: E731
        if n0 is None:
            if require_fresh:
                raise CubaseError(f"{key}: this MIDI Remote script has no display counters, so NeoCP cannot prove "
                                  "that a display belongs to the value written; update the script (reload_bridge_script)")
            # older bridge script without display counters: settle on time only
            if not self.wait_for(value_ok, timeout):
                raise CubaseError(f"{key}: Cubase did not take the value {value:.4f} (reads {self.value(key)})")
            time.sleep(self.DISPLAY_QUIET_S)
            self.settle_display(key, quiet=0.25, timeout=timeout)
            return self.get(key)
        # Cubase may snap the value (EQ gain has a detent at 0 dB: 0.5041 reads back as 0.5). A value that moved
        # away from the one before the write, with a display callback after it, is taken as Cubase's answer.
        before = self.value(key)
        moved = lambda: (self.value(key) is not None and before is not None  # noqa: E731
                         and abs(self.value(key) - before) > 0.0005)
        fresh = lambda: (value_ok() or moved()) and (self.display_count(key) or 0) != n0  # noqa: E731
        if not self.wait_for(fresh, timeout):
            if not value_ok():
                raise CubaseError(f"{key}: Cubase did not take the value {value:.4f} (reads {self.value(key)})")
            # value taken but no display callback: only plausible when the step is too small to change the text
            if require_fresh or prev_value is None or abs(value - prev_value) > 0.01:
                raise CubaseError(f"{key}: no display from Cubase for value {value:.4f} within {timeout:.1f} s")
            return self.get(key)
        if not self.settle_display(key, timeout=timeout) and require_fresh:
            raise CubaseError(f"{key}: the display of {value:.4f} did not settle within {timeout:.1f} s")
        if not value_ok():
            # snapped: accept only if the value stays put for a quiet window
            v1 = self.value(key)
            time.sleep(self.DISPLAY_QUIET_S)
            v2 = self.value(key)
            if v1 is None or v2 is None or abs(v1 - v2) > 0.0005 or abs(v2 - value) > 0.05:
                raise CubaseError(f"{key}: value moved to {v2} while waiting for the display of {value:.4f}")
        return self.get(key)

    def set_display_target(self, key: str, target: float, lo: float = 0.0, hi: float = 1.0,
                           parse: Callable[[Optional[str]], Optional[float]] = None, iterations: int = 12,
                           tolerance: float = 0.05, guess: Optional[Callable[[float], float]] = None) -> Dict[str, Any]:
        """Move a parameter until its displayed number equals ``target`` within ``tolerance``.

        Works for any parameter whose display rises with the value (volume dB, frequency, ...). Each step waits
        for the display of its own value (write_and_read_display). The search starts at the current value (or at
        ``guess(target)`` when the scale is known) and moves by secant / false-position steps no larger than
        MAX_STEP, so the parameter does not swing to the ends of its range while searching. At the end the value
        is read again from Cubase after it settled and compared with the target. On any failure the original
        value is restored and CubaseError is raised."""
        parse = parse or _parse_number
        target = float(target)
        if self.value(key) is not None:
            self.settle_display(key)
        orig = self.value(key)  # None: Cubase has not reported this control yet (nothing to restore)
        try:
            return self._display_search(key, target, lo, hi, parse, iterations, tolerance, guess, orig)
        except Exception as e:
            restored = self._restore(key, orig) if orig is not None else "No previous value to restore."
            raise CubaseError(f"{e}. {restored}") from None

    def _restore(self, key: str, orig: float) -> str:
        try:
            self.write_and_read_display(key, orig, prev_value=self.value(key))
        except CubaseError:
            pass  # the display may still be late; the value is what counts here
        v = self.value(key)
        if v is not None and abs(v - orig) <= 0.002:
            return f"Restored the previous value {orig:.4f} ({self.display(key)})."
        return f"Could NOT restore the previous value {orig:.4f}: Cubase reads {self.value(key)} ({self.display(key)})."

    def _display_search(self, key: str, target: float, lo: float, hi: float, parse, iterations: int,
                        tolerance: float, guess, orig: Optional[float]) -> Dict[str, Any]:
        def at(v: float, prev: Optional[float]) -> Tuple[float, float]:
            st = self.write_and_read_display(key, v, prev_value=prev)
            d = parse(self.display(key))
            if d is None:
                raise CubaseError(f"{key}: cannot read a number from the display '{self.display(key)}'")
            return (v if st["value"] is None else float(st["value"])), d  # the value Cubase actually took

        samples: List[Tuple[float, float]] = []
        cur_d = parse(self.display(key)) if orig is not None else None
        if cur_d is not None:
            samples.append((orig, cur_d))
        below: Optional[Tuple[float, float]] = None  # (value, display) with display < target
        above: Optional[Tuple[float, float]] = None
        side_count = [0, 0]  # Illinois method: repeated retentions of the same bracket end
        last_side = None

        def note(v: float, d: float) -> None:
            nonlocal below, above
            if d < target and (below is None or v > below[0]):
                below = (v, d)
            elif d > target and (above is None or v < above[0]):
                above = (v, d)

        for v, d in samples:
            note(v, d)
        done = bool(samples) and abs(samples[0][1] - target) <= tolerance
        prev = orig
        for i in range(iterations):
            if done:
                break
            if i == 0 and guess is not None:
                nxt = guess(target)
            elif not samples:
                nxt = (lo + hi) / 2
            elif below is not None and above is not None:
                (v1, d1), (v2, d2) = below, above
                if v2 - v1 <= 2 * self.VALUE_RES:
                    break
                fa = d1 - target
                fb = d2 - target
                if last_side == "below" and side_count[0] >= 2:
                    fb /= 2.0 ** (side_count[0] - 1)
                elif last_side == "above" and side_count[1] >= 2:
                    fa /= 2.0 ** (side_count[1] - 1)
                if all(map(_finite, (fa, fb))) and fb != fa:
                    nxt = v1 - fa * (v2 - v1) / (fb - fa)
                else:
                    nxt = (v1 + v2) / 2
                margin = (v2 - v1) * 0.02
                nxt = min(max(nxt, v1 + margin), v2 - margin)
            else:
                # target on one side only: extrapolate from the last two samples, else probe toward it
                last_v, last_d = samples[-1] if samples else (orig, float("-inf"))
                up = last_d < target
                step = 0.05 if up else -0.05
                fin = [x for x in samples if _finite(x[1])]
                if len(fin) >= 2:
                    (va, da), (vb, db) = fin[-2], fin[-1]
                    if vb != va and db != da and (db - da) / (vb - va) > 0:
                        step = (target - db) * (vb - va) / (db - da) * 1.05
                if not _finite(last_d):
                    step = 0.1
                step = max(-self.MAX_STEP, min(self.MAX_STEP, step))
                if abs(step) < self.VALUE_RES:
                    step = self.VALUE_RES if up else -self.VALUE_RES
                nxt = last_v + step
            nxt = min(hi, max(lo, round(nxt / self.VALUE_RES) * self.VALUE_RES))
            seen = [sd for sv, sd in samples if abs(nxt - sv) < self.VALUE_RES / 2]
            if seen:
                if nxt >= hi and seen[0] < target:
                    raise CubaseError(f"{key}: target {target:g} is above the range of the control "
                                      f"(top shows {seen[0]:g})")
                if nxt <= lo and seen[0] > target:
                    raise CubaseError(f"{key}: target {target:g} is below the range of the control "
                                      f"(bottom shows {seen[0]:g})")
                break
            nxt, d = at(nxt, prev)
            prev = nxt
            samples.append((nxt, d))
            note(nxt, d)
            if abs(d - target) <= tolerance:
                done = True
                break
            side = "below" if d < target else "above"
            if side == last_side:
                side_count[0 if side == "below" else 1] += 1
            else:
                side_count = [0, 0]
                side_count[0 if side == "below" else 1] = 1
            last_side = side

        if not done:
            near = min((sd for _, sd in samples if _finite(sd)), key=lambda x: abs(x - target), default=None)
            raise CubaseError(f"{key}: could not reach {target:g} within {tolerance:g} in {iterations} steps "
                              f"(closest display {near})")
        final_v = samples[-1][0]
        # final check: wait until Cubase is quiet, read the control again and compare with the target
        time.sleep(self.DISPLAY_QUIET_S)
        self.settle_display(key)
        try:
            rows = self.request("get", keys=[key], timeout=2.0).get("slots") or []
            with self._cond:
                for row in rows:
                    self.state[row[0]] = row[1:]
        except CubaseError:
            pass
        st = self.get(key)
        got = parse(self.display(key))
        if st["value"] is None or abs(st["value"] - final_v) > 0.002:
            raise CubaseError(f"{key}: Cubase reads value {st['value']} after the search, expected {final_v:.4f}")
        if got is None or abs(got - target) > tolerance:
            raise CubaseError(f"{key}: Cubase shows '{self.display(key)}' after the search, target {target:g}")
        return st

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
            if _empty_bank_slot(o):
                continue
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
        self.bank_generation = getattr(self, "bank_generation", 0) + 1  # mirrored channel values may be stale now
        time.sleep(0.15)
        validator = getattr(self, "bank_validator", None)
        if validator is not None:
            validator()  # the destination page must match Cubase's channel order (tools.common._validate_bank)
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

    def select_track(self, index: int, wait: float = 1.0, require_echo: bool = True) -> str:
        """Select a track through the MIDI Remote bank and return its name. Raises CubaseError when the
        selected-channel mirror does not report that name within ``wait`` seconds, unless require_echo=False
        (the caller then confirms the selection itself, e.g. through DirectAccess: tools.common._select_index)."""
        pre = self.track_prefix(index)
        name = self.channel_title(pre)
        self.set(f"{pre}.selected", 1.0)
        ok = self.wait_for(lambda: self.channel_title("sel") == name, wait)
        time.sleep(0.1)
        if require_echo and not ok:
            raise CubaseError(f"Cubase did not confirm the selection of track {index} ('{name}'); "
                              f"the selected track is reported as '{self.channel_title('sel')}'")
        return name


def _empty_bank_slot(o: Dict[str, Any]) -> bool:
    """A bank slot with no channel behind it. After tracks are removed Cubase clears the slot's title and colour
    (colour [0, 0, 0, 0]) but the object title sent with the slot's volume value stays, and the MIDI Remote
    script keeps it across reconnects, so the slot showed up as a "ghost" track (e.g. an extra "MXL990 (R)")."""
    if o.get("title") == "":
        return True
    c = o.get("color")
    return isinstance(c, (list, tuple)) and len(c) == 4 and not any(c)


def _finite(x: float) -> bool:
    return x == x and x not in (float("inf"), float("-inf"))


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
