"""High level, thread-safe connection to the Cubase MIDI Remote bridge script."""
from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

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
    """A Cubase operation failed. ``details`` (optional) is returned to the caller next to the message."""

    def __init__(self, message: str = "", details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details: Dict[str, Any] = dict(details or {})


class HostRefused(CubaseError):
    """The script answered the request with an error (so the request did arrive and was handled)."""


class RequestTimeout(CubaseError):
    """No reply within the timeout: the script may still run the request later."""


class OutcomeUnknown(CubaseError):
    """A batch of edits may still be running or may have run partly; writes are refused until it is resolved."""


class ScriptRestarted(CubaseError):
    """The MIDI Remote script was reloaded while a request or the handshake was under way."""


# Protocol versions this server can drive, and the script capabilities every write relies on.
SUPPORTED_PROTOCOLS = (2,)
REQUIRED_CAPABILITIES = frozenset({"seq_lifecycle", "request_nonce", "session_boot", "frame_limits"})

# Requests that change nothing in Cubase: allowed while writes are fenced or the script is too old. One list,
# shared with the script (neocp/data/protocol.json, injected into the script by scripts/build_midi_remote.py).
READ_ONLY_OPS = frozenset(json.loads((Path(__file__).parent / "data" / "protocol.json").read_text(encoding="utf-8"))
                          ["read_only_ops"])

ID_QUARANTINE_S = 120.0   # an id whose request timed out is not reused for this long (a late reply may come)
# terminal states of a batch, as the script reports them; anything else leaves the outcome open
SEQ_TERMINAL = frozenset({"completed", "failed", "cancelled", "expired"})
SEQ_GRACE_S = 2.0         # the server waits this much longer than the batch's host-side deadline
STREAM_KEEP_S = 30.0      # ids of send_nowait writes (no stream) stay quarantined for this long

# One lock for every tool operation of this process (bank moves, selection, writes), independent of when the
# bridge is created (see app.tool).
OP_LOCK = threading.RLock()


class _Pending:
    __slots__ = ("event", "response", "nonce", "strict")

    def __init__(self, nonce: int, strict: bool) -> None:
        self.event = threading.Event()
        self.response: Any = None
        self.nonce = nonce
        self.strict = strict  # the peer echoes nonces: a reply without the right one is not ours


class Stream:
    """Fire-and-forget writes of one operation (automation), managed as an operation. The script answers only
    failures; they are matched to the stream by request id AND nonce and collected in ``errors``. The ids stay
    reserved for as long as the stream is open. A barrier (drain(), or any request answered after the writes:
    the script handles requests in order) proves that every write was handled and every failure reply arrived.
    A stream that ends (normally or by an exception) without a barrier is reconciled with one; if that fails
    the write fence goes up (see CubaseBridge.stream)."""

    def __init__(self, bridge: "CubaseBridge") -> None:
        self.b = bridge
        self.boot = bridge.boot
        self.ids: List[int] = []
        self.sent = 0
        self.errors: List[str] = []
        self.settled = True  # True while no write is outstanding (nothing sent, or a barrier passed)

    def send(self, op: str, **params: Any) -> None:
        self.settled = False
        self.b._send_stream(self, op, params)
        self.sent += 1

    def barrier_passed(self) -> None:
        """Call after a request sent after the writes was answered (it is a barrier too)."""
        self.settled = True

    def drain(self, timeout: float = 3.0) -> List[str]:
        """Barrier: returns the failures of every write sent so far. Raises if the script load changed (the
        writes after the reload were lost, the ones before it may have run)."""
        r = self.b.request("hello", timeout=timeout)
        boot_id = r.get("boot_id") if isinstance(r, dict) else None
        if not boot_id:  # names no script load: nothing is established (the caller keeps the stream fenced)
            raise CubaseError("the stream barrier's answer names no script load")
        self.b._saw_boot(boot_id)  # another load invalidates the session (no write until a handshake)
        if self.boot is not None and boot_id != self.boot:
            raise ScriptRestarted("the MIDI Remote script was reloaded during the stream")
        self.settled = True
        return list(self.errors)

    def close(self) -> None:
        self.b._close_stream(self)


class CubaseBridge:
    COMMAND_REPEAT_S = 0.15  # minimum gap between two presses of the same key command

    def __init__(self, link: Link, write_mode: Optional[str] = None) -> None:
        self.link = link
        self._last_cmd: Dict[tuple, float] = {}
        self.link.on_sysex = self._on_sysex
        self.write_mode = (write_mode or os.environ.get("NEOCP_WRITE_MODE", "nrpn")).lower()
        self._reasm = P.Reassembler()
        self._next_id = 0
        self._quarantine: Dict[int, float] = {}       # request id -> monotonic time it may be reused
        self._stream_ids: Dict[int, Tuple[Stream, int]] = {}  # id -> (open stream, nonce of that write)
        self._nonces = itertools.count(random.randrange(1, 1 << 20))
        self._ops = itertools.count(1)
        self._pending: Dict[int, _Pending] = {}
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self.connected = False
        self.host_checked = False    # True once no batch is known to run in the script (see _verify_host)
        self.healthy = True          # False after a request timed out: ensure() checks the session again
        self.boot: Optional[str] = None
        self.compatible = False
        self.incompatible_reason: Optional[str] = None
        self.allow_incompatible = 0  # >0 inside allow_old_script(): writes needed to replace an old script
        self._unknown: Optional[Dict[str, Any]] = None  # a batch whose outcome is unknown (see the property)
        self.resolved: List[Dict[str, Any]] = []        # how earlier unknown outcomes were settled
        self._hellos = 0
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
        self.op_lock = OP_LOCK  # serialises tool operations (bank moves + writes)

    @property
    def unknown(self) -> Optional[Dict[str, Any]]:
        """The operation (batch or stream) whose outcome is unknown; writes are refused while it is set."""
        return self._unknown

    @unknown.setter
    def unknown(self, value: Optional[Dict[str, Any]]) -> None:
        # Write readiness is never cached across a fence: whoever sets one (a batch, a stream, a running batch
        # found at connect, a test), the host's batch state counts as unverified again, and whoever settles it
        # later (the write guard, ensure, connection_status...) does not restore readiness: only _verify_host
        # does, after reading the batch state idle.
        if value is not None:
            self.host_checked = False
        self._unknown = value

    # ------------------------------------------------------------------ wire
    def _on_sysex(self, data: List[int]) -> None:
        frame = P.parse_frame(data)
        if not frame:
            return
        done = self._reasm.feed(frame)
        if not done:
            return
        mtype, mid, obj = done
        if not isinstance(obj, dict):
            return
        if mtype == P.TYPE_RESPONSE:
            with self._lock:
                pend = self._pending.get(mid)
                stream = self._stream_ids.get(mid)
            if pend and self._reply_matches(pend, obj):
                self._note_refusal(obj)
                pend.response = obj
                pend.event.set()
            elif stream and obj.get("n") == stream[1] and not obj.get("ok"):
                self._note_refusal(obj)
                stream[0].errors.append(str(obj.get("error", "unknown error")))
            else:
                logger.debug("dropped a reply nobody waits for (id %s)", mid)
        elif mtype == P.TYPE_EVENT:
            self._apply_event(obj)

    def _note_refusal(self, obj: dict) -> None:
        """A correlated refusal is authoritative evidence about the host: 'busy' (a batch runs) means the idle
        state verified earlier no longer holds; 'stale_session' means the session belongs to another script
        load. Both take effect before the reply is handed on, for requests and streamed writes alike."""
        if obj.get("ok"):
            return
        code = obj.get("code")
        if code == "busy":
            self.host_checked = False
        elif code == "stale_session":
            with self._cond:
                self.connected = False
                self.host_checked = False
                self.script_restarted = True

    @staticmethod
    def _reply_matches(pend: _Pending, obj: dict) -> bool:
        if "n" in obj:
            return obj["n"] == pend.nonce
        # a reply without nonce comes from an old script (protocol 1); for protocol 2 it is not correlated with
        # this request and is never taken as its answer (a lost answer ends in a timeout instead)
        return not pend.strict

    def _apply_event(self, ev: dict) -> None:
        with self._cond:
            self.last_event_time = time.monotonic()
            if ev.get("ev") == "hello":
                # script (re)loaded inside Cubase: slot table and bank position were reset -> resync. Requests
                # still waiting belong to the old load: fail them now instead of letting them time out.
                self._hellos += 1
                self.connected = False
                self.script_restarted = True
                reloaded = ev.get("boot_id") != self.boot
                if reloaded:
                    for pend in self._pending.values():
                        pend.response = {"ok": False, "restarted": True,
                                         "error": "the MIDI Remote script restarted during the request"}
                        pend.event.set()
                u = self.unknown
                if u is not None and ev.get("boot_id") and u.get("boot") and ev.get("boot_id") != u.get("boot"):
                    self._settle_unknown({"state": "script_restarted", "dispatched": None,
                                          "note": "the script was reloaded, so the batch no longer runs; how many "
                                                  "of its steps ran is unknown"})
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

    def _alloc_id(self) -> int:
        """A free request id (1..16383): not waiting for a reply, not used by a live stream and not quarantined
        after a timeout. Called with self._lock held."""
        now = time.monotonic()
        for k in [k for k, t in self._quarantine.items() if t <= now]:
            del self._quarantine[k]
        for _ in range(0x3FFF):
            self._next_id = self._next_id % 0x3FFF + 1
            mid = self._next_id
            if mid not in self._pending and mid not in self._quarantine and mid not in self._stream_ids:
                return mid
        raise CubaseError("no free request id: too many requests without a reply; reconnect")

    def _payload(self, op: str, params: Dict[str, Any], nonce: int) -> Dict[str, Any]:
        payload = {"op": op, "n": nonce, **{k: v for k, v in params.items() if v is not None}}
        if self.boot is not None:
            payload["boot"] = self.boot
        return payload

    def request(self, op: str, timeout: float = 5.0, **params: Any) -> Any:
        if op not in READ_ONLY_OPS:
            self._guard_write(op)
        nonce = next(self._nonces) & 0x3FFFFFFF
        with self._lock:
            mid = self._alloc_id()
            pend = _Pending(nonce, strict=self.compatible)
            self._pending[mid] = pend
        timed_out = False
        try:
            for msg in P.encode(P.TYPE_REQUEST, mid, self._payload(op, params, nonce)):
                self.link.send_sysex(msg)
            if not pend.event.wait(timeout):
                timed_out = True
        finally:
            with self._lock:
                self._pending.pop(mid, None)
                if timed_out:
                    self._quarantine[mid] = time.monotonic() + ID_QUARANTINE_S
                    self.healthy = False
                    self.host_checked = False  # the request may still run: verify the batch state again
        if timed_out:
            raise RequestTimeout(f"timeout waiting for Cubase ({op}). " + SETUP_HINT)
        resp = pend.response
        if resp.get("restarted"):
            raise ScriptRestarted(resp["error"])
        if not resp.get("ok"):
            res = resp.get("result")
            raise HostRefused(resp.get("error", "unknown error"), {"host_result": res} if res else None)
        return resp.get("result")

    def send_nowait(self, op: str, **params: Any) -> None:
        """Fire-and-forget request outside any stream (a failure reply is dropped); prefer stream()."""
        if op not in READ_ONLY_OPS:
            self._guard_write(op)
        nonce = next(self._nonces) & 0x3FFFFFFF
        with self._lock:
            mid = self._alloc_id()
            self._quarantine[mid] = time.monotonic() + STREAM_KEEP_S
        payload = self._payload(op, params, nonce)
        payload["nr"] = 1
        for msg in P.encode(P.TYPE_REQUEST, mid, payload):
            self.link.send_sysex(msg)

    @contextlib.contextmanager
    def stream(self) -> Iterator[Stream]:
        """Fire-and-forget writes whose failures are collected (see Stream). On the way out, also when the body
        raised, writes still outstanding are reconciled with a barrier before anything else runs. When that
        fails, the write fence goes up until the script answers again from the same load, and a normal exit
        raises OutcomeUnknown (CubaseError after a script reload); an error already in flight is kept and gets
        the reconciliation problem in details["stream_reconciliation"]."""
        s = Stream(self)
        problem: Optional[CubaseError] = None
        try:
            try:
                yield s
            except BaseException as body_error:
                problem = self._end_stream(s)
                if problem is not None and isinstance(body_error, CubaseError):
                    body_error.details.setdefault("stream_reconciliation", str(problem))
                raise
            problem = self._end_stream(s)
        finally:
            s.close()
        if problem is not None:
            raise problem

    def _end_stream(self, s: Stream) -> Optional[CubaseError]:
        """Barrier for a stream with outstanding writes; returns the problem when completion is not established."""
        if s.settled:
            return None
        try:
            s.drain()
            return None
        except ScriptRestarted as e:  # that load ended: nothing of the stream can still run
            return CubaseError(f"automation stream: {e}; writes sent before the reload may have run, the ones "
                               "after it were lost", {"stream": {"sent": s.sent, "state": "script_restarted"}})
        except BaseException as e:  # noqa: BLE001 - no barrier: the fence goes up
            self._fence_stream(s, f"no barrier after the stream ({type(e).__name__}: {e})")
            if not isinstance(e, Exception):
                raise
            return OutcomeUnknown(f"automation stream: Cubase did not confirm that its {s.sent} write(s) were "
                                  "handled; writes are refused until it answers again",
                                  {"stream": {"sent": s.sent, "state": "outcome_unknown"}})

    def _send_stream(self, s: Stream, op: str, params: Dict[str, Any]) -> None:
        if op not in READ_ONLY_OPS:
            self._guard_write(op)
        nonce = next(self._nonces) & 0x3FFFFFFF
        with self._lock:
            mid = self._alloc_id()
            self._stream_ids[mid] = (s, nonce)  # reserved until the stream is closed
            s.ids.append(mid)
        payload = self._payload(op, params, nonce)
        payload["nr"] = 1
        for msg in P.encode(P.TYPE_REQUEST, mid, payload):
            self.link.send_sysex(msg)

    def _close_stream(self, s: Stream) -> None:
        # after a barrier every reply has arrived: the ids are free again; otherwise they stay quarantined
        with self._lock:
            until = time.monotonic() + ID_QUARANTINE_S
            for mid in s.ids:
                if self._stream_ids.pop(mid, None) is not None and not s.settled:
                    self._quarantine[mid] = until

    def _fence_stream(self, s: Stream, why: str) -> None:
        if self.unknown is not None:  # never replace another unresolved operation
            return
        self.unknown = {"kind": "stream", "op_id": f"stream-{id(s):x}", "steps": s.sent, "boot": s.boot,
                        "why": why, "since": time.monotonic()}

    # ----------------------------------------------------- write guard / session
    def _check_session(self, op: str) -> None:
        if not self.connected:
            raise CubaseError(f"not writing ({op}): there is no confirmed session with the MIDI Remote script "
                              "loaded now (it restarted, or the handshake did not finish); call reconnect",
                              {"not_sent": True})
        if not self.compatible and not self.allow_incompatible:
            raise CubaseError(f"not writing ({op}): {self.incompatible_reason}", {"not_sent": True})

    def _guard_write(self, op: str) -> None:
        """Refuse a write unless the session is ready, checked as one final invariant: a confirmed session with
        the script loaded now (driveable by this server), the script's batch state verified idle in this session
        (_verify_host), and no operation of unknown outcome. An unresolved operation makes the host state
        unverified again: reconciling it alone never allows a write; the batch state is read again after it."""
        self._check_session(op)
        if self.compatible and (not self.host_checked or self.unknown is not None):
            self._verify_host()  # resets host_checked, reconciles, then reads the batch state
            self._check_session(op)
        elif self.unknown is not None:  # an old script being replaced (allow_old_script): no batch state to read
            self.resolve_unknown()
            self._check_session(op)
        if self.unknown is not None:
            raise OutcomeUnknown(
                f"not writing ({op}): an earlier batch of edits (op {self.unknown.get('op_id') or '?'}) got no "
                "final answer from Cubase, so it may still run or may have run partly. Check the project "
                "(Edit > History); writes resume once Cubase reports the batch finished (connection_status asks "
                "again)",
                {"not_sent": True, "unknown_batch": {k: v for k, v in self.unknown.items() if k != "since"}})
        if self.compatible and not self.host_checked:
            raise CubaseError(f"not writing ({op}): it is not established that no batch of edits runs in the "
                              "MIDI Remote script (its batch state could not be read); connection_status asks "
                              "again", {"not_sent": True})

    def _saw_boot(self, boot: Any) -> None:
        """A reply names the script load that answered it: another load than this session's means the session
        is stale (its slot table and boot token belong to an earlier load), so writes wait for a handshake."""
        if boot and self.boot and boot != self.boot:
            with self._cond:
                self.connected = False
                self.script_restarted = True

    @contextlib.contextmanager
    def allow_old_script(self) -> Iterator[None]:
        """Let through the few writes that replace an incompatible script (reload_bridge_script)."""
        self.allow_incompatible += 1
        try:
            yield
        finally:
            self.allow_incompatible -= 1

    def _settle_unknown(self, how: Dict[str, Any]) -> None:
        if self.unknown is None:
            return
        entry = {**{k: v for k, v in self.unknown.items() if k != "since"}, **how}
        self.resolved = (self.resolved + [entry])[-5:]
        logger.warning("unknown batch outcome settled: %s", entry)
        self.unknown = None

    def _fence(self, op_id: str, n: int, boot: Optional[str], why: str) -> Dict[str, Any]:
        """Writes stay refused until Cubase reports a terminal state for this batch (see _reconcile)."""
        if self.unknown is None or self.unknown.get("op_id") == op_id:
            self.unknown = {"op_id": op_id, "steps": n, "boot": boot, "why": why, "since": time.monotonic()}
        else:  # never replace the identity of another unresolved operation (guarded writes cannot get here)
            logger.error("batch %s fenced while %s is still unresolved", op_id, self.unknown.get("op_id"))
        return {"op_id": op_id, "state": "outcome_unknown", "dispatched": None, "steps": n, "why": why}

    def _unfence(self, op_id: str) -> None:
        """Drop the fence of op_id after a terminal record of it was validated (by _reconcile)."""
        if self.unknown is not None and self.unknown.get("op_id") == op_id:
            self.unknown = None

    @staticmethod
    def _terminal(r: Any, op_id: str, boot: Optional[str]) -> bool:
        """A record the server may build on: a dict for exactly this op_id, from the same script load, in a
        terminal state, with a known number of dispatched steps."""
        return (isinstance(r, dict) and r.get("op_id") == op_id and r.get("state") in SEQ_TERMINAL
                and isinstance(r.get("dispatched"), int) and (boot is None or r.get("boot") == boot))

    def _reconcile(self, op_id: str, n: int, boot: Optional[str]) -> Optional[Dict[str, Any]]:
        """Cancel the batch (or leave a tombstone if it has not arrived) and return its terminal record. A record
        from another script load means the original load ended: no step can run any more, how many ran is
        unknown (dispatched None). None while nothing is established: no answer, an error, a record for another
        op_id or a non-terminal state (running, forgotten)."""
        try:
            r = self.request("seq_cancel", op_id=op_id, timeout=3.0)
        except Exception:  # noqa: BLE001 - a failed status request never settles anything
            return None
        if isinstance(r, dict):
            self._saw_boot(r.get("boot"))
        if isinstance(r, dict) and boot is not None and r.get("boot") not in (None, boot):
            return {"op_id": op_id, "state": "script_restarted", "dispatched": None, "steps": n,
                    "note": "the script was reloaded, so the batch no longer runs; how many of its steps ran is "
                            "unknown"}
        if not self._terminal(r, op_id, boot):
            return None
        return dict(r)

    def resolve_unknown(self) -> Optional[Dict[str, Any]]:
        """Ask the script what became of the batch whose outcome is unknown, cancelling it if it still runs.
        Never replays anything. The fence is released only on a terminal record of exactly that batch from the
        same script load, or when that load has provably ended. Returns how it was settled (None: still open)."""
        u = self.unknown
        if u is None:
            return None
        if u.get("kind") == "stream":
            try:  # a barrier: answered after every write of the stream was handled
                hello = self.request("hello", timeout=2.0)
            except Exception:  # noqa: BLE001 - still no answer: the fence stays
                return None
            if not isinstance(hello, dict) or not hello.get("boot_id"):
                return None
            self._saw_boot(hello.get("boot_id"))
            same = hello.get("boot_id") == u.get("boot")
            how = {"state": "drained" if same else "script_restarted", "dispatched": None,
                   "note": "every write of the stream has been handled" if same else
                           "the script was reloaded: nothing of the stream can still run"}
            self._settle_unknown(how)
            return how
        if u.get("op_id") is None:
            # the batch state could not be read at connect: read it again; nothing running in the same script
            # load settles the fence, a running batch is adopted and cancelled
            try:
                st = self.request("seq_status", timeout=3.0)
            except Exception:  # noqa: BLE001 - still unknown: the fence stays
                return None
            # only a well-formed answer that names its script load can establish anything
            if not isinstance(st, dict) or not st.get("boot") or self.unknown is not u:
                return None
            self._saw_boot(st.get("boot"))
            if u.get("boot") is not None and st.get("boot") != u.get("boot"):
                how = {"state": "script_restarted", "dispatched": None,
                       "note": "the script was reloaded: nothing from before can still run"}
                self._settle_unknown(how)
                return how
            ok, run = self._status_running(st, st.get("boot"))
            if not ok:
                return None
            if run is None:
                how = {"state": "idle", "dispatched": None, "note": "no batch runs in the script"}
                self._settle_unknown(how)
                return how
            self.unknown = {**u, "op_id": run.get("op_id"), "steps": run.get("steps")}
            u = self.unknown
        r = self._reconcile(u["op_id"], u.get("steps") or 0, u.get("boot"))
        if r is None:
            return None
        how = {"state": r.get("state"), "dispatched": r.get("dispatched"), "steps": r.get("steps", u.get("steps"))}
        if r.get("before_start"):
            how["note"] = "cancelled before it reached the script: none of its steps ran"
        elif r.get("note"):
            how["note"] = r["note"]
        self._settle_unknown(how)
        return how

    # ------------------------------------------------------------ handshake
    def connect(self, timeout: float = 4.0) -> Dict[str, Any]:
        """Handshake: read the script's identity, its complete slot table and a state dump, all from the same
        script load (boot id), then decide whether this server may write through it (protocol + capabilities).
        A reload during the handshake restarts it once; an incomplete slot table is an error."""
        self.connected = False
        last: Optional[Exception] = None
        for _attempt in range(2):
            try:
                return self._handshake(timeout)
            except ScriptRestarted as e:
                last = e
        raise CubaseError(f"handshake failed: {last}")

    def _handshake(self, timeout: float) -> Dict[str, Any]:
        hellos = self._hellos
        self.boot = None  # until the identity is read, requests carry no session token
        info = self.request("hello", timeout=timeout)
        boot = info.get("boot_id")
        total = int(info.get("slots") or 0)
        keys: List[str] = []
        kinds: List[str] = []
        while len(keys) < total:
            page = self.request("slots", offset=len(keys), limit=400, timeout=10)
            rows = page.get("slots") or []
            if page.get("total", total) != total or page.get("offset", len(keys)) != len(keys):
                raise ScriptRestarted("the slot table changed while it was read")
            if not rows:
                break
            for k, kind in rows:
                keys.append(k)
                kinds.append(kind)
        if len(keys) != total:
            raise CubaseError(f"incomplete slot table: the script announced {total} controls, {len(keys)} arrived")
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
        if boot and self.request("hello", timeout=timeout).get("boot_id") != boot:
            raise ScriptRestarted("the script restarted during the handshake")
        proto = info.get("protocol")
        missing = sorted(REQUIRED_CAPABILITIES - set(info.get("capabilities") or []))
        if proto not in SUPPORTED_PROTOCOLS or missing:
            self.incompatible_reason = (
                f"the MIDI Remote script loaded in Cubase speaks protocol {proto}"
                + (f" without {', '.join(missing)}" if missing and proto in SUPPORTED_PROTOCOLS else "")
                + f"; this server needs protocol {'/'.join(map(str, SUPPORTED_PROTOCOLS))}. It is an older script: "
                "call reload_bridge_script (installs and reloads the script shipped with this server)")
            compatible, reason = False, self.incompatible_reason
        else:
            compatible, reason = True, None
        # Publish the session atomically with the check that no reload was announced since the handshake began:
        # a hello event takes the same lock, so it either comes before (and the handshake restarts) or after
        # (and invalidates the published session).
        with self._cond:
            if self._hellos != hellos:
                raise ScriptRestarted("the script restarted during the handshake")
            self.compatible, self.incompatible_reason = compatible, reason
            self.boot = boot
            self.connected = True
            self.host_checked = False  # writes wait until the script's batch state is verified (_verify_host)
            self.healthy = True
            self.script_restarted = False
        if compatible:
            self._verify_host()
        return info

    @staticmethod
    def _status_running(st: Any, boot: Optional[str]) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """(well_formed, running) of a seq_status answer: a dict naming this script load whose running field is
        exactly null (idle) or a record with an op id. Anything else is malformed and establishes nothing."""
        if not isinstance(st, dict) or "running" not in st or not st.get("boot") or st.get("boot") != boot:
            return False, None
        run = st["running"]
        if run is None:
            return True, None
        if isinstance(run, dict) and isinstance(run.get("op_id"), str) and run["op_id"]:
            return True, run
        return False, None

    def _verify_host(self) -> bool:
        """Make the session writable only once it is established that no batch runs in the script: an earlier
        unresolved operation is reconciled first (it keeps its identity), then the script's batch state is read;
        a batch found running (left by an earlier server or another client) is fenced and cancelled, and the
        state is read again. Any failure, malformed answer or interruption leaves host_checked False, so writes
        stay refused (the guard tries again)."""
        self.host_checked = False  # a new verification starts from "not verified"
        for _ in range(3):
            if self.unknown is not None:
                self.resolve_unknown()
                if self.unknown is not None or not self.connected:
                    return False
            try:
                st = self.request("seq_status", timeout=3.0)
            except Exception:  # noqa: BLE001 - cannot tell whether a batch runs: stay unverified
                return False
            ok, run = self._status_running(st, self.boot)
            if not ok:
                return False
            if run is None:
                self.host_checked = self.unknown is None
                return self.host_checked
            self.unknown = {"op_id": run["op_id"], "steps": run.get("steps"), "boot": self.boot,
                            "since": time.monotonic(), "why": "a batch was running in the script at connect"}
        return False

    def ensure(self) -> None:
        """A connected session with the script loaded now. After a timeout the session is checked again (hello):
        the same boot id keeps it, another one redoes the handshake."""
        with self.op_lock:
            if self.connected and not self.healthy:
                try:
                    info = self.request("hello", timeout=2.0)
                except RequestTimeout:
                    raise CubaseError("Cubase is still not answering (an earlier request timed out). Is a dialog "
                                      "open in Cubase? " + SETUP_HINT) from None
                if info.get("boot_id") == self.boot:
                    self.healthy = True
                else:
                    self.connected = False
            if not self.connected:
                self.connect()
            if self.unknown is not None:
                self.resolve_unknown()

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

    def set(self, key: str, value: float, scoped: bool = False) -> None:
        """Write a normalized value. NRPN writes (the default, fast) carry no session token: the client-side
        guard is their only check, so a script reload between the guard and the write cannot be detected.
        scoped=True sends a SysEx write that carries the boot id: the script refuses it if it belongs to an
        earlier load (used for confirmed writes: set_and_wait, set_flag)."""
        sid = self.slot_id(key)
        value = max(0.0, min(1.0, float(value)))
        self._guard_write(f"set {key}")
        if self.write_mode == "sysex" or (scoped and self.compatible):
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
        end = time.monotonic() + timeout
        with self._cond:
            while not pred():
                left = end - time.monotonic()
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
        self.set(key, value, scoped=True)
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
        self.set(key, 1.0 if on else 0.0, scoped=True)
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
        end = time.monotonic() + (self.DISPLAY_TIMEOUT_S if timeout is None else timeout)
        while time.monotonic() < end:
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
        wait = self._last_cmd.get(key, 0.0) + self.COMMAND_REPEAT_S - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.request("cmd", category=category, command=command)
        self._last_cmd[key] = time.monotonic()

    def seq(self, steps: List[List[Any]], per_idle: int = 1, timeout: Optional[float] = None) -> Dict[str, Any]:
        """Run a batch of steps in the script, in order, in as few Cubase idle cycles (~0.1 s each) as the
        command bindings allow. Steps: ["c", category, command] presses a key command, ["t", locator, value,
        display] sets the cursor or a locator (see the "time" request), ["i"] ends the current cycle.
        Cubase runs several different commands of one cycle in order, and a command sees what the previous
        ones did. A binding fires at most every second cycle; the commands edits repeat have several bindings
        in the script. per_idle: presses of the same command allowed in one cycle.

        Life cycle: the batch carries an operation token and a host-side deadline (``timeout``); the script
        dispatches no step after it. The reply names the terminal state (completed, failed, cancelled,
        expired) and how many steps were dispatched: a dispatched step is a pressed key command, not an edit
        Cubase confirmed. Without a reply in time the batch is cancelled; if Cubase does not answer the cancel
        either, the outcome is unknown and every later write is refused until the script reports the batch
        finished (resolve_unknown). Raises CubaseError with details["batch"] on anything but completed."""
        for st in steps:
            if st[0] == "c" and (st[1], st[2]) not in self.command_ids:
                raise CubaseError(f"command '{st[1]}/{st[2]}' is not bound by the bridge script", {"not_sent": True})
        self._guard_write("seq")
        deadline = float(timeout or 5.0 + 0.3 * len(steps))
        op_id = f"{next(self._ops)}-{random.randrange(1 << 30):x}"
        n, boot = len(steps), self.boot
        # From the first frame on, the batch may have reached Cubase: every exit below either has a terminal
        # record of it, or proof that it did not run, or leaves the write fence up.
        try:
            r = self.request("seq", timeout=deadline + SEQ_GRACE_S, steps=steps, per_idle=max(1, int(per_idle)),
                             op_id=op_id, deadline_ms=int(deadline * 1000),
                             deadline_at=int((time.time() + deadline) * 1000))
        except HostRefused as e:
            batch = e.details.get("host_result")
            if batch is None:  # refused by the request handler: the job was never created
                batch = {"op_id": op_id, "state": "refused", "dispatched": 0, "steps": n,
                         "note": "the script refused the batch before running any step"}
            elif not self._terminal(batch, op_id, boot):
                raise OutcomeUnknown(f"batch of edits: Cubase sent a failure that does not match the batch ({e}); "
                                     "writes are refused until it reports the batch finished",
                                     {"batch": self._fence(op_id, n, boot, "mismatching failure reply")}) from None
            raise CubaseError(f"batch of edits {batch.get('state', 'failed')}: {e}", {"batch": batch}) from None
        except ScriptRestarted as e:
            raise CubaseError(f"batch of edits interrupted: {e}; the batch no longer runs, how many of its steps ran "
                              "is unknown", {"batch": {"op_id": op_id, "state": "script_restarted",
                                                       "dispatched": None, "steps": n}}) from None
        except BaseException as e:  # noqa: BLE001 - timeout, transport failure after delivery, interruption
            if not isinstance(e, Exception):  # KeyboardInterrupt and the like: no more I/O, keep the fence
                self._fence(op_id, n, boot, f"interrupted ({type(e).__name__})")
                raise
            why = "no reply in time" if isinstance(e, RequestTimeout) else f"{type(e).__name__}: {e}"
            # the fence goes up before the reconciliation: an interruption during it leaves the batch fenced
            fenced = self._fence(op_id, n, boot, why)
            r = self._reconcile(op_id, n, boot)
            if r is None:
                raise OutcomeUnknown(
                    f"batch of {n} edit steps: {why}, and Cubase did not report a final state for it: it may still "
                    "run steps or may have run some. Further writes are refused until Cubase reports the batch "
                    "finished; check the project (Edit > History)", {"batch": fenced}) from None
            self._unfence(op_id)  # a validated terminal record of exactly this batch (see _reconcile)
            if r.get("state") != "completed":
                ran = "an unknown number" if r.get("dispatched") is None else r.get("dispatched")
                note = " (it never reached the script)" if r.get("before_start") else ""
                raise CubaseError(f"batch of edits {r.get('state')}{note}: {why}; {ran} of {n} steps were "
                                  "dispatched, the steps after them were not run", {"batch": r}) from None
            r = {**r, "late_reply": True, "after": why}  # finished; its reply was lost, late or not sent
        else:
            if not self._terminal(r, op_id, boot) or r.get("state") != "completed":
                raise OutcomeUnknown("batch of edits: Cubase's reply does not match the batch; writes are refused "
                                     "until it reports the batch finished",
                                     {"batch": self._fence(op_id, n, boot, "mismatching reply")})
        now = time.monotonic()
        for st in steps[: int(r.get("dispatched") or 0)]:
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
            end = time.monotonic() + 1.0
            while time.monotonic() < end:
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
