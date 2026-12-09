"""SysEx / NRPN wire protocol shared with the MIDI Remote script.

SysEx frame (all bytes 7-bit except F0/F7)::

    F0 7D 43 4D <type> <id_hi> <id_lo> <seq_hi> <seq_lo> <tot_hi> <tot_lo> <ascii-json> F7

``type``: 0x01 request (server -> Cubase), 0x02 response, 0x03 event.
JSON is encoded with ``ensure_ascii`` so every payload byte is < 0x80.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

HEADER = (0x7D, 0x43, 0x4D)  # 0x7D = non-commercial manufacturer id, "CM"
TYPE_REQUEST = 0x01
TYPE_RESPONSE = 0x02
TYPE_EVENT = 0x03
CHUNK = 240
NRPN_MAX = 16383
# Framing limits, the same in the MIDI Remote script (MAX_CHUNKS_IN / MAX_CHUNKS_OUT there).
MAX_CHUNKS = 4096                 # chunks of one message (4096 * 240 bytes, about 1 MB)
MAX_PARTIALS = 64                 # messages being reassembled at the same time
PARTIAL_TTL_S = 15.0              # an incomplete message older than this is dropped


def encode(msg_type: int, msg_id: int, obj: Any, chunk: int = CHUNK) -> List[List[int]]:
    """Encode an object into a list of SysEx messages (each including F0..F7)."""
    try:  # the script's JSON.parse rejects NaN/Infinity tokens: never send them
        txt = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    except ValueError as e:
        raise ValueError(f"a request to Cubase holds a non-finite number (NaN/Infinity): {e}") from None
    data = txt.encode("ascii")
    total = max(1, (len(data) + chunk - 1) // chunk)
    if total > MAX_CHUNKS:
        raise ValueError("message too large")
    msg_id &= 0x3FFF
    out = []
    for seq in range(total):
        part = data[seq * chunk:(seq + 1) * chunk]
        out.append([0xF0, *HEADER, msg_type, (msg_id >> 7) & 0x7F, msg_id & 0x7F,
                    (seq >> 7) & 0x7F, seq & 0x7F, (total >> 7) & 0x7F, total & 0x7F, *part, 0xF7])
    return out


@dataclass
class Frame:
    msg_type: int
    msg_id: int
    seq: int
    total: int
    payload: bytes


def parse_frame(msg: Iterable[int]) -> Optional[Frame]:
    """Parse one SysEx message. Accepts data with or without F0/F7."""
    b = list(msg)
    if b and b[0] == 0xF0:
        b = b[1:]
    if b and b[-1] == 0xF7:
        b = b[:-1]
    if len(b) < 10 or tuple(b[:3]) != HEADER:
        return None
    return Frame(b[3], (b[4] << 7) | b[5], (b[6] << 7) | b[7], (b[8] << 7) | b[9], bytes(b[10:]))


class Reassembler:
    """Collect chunked frames into complete JSON messages.

    Policy (shared with the script): a header with total outside 1..MAX_CHUNKS or seq outside 0..total-1 is
    dropped before anything is stored; a frame whose total differs from the message being collected under the
    same (type, id), or a new seq 0, starts that message again (the peer restarted or reused the id); a
    duplicate chunk replaces nothing; incomplete messages expire after PARTIAL_TTL_S and at most MAX_PARTIALS
    are kept (the oldest is dropped). A message that is not ASCII JSON is dropped and counted in ``dropped``."""

    def __init__(self, clock=None) -> None:
        import time as _t
        self._clock = clock or _t.monotonic
        self._parts: Dict[Tuple[int, int], Dict[str, Any]] = {}
        self.dropped = 0

    def _expire(self, now: float) -> None:
        for k in [k for k, v in self._parts.items() if now - v["t"] > PARTIAL_TTL_S]:
            del self._parts[k]
            self.dropped += 1
        while len(self._parts) >= MAX_PARTIALS:
            oldest = min(self._parts, key=lambda k: self._parts[k]["t"])
            del self._parts[oldest]
            self.dropped += 1

    def feed(self, frame: Frame) -> Optional[Tuple[int, int, Any]]:
        if not (1 <= frame.total <= MAX_CHUNKS) or not (0 <= frame.seq < frame.total) or len(frame.payload) > CHUNK:
            self.dropped += 1
            return None
        now = self._clock()
        key = (frame.msg_type, frame.msg_id)
        buf = self._parts.get(key)
        if buf is not None and now - buf["t"] > PARTIAL_TTL_S:
            # too old to finish, checked on every chunk: a late chunk never completes an expired message
            del self._parts[key]
            self.dropped += 1
            buf = None
            if frame.seq != 0:
                return None
        if buf is None or frame.seq == 0 or buf["total"] != frame.total:
            if buf is None:
                self._expire(now)
            else:
                self.dropped += 1  # an unfinished message under this key is abandoned
            buf = self._parts[key] = {"total": frame.total, "chunks": {}, "t": now}
        buf["chunks"].setdefault(frame.seq, frame.payload)
        if len(buf["chunks"]) < frame.total:
            return None
        del self._parts[key]
        try:
            data = b"".join(buf["chunks"][i] for i in range(frame.total))
            return frame.msg_type, frame.msg_id, json.loads(data.decode("ascii"))
        except (KeyError, UnicodeDecodeError, ValueError):
            self.dropped += 1
            return None


def slot_address(slot_id: int) -> Tuple[int, int]:
    """Slot index -> (midi channel 0-15, nrpn number 0-16383)."""
    return (slot_id >> 14) & 0x0F, slot_id & 0x3FFF


def nrpn_messages(channel: int, nrpn: int, value: float) -> List[Tuple[int, int, int]]:
    """Return (channel, cc, value) tuples for a 14-bit NRPN write of a 0..1 value."""
    v = int(round(max(0.0, min(1.0, value)) * NRPN_MAX))
    return [
        (channel, 99, (nrpn >> 7) & 0x7F),
        (channel, 98, nrpn & 0x7F),
        (channel, 6, (v >> 7) & 0x7F),
        (channel, 38, v & 0x7F),
    ]
