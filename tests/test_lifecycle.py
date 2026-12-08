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
from neocp.bridge import (CubaseBridge, CubaseError, OutcomeUnknown, ScriptRestarted, _Pending)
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
