"""Real-time note playback on the "NeoCP Notes" port.

Cubase's MIDI Remote API cannot write MIDI events into parts, so notes reach the
project the same way a keyboard player's would: they are played on a virtual
MIDI port into a record-armed track while Cubase records. Timing is scheduled
with ``perf_counter`` (sub-millisecond on desktop OSes) and can be tightened
afterwards with Cubase's Quantize.
"""
from __future__ import annotations

import heapq
import threading
import time
from typing import Dict, List, Optional

from .link import Link

# Held while a note is emitted and while all-notes-off is sent: a stop request (stop event set, then
# all_notes_off) can therefore never be followed by a note-on of a playback that had already passed its check.
EMIT_LOCK = threading.Lock()


def play_notes(link: Link, notes: List[Dict], bpm: float, channel: int = 0,
               start_delay: float = 0.0, stop: Optional[threading.Event] = None,
               t0: Optional[float] = None, progress: Optional[Dict] = None) -> Dict:
    """Play canonical notes (beats) at ``bpm``. Blocks until done. Returns stats.

    t0: absolute perf_counter() time of beat 0 (e.g. when Cubase was told to start); overrides start_delay.
    Events whose time already passed are sent immediately. progress (optional dict) is updated after every
    note-on with notes_sent, so a caller still knows what was emitted when sending fails later. stop is the
    cancellation token of this playback only; the result counts what was really sent (notes_sent) next to
    the planned notes, and stopped tells whether it was cancelled."""
    from . import validate as V
    spb = 60.0 / V.bpm("bpm", bpm)
    V.integer("channel", channel, 0, 15)
    events = []
    for i, n in enumerate(notes):
        ch = int(n.get("channel", channel))
        on = n["start"] * spb
        off = (n["start"] + n["duration"]) * spb
        heapq.heappush(events, (on, 1, i, "on", ch, n["pitch"], n["velocity"]))
        heapq.heappush(events, (off, 0, i, "off", ch, n["pitch"], 0))
    if t0 is None:
        t0 = time.perf_counter() + start_delay
    max_late = 0.0
    sounding = set()
    sent_on = 0
    stopped = False
    try:
        while events:
            if stop is not None and stop.is_set():
                stopped = True
                break
            when, _, _, kind, ch, pitch, vel = heapq.heappop(events)
            target = t0 + when
            while True:  # short sleeps so a stop request is seen within ~20 ms, even before a distant note
                if stop is not None and stop.is_set():
                    break
                left = target - time.perf_counter()
                if left <= 0:
                    break
                time.sleep(min(0.02, left - 0.002) if left > 0.004 else 0)
            with EMIT_LOCK:  # the stop check right before the emission, atomic with it
                if stop is not None and stop.is_set():
                    stopped = True
                    break
                max_late = max(max_late, time.perf_counter() - target)
                link.send_note(kind, ch, pitch, vel)
            if kind == "on":
                sent_on += 1
                sounding.add((ch, pitch))
                if progress is not None:
                    progress["notes_sent"] = sent_on
            else:
                sounding.discard((ch, pitch))
    finally:
        for ch, pitch in list(sounding):
            link.send_note("off", ch, pitch, 0)
    return {"notes": len(notes), "notes_sent": sent_on, "stopped": stopped, "duration_s": round(time.perf_counter() - t0, 3),
            "max_late_ms": round(max_late * 1000, 2)}


def all_notes_off(link: Link) -> None:
    with EMIT_LOCK:
        for ch in range(16):
            try:
                link.send_notes_raw("cc", ch, 123, 0)
                link.send_notes_raw("cc", ch, 64, 0)
            except Exception:
                return
