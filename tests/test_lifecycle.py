"""Operation life cycle and wire protocol (review PR 2): batch deadlines, cancellation and unknown outcomes,
session/protocol checks, request ids and nonces, SysEx framing limits, note cancellation, automation streams."""
import json
import re
import shutil
import subprocess
import threading
import time

import pytest

from neocp import protocol as P
from neocp.bridge import (CubaseBridge, CubaseError, OutcomeUnknown, ScriptRestarted, Stream, _Pending)
from neocp.link import Link

from conftest import SCRIPT


class NullLink(Link):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.notes = []

    def send_sysex(self, data):
        self.sent.append(data)

    def send_cc(self, channel, cc, value):
        pass

    def send_note(self, kind, channel, note, velocity):
        self.notes.append((time.perf_counter(), kind, note))

    def send_notes_raw(self, kind, channel, a, b=0):
        self.notes.append((time.perf_counter(), kind, a))


def frames(obj, mtype=P.TYPE_RESPONSE, mid=7, chunk=P.CHUNK):
    return [P.parse_frame(f) for f in P.encode(mtype, mid, obj, chunk=chunk)]


# ---------------------------------------------------------------- framing (M-07)
def test_reassembler_rejects_bad_headers_before_storing():
    r = P.Reassembler()
    assert r.feed(P.Frame(2, 1, 0, 0, b"{}")) is None          # total 0
    assert r.feed(P.Frame(2, 1, 3, 2, b"{}")) is None          # seq >= total
    assert r.feed(P.Frame(2, 1, 0, P.MAX_CHUNKS + 1, b"{")) is None
    assert r.feed(P.Frame(2, 1, 0, 2, b"x" * (P.CHUNK + 1))) is None
    assert r.dropped == 4 and not r._parts


def test_reassembler_duplicates_reorder_and_conflicting_totals():
    obj = {"x": "y" * 50}
    fr = frames(obj, chunk=16)
    r = P.Reassembler()
    out = None
    assert len(fr) > 2
    for f in [fr[0]] + fr[1:][::-1]:           # later chunks reordered (seq 0 always starts a message)
        if out is None:
            out = r.feed(f)
        if out is None:
            assert r.feed(f) is None           # duplicate chunk: ignored
    assert out == (P.TYPE_RESPONSE, 7, obj)
    # a frame with another total under the same key abandons the old message instead of mixing them
    r.feed(P.Frame(2, 9, 1, 3, b'"a'))
    assert r.feed(P.Frame(2, 9, 0, 1, b'{"k":1}')) == (2, 9, {"k": 1})


def test_reassembler_expires_partials_and_survives_bad_json():
    now = [0.0]
    r = P.Reassembler(clock=lambda: now[0])
    r.feed(P.Frame(2, 1, 0, 2, b'{"a":'))
    now[0] = P.PARTIAL_TTL_S + 1
    r.feed(P.Frame(2, 2, 0, 2, b"{"))           # triggers expiry of the old one
    assert (2, 1) not in r._parts
    assert r.feed(P.Frame(2, 3, 0, 1, b"{not json")) is None
    for i in range(P.MAX_PARTIALS + 5):         # bounded number of partial messages
        r.feed(P.Frame(2, 100 + i, 0, 2, b"{"))
    assert len(r._parts) <= P.MAX_PARTIALS


def test_encode_refuses_more_chunks_than_the_limit():
    with pytest.raises(ValueError):
        P.encode(P.TYPE_REQUEST, 1, {"s": "x" * (P.CHUNK * P.MAX_CHUNKS)})


# ---------------------------------------------------------------- ids and nonces (M-06)
def test_request_ids_skip_pending_quarantined_and_wrap_without_duplicates():
    b = CubaseBridge(NullLink())
    b._next_id = 0x3FFE
    b._pending[1] = _Pending(1, True)
    b._quarantine[2] = time.monotonic() + 60
    with b._lock:
        ids = [b._alloc_id() for _ in range(3)]
    assert ids == [0x3FFF, 3, 4] and 0 not in ids


def test_reply_with_another_nonce_is_not_taken_as_ours():
    b = CubaseBridge(NullLink())
    pend = _Pending(5, strict=True)
    b._pending[7] = pend
    for f in P.encode(P.TYPE_RESPONSE, 7, {"ok": True, "result": 1, "n": 4}):
        b._on_sysex(f)
    assert not pend.event.is_set()
    for f in P.encode(P.TYPE_RESPONSE, 7, {"ok": True, "result": 2, "n": 5}):
        b._on_sysex(f)
    assert pend.event.is_set() and pend.response["result"] == 2


def test_script_reload_fails_waiting_requests_at_once():
    b = CubaseBridge(NullLink())
    b.boot, b.connected = "old", True
    errors = []

    def wait():
        try:
            b.request("ping", timeout=5)
        except ScriptRestarted as e:
            errors.append(e)
    t = threading.Thread(target=wait)
    t.start()
    time.sleep(0.1)
    b._apply_event({"ev": "hello", "boot_id": "new"})
    t.join(2)
    assert errors and not b.connected


# ---------------------------------------------------------------- session and protocol (M-05, m-17)
def test_old_protocol_reads_but_refuses_writes(mock_bridge, monkeypatch):
    real = mock_bridge.request

    def old(op, timeout=5.0, **kw):
        r = real(op, timeout=timeout, **kw)
        if op == "hello":
            r = {**r, "protocol": 1}
            r.pop("capabilities", None)
        return r
    monkeypatch.setattr(mock_bridge, "request", old)
    mock_bridge.connect()
    assert mock_bridge.connected and not mock_bridge.compatible
    assert mock_bridge.request("ping")["pong"]
    with pytest.raises(CubaseError, match="reload_bridge_script"):
        mock_bridge.command("Edit", "Select None")
    with pytest.raises(CubaseError, match="protocol 1"):
        mock_bridge.set("transport.play", 0.0)
    with mock_bridge.allow_old_script():
        mock_bridge.command("Edit", "Select None")
    assert mock_bridge.link.query()["executed"][-1] == "Edit/Select None"


def test_incomplete_slot_table_is_an_error(mock_bridge, monkeypatch):
    real = mock_bridge.request

    def short(op, timeout=5.0, **kw):
        r = real(op, timeout=timeout, **kw)
        if op == "slots" and kw.get("offset", 0) > 0:
            return {**r, "slots": []}
        return r
    monkeypatch.setattr(mock_bridge, "request", short)
    with pytest.raises(CubaseError, match="incomplete slot table"):
        mock_bridge.connect()
    assert not mock_bridge.connected
    with pytest.raises(CubaseError, match="no confirmed session"):
        mock_bridge.command("Edit", "Select None")


def test_write_with_a_stale_boot_is_refused_by_the_script(mock_bridge):
    mock_bridge.boot = "some-earlier-load"
    with pytest.raises(CubaseError, match="stale session"):
        mock_bridge.request("cmd", category="Edit", command="Select None")
    assert mock_bridge.request("ping")["pong"]  # reads still answer


# ---------------------------------------------------------------- batches (B-02, M-08)
def test_batch_reports_dispatched_steps(mock_bridge):
    r = mock_bridge.seq([["c", "Edit", "Select None"], ["i"], ["c", "Edit", "Split at Cursor"]])
    assert r["state"] == "completed" and r["dispatched"] == r["steps"] == 3


def test_stalled_cubase_gives_unknown_outcome_and_blocks_writes_until_settled(mock_bridge, monkeypatch):
    import neocp.bridge as BR
    monkeypatch.setattr(BR, "SEQ_GRACE_S", 0.3)
    link = mock_bridge.link
    before = len(link.query()["executed"])
    link._w("idle 0")  # Cubase busy / modal dialog: nothing is processed
    time.sleep(0.05)
    with pytest.raises(OutcomeUnknown) as ei:
        mock_bridge.seq([["c", "Edit", "Select None"], ["c", "Edit", "Split at Cursor"]], timeout=0.5)
    assert ei.value.details["batch"]["state"] == "outcome_unknown"
    with pytest.raises(OutcomeUnknown):
        mock_bridge.command("Edit", "Select None")     # no write while the outcome is unknown
    time.sleep(0.3)                                    # the batch's host deadline passes while Cubase is stalled
    link._w("idle 1")
    time.sleep(0.2)
    how = mock_bridge.resolve_unknown()
    assert how["state"] == "expired" and how["dispatched"] == 0
    assert mock_bridge.unknown is None and mock_bridge.resolved[-1]["state"] == "expired"
    assert len(link.query()["executed"]) == before     # no step ran after the deadline
    mock_bridge.command("Edit", "Select None")         # writes resume


def test_timeout_cancels_the_running_batch_and_reports_progress(mock_bridge, monkeypatch):
    import neocp.bridge as BR
    monkeypatch.setattr(BR, "SEQ_GRACE_S", -9.7)        # the server gives up after 0.3 s of a 10 s deadline
    link = mock_bridge.link
    before = len(link.query()["executed"])
    steps = [["c", "Edit", "Select None"], ["i"]] * 300
    with pytest.raises(CubaseError, match="cancelled") as ei:
        mock_bridge.seq(steps, timeout=10.0)
    batch = ei.value.details["batch"]
    assert batch["state"] == "cancelled" and 0 < batch["dispatched"] < len(steps)
    time.sleep(0.3)
    ran = len(link.query()["executed"]) - before
    assert ran == (batch["dispatched"] + 1) // 2         # nothing ran after the cancellation
    assert mock_bridge.seq([["c", "Edit", "Select None"]])["state"] == "completed"


def test_host_exception_ends_the_batch_once_and_the_script_stays_usable(mock_bridge):
    link = mock_bridge.link
    link._w("fail Edit/Split at Cursor")
    with pytest.raises(CubaseError, match="raised") as ei:
        mock_bridge.seq([["c", "Edit", "Select None"], ["i"], ["c", "Edit", "Split at Cursor"], ["i"],
                         ["c", "Edit", "Select All"]])
    batch = ei.value.details["batch"]
    assert batch["state"] == "failed" and batch["dispatched"] == 3
    time.sleep(0.1)
    assert "Edit/Select All" not in link.query()["executed"]  # no step after the failure, no retry
    assert mock_bridge.request("ping")["pong"]
    assert mock_bridge.seq([["c", "Edit", "Select None"]])["state"] == "completed"


# ---------------------------------------------------------------- streams (M-16)
def test_stream_collects_failures_of_fire_and_forget_writes(mock_bridge):
    with mock_bridge.stream() as st:
        st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
        st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.6)
        errors = st.drain()
    assert len(errors) == 2 and "not available" in errors[0]


# ---------------------------------------------------------------- lock (M-04)
def test_tools_wait_for_the_operation_lock_even_before_a_bridge_exists(monkeypatch):
    from neocp import app
    from neocp.bridge import OP_LOCK
    from neocp import server as S
    monkeypatch.setattr(app, "_bridge", None)
    done = threading.Event()
    OP_LOCK.acquire()
    try:
        t = threading.Thread(target=lambda: (S.list_genre_profiles(), done.set()))
        t.start()
        assert not done.wait(0.3)
    finally:
        OP_LOCK.release()
    assert done.wait(3)


# ---------------------------------------------------------------- notes (M-13)
def test_stop_during_a_long_rest_sends_no_later_note():
    from neocp.performer import all_notes_off, play_notes
    link = NullLink()
    stop = threading.Event()
    notes = [{"pitch": 60, "start": 0, "duration": 0.5, "velocity": 100},
             {"pitch": 62, "start": 8, "duration": 0.5, "velocity": 100}]
    out = {}
    t = threading.Thread(target=lambda: out.update(play_notes(link, notes, 60.0, stop=stop)))
    t.start()
    time.sleep(0.8)
    stop.set()
    all_notes_off(link)
    t_stop = time.perf_counter()
    t.join(1.0)
    assert not t.is_alive() and out["stopped"] and out["notes_sent"] == 1
    assert not [n for n in link.notes if n[1] == "on" and n[0] > t_stop]


def test_stop_notes_reaches_a_playback_started_by_play_notes(mock_bridge):
    from neocp.tools import notes as N
    res = {}
    notes = [{"pitch": 60, "start": 0, "duration": 0.25, "velocity": 90},
             {"pitch": 64, "start": 16, "duration": 0.25, "velocity": 90}]
    t = threading.Thread(target=lambda: res.update(json.loads(N.play_notes(notes, bpm=120))))
    t.start()
    time.sleep(0.5)
    N.stop_notes()
    t.join(3)
    assert res["stopped"] and res["notes_sent"] == 1 and not N._active_stops


# ---------------------------------------------------------------- JSON fallback (m-12)
@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_fallback_json_parser_is_strict(mock_bridge):
    src = SCRIPT.read_text(encoding="utf-8")
    fn = re.search(r"^function jsonParseStrict\(s\) \{.*?^\}", src, re.S | re.M).group(0)
    js = fn + r"""
var cases = ['{"a":[1,2,{"b":"x\\u0041"}],"c":null,"d":true}', '"abc', '{"a":1', '{"a":1}x', '[1 2]',
             '{"a" 1}', '"\\q"', '', '{"a":1,}']
var out = cases.map(function (c) { try { return ['ok', jsonParseStrict(c)] } catch (e) { return ['err', String(e.message)] } })
console.log(JSON.stringify(out))
"""
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=10)
    out = json.loads(r.stdout)
    assert out[0] == ["ok", {"a": [1, 2, {"b": "xA"}], "c": None, "d": True}]
    assert all(kind == "err" for kind, _ in out[1:])


# ---------------------------------------------------------------- review round 1 of PR 24
# B-01: the deadline is checked before every host call, and a clock that goes back fails closed
def test_slow_host_call_crossing_the_deadline_stops_the_rest_of_the_cycle(mock_bridge):
    link = mock_bridge.link
    link._w("slow 600 Edit/Select All")
    before = len(link.query()["executed"])
    with pytest.raises(CubaseError, match="expired") as ei:
        mock_bridge.seq([["c", "Edit", "Select All"], ["c", "Edit", "Select None"], ["c", "Edit", "Unlock"]],
                        timeout=0.3)
    batch = ei.value.details["batch"]
    assert batch["state"] == "expired" and batch["dispatched"] == 1
    time.sleep(0.2)
    assert link.query()["executed"][before:] == ["Edit/Select All"]  # the other commands of the cycle did not run


def test_wall_clock_going_back_ends_the_batch(mock_bridge):
    link = mock_bridge.link
    err = {}

    def run():
        try:
            mock_bridge.seq([["c", "Edit", "Select None"], ["i"]] * 300, timeout=20.0)
        except CubaseError as e:
            err["e"] = e
    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.2)
    link._w("clock -5000")
    t.join(10)
    link._w("clock 0")
    assert "went backwards" in str(err["e"]) and err["e"].details["batch"]["state"] == "expired"


# B-02: the fence comes down only on a terminal record of exactly that batch
def _fenced(b):
    b._fence("9-abc", 3, b.boot, "test")
    return b


@pytest.mark.parametrize("answer", [
    None,
    {"op_id": "other", "state": "completed", "dispatched": 3},
    {"op_id": "9-abc", "state": "running", "dispatched": 1},
    {"op_id": "9-abc", "state": "forgotten", "dispatched": None},
    {"op_id": "9-abc", "state": "completed"},                     # no dispatched count
])
def test_fence_stays_without_a_matching_terminal_record(mock_bridge, monkeypatch, answer):
    from neocp.bridge import HostRefused
    _fenced(mock_bridge)
    real = mock_bridge.request

    def fake(op, timeout=5.0, **kw):
        if op == "seq_cancel":
            if answer is None:
                raise HostRefused("bad request")
            return {**answer, "boot": mock_bridge.boot}
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", fake)
    assert mock_bridge.resolve_unknown() is None and mock_bridge.unknown is not None
    with pytest.raises(OutcomeUnknown):
        mock_bridge.command("Edit", "Select None")


def test_cancel_before_the_batch_leaves_a_tombstone(mock_bridge):
    link = mock_bridge.link
    r = mock_bridge.request("seq_cancel", op_id="early-1")
    assert r["state"] == "cancelled" and r["before_start"] and r["dispatched"] == 0
    before = len(link.query()["executed"])
    with pytest.raises(CubaseError, match="cancelled before it arrived"):
        mock_bridge.request("seq", steps=[["c", "Edit", "Select None"]], op_id="early-1", deadline_ms=5000)
    time.sleep(0.1)
    assert len(link.query()["executed"]) == before
    mock_bridge.request("seq", steps=[["c", "Edit", "Select None"]], op_id="once-1", deadline_ms=5000)
    with pytest.raises(CubaseError, match="already used"):  # an op_id never runs twice
        mock_bridge.request("seq", steps=[["c", "Edit", "Select None"]], op_id="once-1", deadline_ms=5000)


def test_tombstone_settles_a_fence_as_never_run(mock_bridge):
    _fenced(mock_bridge)
    how = mock_bridge.resolve_unknown()
    assert how["state"] == "cancelled" and how["dispatched"] == 0 and "none of its steps ran" in how["note"]
    assert mock_bridge.unknown is None


def test_record_from_another_script_load_settles_without_a_step_count(mock_bridge):
    mock_bridge._fence("9-abc", 3, "an-earlier-load", "test")
    how = mock_bridge.resolve_unknown()
    assert how["state"] == "script_restarted" and how["dispatched"] is None and mock_bridge.unknown is None


# B-03: every exit after the first frame is reconciled or fenced
def _break_send(monkeypatch, b, when, exc, deliver=True):
    real = b.link.send_sysex
    state = {"done": False}

    def send(data):
        if not state["done"] and when(bytes(data)):
            state["done"] = True
            if deliver:
                real(data)
            raise exc
        real(data)
    monkeypatch.setattr(b.link, "send_sysex", send)


def test_send_failure_after_delivery_is_reconciled(mock_bridge, monkeypatch):
    _break_send(monkeypatch, mock_bridge, lambda d: b'"op":"seq"' in d, OSError("port lost"))
    r = mock_bridge.seq([["c", "Edit", "Select None"]])
    assert r["state"] == "completed" and r["late_reply"] and "port lost" in r["after"]
    assert mock_bridge.unknown is None


def test_send_failure_before_delivery_is_proven_harmless(mock_bridge, monkeypatch):
    _break_send(monkeypatch, mock_bridge, lambda d: b'"op":"seq"' in d, OSError("port lost"), deliver=False)
    with pytest.raises(CubaseError, match="never reached the script") as ei:
        mock_bridge.seq([["c", "Edit", "Select None"]])
    assert ei.value.details["batch"]["dispatched"] == 0 and mock_bridge.unknown is None


def test_interruption_keeps_the_fence_until_reconciled(mock_bridge, monkeypatch):
    _break_send(monkeypatch, mock_bridge, lambda d: b'"op":"seq"' in d, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        mock_bridge.seq([["c", "Edit", "Select None"]])
    assert mock_bridge.unknown is not None
    time.sleep(0.1)
    how = mock_bridge.resolve_unknown()
    assert how["state"] == "completed" and how["dispatched"] == 1 and mock_bridge.unknown is None


def test_failed_cancellation_keeps_the_fence(mock_bridge, monkeypatch):
    import neocp.bridge as BR
    monkeypatch.setattr(BR, "SEQ_GRACE_S", 0.2)
    mock_bridge.link._w("idle 0")
    time.sleep(0.05)
    _break_send(monkeypatch, mock_bridge, lambda d: b'"op":"seq_cancel"' in d, OSError("port lost"), deliver=False)
    with pytest.raises(OutcomeUnknown):
        mock_bridge.seq([["c", "Edit", "Select None"]], timeout=0.3)
    assert mock_bridge.unknown is not None
    mock_bridge.link._w("idle 1")


def test_script_reload_during_a_batch_reports_an_unknown_step_count(mock_bridge):
    err = {}

    def run():
        try:
            mock_bridge.seq([["c", "Edit", "Select None"], ["i"]] * 200, timeout=20.0)
        except CubaseError as e:
            err["e"] = e
    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.2)
    mock_bridge._apply_event({"ev": "hello", "boot_id": "a-new-load"})
    t.join(5)
    batch = err["e"].details["batch"]
    assert batch["state"] == "script_restarted" and batch["dispatched"] is None


# ---------------------------------------------------------------- review round 1 of PR 24: major and minor
# M-01: the host knows about running batches and refuses other writes meanwhile
def _long_batch(b, op_id, n=300):
    """Start a long batch in the script without waiting for it (as a server that died would have left it)."""
    out = {}

    def run():
        try:
            out["r"] = b.request("seq", steps=[["c", "Edit", "Select None"], ["i"]] * n, op_id=op_id,
                                 deadline_ms=20000, timeout=25)
        except CubaseError as e:
            out["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    time.sleep(0.2)
    return t, out


def test_script_refuses_other_writes_while_a_batch_runs(mock_bridge):
    t, out = _long_batch(mock_bridge, "busy-1")
    with pytest.raises(CubaseError, match="batch of edits is running"):
        mock_bridge.request("cmd", category="Edit", command="Select All")
    assert mock_bridge.request("ping")["pong"]                    # reads still answer
    mock_bridge.request("seq_cancel", op_id="busy-1")
    t.join(5)


def test_connect_adopts_and_cancels_a_batch_left_running(mock_bridge):
    t, out = _long_batch(mock_bridge, "left-1")
    mock_bridge.connect()                                         # a new session while the batch runs
    assert mock_bridge.unknown is None
    settled = mock_bridge.resolved[-1]
    assert settled["op_id"] == "left-1" and settled["state"] == "cancelled" and settled["dispatched"] > 0
    t.join(5)
    assert mock_bridge.seq([["c", "Edit", "Select None"]])["state"] == "completed"


def test_unreadable_batch_state_at_connect_keeps_writes_refused(mock_bridge, monkeypatch):
    real = mock_bridge.request
    broken = {"on": True}

    def fake(op, timeout=5.0, **kw):
        if op == "seq_status" and broken["on"]:
            raise CubaseError("no answer")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", fake)
    mock_bridge.connect()
    assert mock_bridge.connected and not mock_bridge.host_checked
    with pytest.raises(CubaseError, match="not established that no batch"):
        mock_bridge.command("Edit", "Select None")
    broken["on"] = False
    mock_bridge.command("Edit", "Select None")          # verified on the next write
    assert mock_bridge.host_checked


def test_play_notes_without_a_track_is_fenced_too(mock_bridge):
    from neocp.tools import notes as N
    mock_bridge._fence("9-abc", 3, mock_bridge.boot, "test")
    mock_bridge.resolve_unknown = lambda: None                   # Cubase does not answer about the batch
    res = json.loads(N.play_notes([{"pitch": 60, "start": 0, "duration": 0.25, "velocity": 90}], bpm=120))
    assert "not writing (play_notes)" in res["error"] and not mock_bridge.link.notes


# M-02: publication of the session is atomic with the reload check; confirmed writes are boot-scoped
def test_reload_right_before_publication_restarts_the_handshake(mock_bridge, monkeypatch):
    real = mock_bridge.refresh
    calls = []

    def refresh():
        real()
        calls.append(1)
        if len(calls) == 1:  # a reload announced after the last check, before the session is published
            mock_bridge._apply_event({"ev": "hello", "boot_id": mock_bridge.info.get("boot_id")})
    monkeypatch.setattr(mock_bridge, "refresh", refresh)
    mock_bridge.connect()
    assert len(calls) == 2 and mock_bridge.connected


def test_confirmed_writes_carry_the_session(mock_bridge):
    mock_bridge.boot = "some-earlier-load"
    with pytest.raises(CubaseError, match="stale session"):
        mock_bridge.set_and_wait("ch0.pan", 0.3)


# M-03: stream replies are matched by id and nonce; ids stay reserved while the stream is open
def test_stream_reply_needs_its_nonce_and_ids_stay_reserved(mock_bridge):
    b = mock_bridge
    with b.stream() as st:
        st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
        mid = st.ids[0]
        nonce = b._stream_ids[mid][1]
        for f in P.encode(P.TYPE_RESPONSE, mid, {"ok": False, "error": "foreign", "n": nonce + 1}):
            b._on_sysex(f)
        with b._lock:                               # long after the start: the id is still not handed out
            b._quarantine.clear()
            b._next_id = mid - 1
            assert b._alloc_id() != mid
        errors = st.drain()
    assert errors and "foreign" not in errors


def test_nonce_less_error_does_not_end_a_newer_request():
    b = CubaseBridge(NullLink())
    pend = _Pending(5, strict=True)
    b._pending[7] = pend
    for f in P.encode(P.TYPE_RESPONSE, 7, {"ok": False, "error": "old"}):
        b._on_sysex(f)
    assert not pend.event.is_set()


# M-04: a stream that ends by an exception is reconciled, or the fence goes up
def test_failed_stream_is_reconciled_before_cleanup(mock_bridge):
    with pytest.raises(RuntimeError):
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
            raise RuntimeError("automation step failed")
    assert st.settled and st.errors and mock_bridge.unknown is None


def test_stream_without_a_barrier_fences_writes(mock_bridge, monkeypatch):
    real = mock_bridge.request

    def fake(op, timeout=5.0, **kw):
        if op == "hello":
            raise CubaseError("no answer")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", fake)
    with pytest.raises(RuntimeError):
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
            raise RuntimeError("automation step failed")
    assert mock_bridge.unknown["kind"] == "stream"
    with pytest.raises(OutcomeUnknown):
        mock_bridge.command("Edit", "Select None")
    monkeypatch.setattr(mock_bridge, "request", real)
    assert mock_bridge.resolve_unknown()["state"] == "drained" and mock_bridge.unknown is None


# M-07: stop_notes during the preparation of a take: nothing is recorded
@pytest.mark.parametrize("phase", ["select", "tempo", "cursor"])
def test_stop_during_preparation_never_starts_recording(mock_bridge, monkeypatch, phase):
    from neocp.tools import notes as N
    b = mock_bridge
    writes = []
    real_set = b.set
    monkeypatch.setattr(b, "set", lambda k, v, **kw: (writes.append((k, v)), real_set(k, v, **kw))[1])
    if phase == "select":
        real_sel = N._select_index
        monkeypatch.setattr(N, "_select_index", lambda *a, **kw: (N.stop_notes(), real_sel(*a, **kw))[1])
    elif phase == "tempo":
        real_req = b.request
        monkeypatch.setattr(b, "request", lambda op, *a, **kw: (
            N.stop_notes() if op == "tempo" else None, real_req(op, *a, **kw))[1])
    else:
        real_loc = N._locate_verified
        monkeypatch.setattr(N, "_locate_verified", lambda *a, **kw: (real_loc(*a, **kw), N.stop_notes())[0])
    r = json.loads(N.record_notes_to_track("Keys", [{"pitch": "C4", "start": 0, "duration": 0.5, "velocity": 100}],
                                           speed=4.0))
    assert r["outcome"] == "cancelled" and r["notes_sent"] == 0 and "nothing was recorded" in r["problems"][0]
    assert ("transport.record", 1.0) not in writes and not b.link.notes
    assert b.value("ch2.rec") == 0.0 and not N._active_stops
    assert abs(float(b.transport.get("tempo")) - 120) < 0.01


# M-08: an incomplete message older than the TTL is never completed, even under the same id
def test_reassembler_expires_a_partial_completed_late_under_the_same_id():
    now = [0.0]
    r = P.Reassembler(clock=lambda: now[0])
    fr = frames({"x": "y" * 40}, chunk=16)
    r.feed(fr[0])
    now[0] = P.PARTIAL_TTL_S + 1
    out = None
    for f in fr[1:]:
        out = r.feed(f) or out
    assert out is None


def test_script_expires_a_partial_request_completed_late(mock_bridge):
    b = mock_bridge
    nonce = 424242
    payload = {"op": "ping", "n": nonce, "pad": "z" * 60}
    for late in (False, True):
        mid = 15000 + late
        pend = _Pending(nonce, strict=True)
        b._pending[mid] = pend
        msgs = P.encode(P.TYPE_REQUEST, mid, payload, chunk=16)
        b.link.send_sysex(msgs[0])
        if late:
            time.sleep(2.5)  # > PARTIAL_TTL_IDLES idle cycles of the mock (5 ms each)
        for m in msgs[1:]:
            b.link.send_sysex(m)
        assert pend.event.wait(1.0) is (not late)
        b._pending.pop(mid, None)


# m-01: no "writes allowed" after a failed health check
def test_connection_status_refuses_writes_after_a_failed_health_check(mock_bridge, monkeypatch):
    from neocp import server as S

    def boom():
        raise CubaseError("Cubase is still not answering")
    monkeypatch.setattr(mock_bridge, "ensure", boom)
    st = json.loads(S.connection_status())
    assert st["writes"].startswith("refused") and "not answering" in st["error"]


# m-02: one classification of requests, shared by the server and the script
def test_protocol_contract_matches_the_script():
    from pathlib import Path
    from neocp import bridge as BR
    contract = json.loads((Path(BR.__file__).parent / "data" / "protocol.json").read_text(encoding="utf-8"))
    ro, wo = set(contract["read_only_ops"]), set(contract["write_ops"])
    assert BR.READ_ONLY_OPS == ro and not ro & wo
    src = (Path(__file__).resolve().parent.parent / "midi_remote" / "NeoCP_Bridge.template.js").read_text(
        encoding="utf-8")
    body = src[src.index("var handlers = {"):]
    handlers = set(re.findall(r"^    (\w+): function", body, re.M))
    assert handlers == ro | wo, (handlers - ro - wo, (ro | wo) - handlers)
    built = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"^var READ_ONLY_OPS = (\{.*\})$", built, re.M)
    assert m and set(json.loads(m.group(1))) == ro


# ---------------------------------------------------------------- review round 2 of PR 24
def test_interrupted_cancellation_after_a_timeout_keeps_the_fence(mock_bridge, monkeypatch):
    """B-01: the fence is up before the reconciliation starts."""
    import neocp.bridge as BR
    monkeypatch.setattr(BR, "SEQ_GRACE_S", 0.2)
    mock_bridge.link._w("idle 0")
    time.sleep(0.05)
    _break_send(monkeypatch, mock_bridge, lambda d: b'"op":"seq_cancel"' in d, KeyboardInterrupt(), deliver=False)
    try:
        with pytest.raises(KeyboardInterrupt):
            mock_bridge.seq([["c", "Edit", "Select None"]], timeout=0.3)
        assert mock_bridge.unknown is not None
        monkeypatch.setattr(mock_bridge, "resolve_unknown", lambda: None)
        with pytest.raises(OutcomeUnknown):
            mock_bridge.command("Edit", "Select None")
    finally:
        mock_bridge.link._w("idle 1")


def _failing(b, monkeypatch, ops):
    real = b.request

    def fake(op, timeout=5.0, **kw):
        if op in ops:
            raise CubaseError(f"{op}: no answer")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(b, "request", fake)
    return real


def test_reconnect_keeps_the_identity_of_an_unresolved_batch(mock_bridge, monkeypatch):
    """B-02: a failing status read at connect never replaces a known unresolved batch, and an idle status
    settles only a generic fence, never that batch."""
    mock_bridge._fence("9-abc", 3, mock_bridge.boot, "test")
    ops = {"seq_status", "seq_cancel"}
    _failing(mock_bridge, monkeypatch, ops)
    mock_bridge.connect()
    assert mock_bridge.unknown["op_id"] == "9-abc"
    ops.discard("seq_status")                      # the script reports nothing running now
    assert mock_bridge.resolve_unknown() is None and mock_bridge.unknown["op_id"] == "9-abc"
    ops.discard("seq_cancel")                      # the batch itself is reconciled: a tombstone, never ran
    how = mock_bridge.resolve_unknown()
    assert how["state"] == "cancelled" and mock_bridge.resolved[-1]["op_id"] == "9-abc"


def test_malformed_status_does_not_settle_a_generic_fence(mock_bridge, monkeypatch):
    mock_bridge.unknown = {"op_id": None, "steps": None, "boot": mock_bridge.boot, "since": 0, "why": "test"}
    real = mock_bridge.request
    answers = iter([{"boot": mock_bridge.boot}, {"running": None}, {"running": {}, "boot": mock_bridge.boot},
                    {"running": None, "boot": mock_bridge.boot}])
    monkeypatch.setattr(mock_bridge, "request",
                        lambda op, timeout=5.0, **kw: next(answers) if op == "seq_status" else real(op, timeout, **kw))
    assert mock_bridge.resolve_unknown() is None          # no "running" field
    assert mock_bridge.resolve_unknown() is None          # no script load named
    assert mock_bridge.resolve_unknown() is None          # an empty running record is malformed, not idle
    assert mock_bridge.resolve_unknown()["state"] == "idle" and mock_bridge.unknown is None


def test_reconciliation_that_sees_another_script_load_invalidates_the_session(mock_bridge, monkeypatch):
    """M-01: after reconciling with another script load, writes wait for a new handshake."""
    mock_bridge._fence("9-abc", 3, mock_bridge.boot, "test")
    real = mock_bridge.request
    monkeypatch.setattr(mock_bridge, "request", lambda op, timeout=5.0, **kw: (
        {"op_id": "9-abc", "state": "cancelled", "dispatched": 0, "boot": "a-new-load"} if op == "seq_cancel"
        else real(op, timeout, **kw)))
    with pytest.raises(CubaseError, match="no confirmed session"):
        mock_bridge.command("Edit", "Select None")
    assert mock_bridge.unknown is None and not mock_bridge.connected


def test_stop_notes_cannot_slip_between_the_last_check_and_record(mock_bridge, monkeypatch):
    """M-02: a stop_notes that arrives while Record is being sent returns only after it was sent, and the take
    is then stopped and restored."""
    from neocp.tools import notes as N
    b = mock_bridge
    real_set = b.set
    seen = {}

    def set_(k, v, **kw):
        if k == "transport.record" and v == 1.0:
            t = threading.Thread(target=N.stop_notes)
            t.start()
            t.join(0.3)
            seen["stop_returned_before_record"] = not t.is_alive()
            seen["thread"] = t
            return real_set(k, v, **kw)  # the stop proceeds once the Record write is out
        return real_set(k, v, **kw)
    monkeypatch.setattr(b, "set", set_)
    r = json.loads(N.record_notes_to_track("Keys", [{"pitch": "C4", "start": 32, "duration": 0.5, "velocity": 100}],
                                           speed=4.0))
    seen["thread"].join(2)
    assert seen["stop_returned_before_record"] is False
    assert r["outcome"] == "cancelled" and r["notes_sent"] == 0 and r["recording_stopped"] is True


def test_script_expires_a_partial_across_a_stalled_host(mock_bridge):
    """M-04: no idle cycles while the host stalls, but elapsed time still expires the partial message."""
    b, link = mock_bridge, mock_bridge.link
    nonce, mid = 515151, 15100
    pend = _Pending(nonce, strict=True)
    b._pending[mid] = pend
    msgs = P.encode(P.TYPE_REQUEST, mid, {"op": "ping", "n": nonce, "pad": "z" * 60}, chunk=16)
    try:
        link.send_sysex(msgs[0])
        time.sleep(0.05)
        link._w("idle 0")
        link._w("clock 20000")          # 20 s pass while Cubase runs no idle callback
        time.sleep(0.05)
        link._w("idle 1")
        for m in msgs[1:]:
            link.send_sysex(m)
        assert pend.event.wait(1.0) is False
    finally:
        link._w("idle 1")
        b._pending.pop(mid, None)


def test_stream_that_cannot_be_reconciled_raises(mock_bridge, monkeypatch):
    """m-01: a normal exit without an established barrier raises; an error in flight keeps its identity."""
    real = _failing(mock_bridge, monkeypatch, {"hello"})
    with pytest.raises(OutcomeUnknown):
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
    mock_bridge.unknown = None
    with pytest.raises(CubaseError, match="refused a value") as ei:
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
            raise CubaseError("Cubase refused a value write")
    assert "did not confirm" in ei.value.details["stream_reconciliation"]
    monkeypatch.setattr(mock_bridge, "request", real)
    mock_bridge.unknown = None


# ---------------------------------------------------------------- review round 3 of PR 24
def test_interrupted_batch_state_read_at_connect_keeps_writes_refused(mock_bridge, monkeypatch):
    """B-01: writable only after the host's batch state was verified; an interruption leaves it unverified."""
    real = mock_bridge.request
    mode = {"interrupt": True}

    def fake(op, timeout=5.0, **kw):
        if op == "seq_status" and mode["interrupt"]:
            mode["interrupt"] = False
            raise KeyboardInterrupt()
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", fake)
    with pytest.raises(KeyboardInterrupt):
        mock_bridge.connect()
    assert not mock_bridge.host_checked
    sent = []
    monkeypatch.setattr(mock_bridge.link, "send_cc", lambda *a: sent.append(a))
    monkeypatch.setattr(mock_bridge, "_verify_host", lambda: False)  # the state still cannot be read
    with pytest.raises(CubaseError, match="not established"):
        mock_bridge.set("transport.cycle", 1.0)             # a tokenless NRPN write
    assert not sent


def test_connect_reconciles_an_earlier_op_and_still_finds_a_running_batch(mock_bridge):
    """B-01: settling an earlier unresolved operation does not skip the check for a batch running now."""
    mock_bridge._fence("9-abc", 3, mock_bridge.boot, "test")
    t, out = _long_batch(mock_bridge, "other-client-1")
    mock_bridge.connect()
    t.join(5)
    ops = {r["op_id"]: r["state"] for r in mock_bridge.resolved}
    assert ops.get("9-abc") == "cancelled" and ops.get("other-client-1") == "cancelled"
    assert mock_bridge.host_checked and mock_bridge.unknown is None


def test_empty_running_record_at_connect_is_not_idle(mock_bridge, monkeypatch):
    real = mock_bridge.request
    monkeypatch.setattr(mock_bridge, "request", lambda op, timeout=5.0, **kw: (
        {"running": {}, "boot": mock_bridge.info.get("boot_id")} if op == "seq_status" else real(op, timeout, **kw)))
    mock_bridge.connect()
    assert not mock_bridge.host_checked
    with pytest.raises(CubaseError, match="not established"):
        mock_bridge.command("Edit", "Select None")


def test_stream_barrier_from_another_load_invalidates_the_session(mock_bridge, monkeypatch):
    """M-01: no hello event arrived, but the barrier names another load: no NRPN write goes out afterwards."""
    real = mock_bridge.request
    monkeypatch.setattr(mock_bridge, "request", lambda op, timeout=5.0, **kw: (
        {"boot_id": "a-new-load"} if op == "hello" else real(op, timeout, **kw)))
    with pytest.raises(CubaseError, match="reloaded"):
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
    assert not mock_bridge.connected
    sent = []
    monkeypatch.setattr(mock_bridge.link, "send_cc", lambda *a: sent.append(a))
    with pytest.raises(CubaseError, match="no confirmed session"):
        mock_bridge.press("transport.stop")                  # the automation cleanup's Stop
    assert not sent


def test_write_automation_keeps_the_stream_reconciliation(mock_bridge, monkeypatch):
    """m-01: a failed stream whose barrier also failed shows the reconciliation problem in the tool's answer."""
    from neocp import server as S
    real = mock_bridge.request

    def fake(op, timeout=5.0, **kw):
        if op == "da_set":
            raise CubaseError("final value refused")
        if op == "hello":
            raise CubaseError("no answer")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(mock_bridge, "request", fake)
    r = json.loads(S.write_automation("Keys", "plugin:Compressor/Threshold", bars=0.25, shape="lfo",
                                      preroll_beats=0))
    assert "final value refused" in r["error"] and "did not confirm" in r["stream_reconciliation"]
    monkeypatch.setattr(mock_bridge, "request", real)
    mock_bridge.unknown = None


# ---------------------------------------------------------------- review round 4 of PR 24
def test_reconciliation_alone_never_allows_a_write_while_another_batch_runs(mock_bridge, monkeypatch):
    """B-01: an earlier operation reconciled late still needs a verified idle host before any write."""
    b = mock_bridge
    t, out = _long_batch(b, "other-2")                  # another client's batch, running now
    b._fence("9-abc", 3, b.boot, "test")
    b.host_checked = False
    real = b.request
    fails = {"left": 1}

    def fake(op, timeout=5.0, **kw):
        if op == "seq_cancel" and kw.get("op_id") == "9-abc" and fails["left"]:
            fails["left"] -= 1
            raise CubaseError("no answer")
        return real(op, timeout=timeout, **kw)
    monkeypatch.setattr(b, "request", fake)
    sent = []
    real_cc = b.link.send_cc
    monkeypatch.setattr(b.link, "send_cc", lambda *a: (sent.append(([r["op_id"] for r in b.resolved])),
                                                       real_cc(*a))[1])
    with pytest.raises(OutcomeUnknown):
        b.set("transport.cycle", 1.0)                   # reconciliation failed: nothing sent
    assert not sent and not b.host_checked
    b.set("transport.cycle", 1.0)                       # reconciled, then the running batch was found and ended
    t.join(5)
    assert sent and "9-abc" in sent[0] and "other-2" in sent[0] and b.host_checked


@pytest.mark.parametrize("answer", [{}, {"boot_id": None}, None])
def test_stream_barrier_without_a_script_load_keeps_writes_fenced(mock_bridge, monkeypatch, answer):
    """M-01: an answer that names no script load is not a restart: the stream stays fenced."""
    real = mock_bridge.request
    monkeypatch.setattr(mock_bridge, "request", lambda op, timeout=5.0, **kw: (
        answer if op == "hello" else real(op, timeout, **kw)))
    with pytest.raises(OutcomeUnknown):
        with mock_bridge.stream() as st:
            st.send("da_set_fast", root="no-such-root", object_id=1, tag=1, value=0.5)
    assert mock_bridge.unknown["kind"] == "stream" and mock_bridge.connected
    sent = []
    monkeypatch.setattr(mock_bridge.link, "send_cc", lambda *a: sent.append(a))
    with pytest.raises(OutcomeUnknown):
        mock_bridge.set("transport.cycle", 1.0)
    assert not sent
    mock_bridge.unknown = None


# ---------------------------------------------------------------- review round 5 of PR 24
def test_fence_settled_by_ensure_still_needs_a_verified_idle_host(mock_bridge, monkeypatch):
    """B-01: readiness is never cached across a fence. A fence settled on the normal MCP path (ensure() in
    bridge()) is followed by a fresh batch-state read before the tool writes."""
    from neocp import server as S
    b = mock_bridge
    assert b.host_checked
    t, out = _long_batch(b, "other-3")                  # another client's batch, running now
    b._fence("9-abc", 3, b.boot, "test")                 # e.g. an operation that lost its reply
    assert not b.host_checked
    real = b.link.send_sysex
    writes = []

    def spy(data):
        if b'"op":"cmd"' in bytes(data):               # what really goes out to Cubase
            writes.append([r["op_id"] for r in b.resolved])
        return real(data)
    monkeypatch.setattr(b.link, "send_sysex", spy)
    r = json.loads(S.execute_command("Edit", "Select None", observe=False))
    t.join(5)
    assert "error" not in r, r
    assert writes and "9-abc" in writes[0] and "other-3" in writes[0]   # the running batch ended first
    assert b.host_checked


def test_readiness_is_dropped_by_every_fence_and_by_a_timeout(mock_bridge):
    b = mock_bridge
    for set_fence in (lambda: b._fence("x-1", 1, b.boot, "t"),
                      lambda: b._fence_stream(Stream(b), "t"),
                      lambda: setattr(b, "unknown", {"op_id": None, "boot": b.boot})):
        b._unknown, b.host_checked = None, True
        set_fence()
        assert not b.host_checked
        b._unknown = None
    b.host_checked = True
    b.link._w("idle 0")                                  # Cubase stalls: the request times out
    try:
        with pytest.raises(CubaseError):
            b.request("ping", timeout=0.05)
    finally:
        b.link._w("idle 1")
    assert not b.host_checked


# ---------------------------------------------------------------- review round 6 of PR 24
def _cc_spy(monkeypatch, b):
    sent = []
    real = b.link.send_cc
    monkeypatch.setattr(b.link, "send_cc", lambda *a: (sent.append([r["op_id"] for r in b.resolved]), real(*a))[1])
    return sent


def _wait(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


@pytest.mark.parametrize("streamed", [False, True])
def test_busy_refusal_drops_readiness(mock_bridge, monkeypatch, streamed):
    """M-01: Cubase saying a batch runs is evidence: no NRPN write before the batch state is verified again."""
    b = mock_bridge
    t, out = _long_batch(b, "busy-2")
    assert b.host_checked
    if streamed:
        st_ctx = b.stream()
        st = st_ctx.__enter__()
        st.send("da_set_fast", root="selected", object_id=1, tag=1, value=0.5)
        assert _wait(lambda: st.errors) and "batch of edits is running" in st.errors[0]
    else:
        with pytest.raises(CubaseError, match="batch of edits is running"):
            b.request("cmd", category="Edit", command="Select None")
    assert not b.host_checked
    sent = _cc_spy(monkeypatch, b)
    b.set("transport.cycle", 1.0)                       # verified first: the running batch is ended
    t.join(5)
    assert sent and "busy-2" in sent[0]
    if streamed:
        st_ctx.__exit__(None, None, None)


@pytest.mark.parametrize("streamed", [False, True])
def test_stale_session_refusal_invalidates_the_session(mock_bridge, monkeypatch, streamed):
    b = mock_bridge
    real_boot, b.boot = b.boot, "some-earlier-load"
    if streamed:
        st_ctx = b.stream()
        st = st_ctx.__enter__()
        st.send("da_set_fast", root="selected", object_id=1, tag=1, value=0.5)
        assert _wait(lambda: st.errors) and "stale session" in st.errors[0]
    else:
        with pytest.raises(CubaseError, match="stale session"):
            b.request("cmd", category="Edit", command="Select None")
    assert not b.connected
    sent = _cc_spy(monkeypatch, b)
    with pytest.raises(CubaseError, match="no confirmed session"):
        b.set("transport.cycle", 1.0)
    assert not sent
    if streamed:
        st.settled = True
        st_ctx.__exit__(None, None, None)
    b.boot = real_boot
    b.connect()                                          # a new handshake makes it writable again
    b.set("transport.cycle", 1.0)
    assert sent
