"""MIDI transport between the MCP server and Cubase.

Three ports are used:

* ``NeoCP to Cubase``   – server -> Cubase (SysEx requests + NRPN value writes)
* ``NeoCP from Cubase`` – Cubase -> server (SysEx responses + state events)
* ``NeoCP Notes``       – server -> Cubase tracks (notes to play / record)

On macOS and Linux the ports are created as virtual ports automatically if they
do not exist. On Windows create them once with loopMIDI (same names).
"""
from __future__ import annotations

import logging
import sys
import threading
from typing import Callable, List, Optional

logger = logging.getLogger("neocp.link")



class Link:
    """Abstract MIDI link. Subclasses deliver raw SysEx (list of ints incl. F0/F7)."""

    def __init__(self) -> None:
        self.on_sysex: Optional[Callable[[List[int]], None]] = None
        self._lock = threading.Lock()

    # --- to override -------------------------------------------------------
    def send_sysex(self, data: List[int]) -> None:  # data includes F0 .. F7
        raise NotImplementedError

    def send_cc(self, channel: int, cc: int, value: int) -> None:
        raise NotImplementedError

    def send_note(self, kind: str, channel: int, note: int, velocity: int) -> None:
        """kind: 'on' | 'off' – sent on the notes port."""
        raise NotImplementedError

    def send_notes_raw(self, kind: str, channel: int, a: int, b: int = 0) -> None:
        """kind: 'cc' | 'pitchwheel' | 'program' on the notes port."""
        raise NotImplementedError

    def close(self) -> None:
        pass

    def describe(self) -> dict:
        return {}

    def _deliver(self, data: List[int]) -> None:
        cb = self.on_sysex
        if cb:
            try:
                cb(data)
            except Exception:  # pragma: no cover - defensive
                logger.exception("sysex handler failed")


def _find(names: List[str], wanted: str) -> Optional[str]:
    """The one port named `wanted`: an exact (case-insensitive) name wins; otherwise the name must be contained
    in exactly one port name (loopMIDI and ALSA add a number or a client prefix). Several matches are an
    error naming them, never a guess."""
    w = wanted.lower()
    exact = [n for n in names if n.lower() == w]
    if len(exact) == 1:
        return exact[0]
    hits = exact or [n for n in names if w in n.lower() or w.replace(" ", "_") in n.lower()]
    if len(set(hits)) > 1:
        raise RuntimeError(f"MIDI port name '{wanted}' is ambiguous: {sorted(set(hits))}. Rename the extra port "
                           "or set the NEOCP_PORT_* variable to the full name.")
    return hits[0] if hits else None


class MidoLink(Link):
    """Link implemented with mido + python-rtmidi."""

    def __init__(self) -> None:
        super().__init__()
        import mido  # imported lazily so tests run without rtmidi

        from . import config
        self._mido = mido
        self.port_names = config.port_names()
        virtual_ok = sys.platform != "win32"
        outs = mido.get_output_names()
        ins = mido.get_input_names()
        self.created_virtual = []
        self.out = self.inp = self.notes = None
        self.out_name = self.in_name = self.notes_name = None

        def open_out(name: str):
            found = _find(outs, name)
            if found:
                return mido.open_output(found), found
            if virtual_ok:
                self.created_virtual.append(name)
                return mido.open_output(name, virtual=True), name
            raise RuntimeError(
                f"MIDI port '{name}' not found. On Windows create it with loopMIDI "
                f"(https://www.tobias-erichsen.de/software/loopmidi.html). Available outputs: {outs}")

        def open_in(name: str):
            found = _find(ins, name)
            if found:
                return mido.open_input(found, callback=self._on_msg), found
            if virtual_ok:
                self.created_virtual.append(name)
                return mido.open_input(name, virtual=True, callback=self._on_msg), name
            raise RuntimeError(
                f"MIDI port '{name}' not found. On Windows create it with loopMIDI. Available inputs: {ins}")

        try:
            self.out, self.out_name = open_out(self.port_names["to_cubase"])
            self.inp, self.in_name = open_in(self.port_names["from_cubase"])
        except BaseException:
            self.close()  # a port opened before the failure is not left open
            raise
        try:
            self.notes, self.notes_name = open_out(self.port_names["notes"])
        except Exception as e:  # notes port is optional
            logger.warning("notes port unavailable: %s", e)
            self.notes, self.notes_name = None, None

    def _on_msg(self, msg) -> None:
        if msg.type == "sysex":
            self._deliver([0xF0, *msg.data, 0xF7])

    def send_sysex(self, data: List[int]) -> None:
        body = data[1:-1] if data and data[0] == 0xF0 else data
        with self._lock:
            self.out.send(self._mido.Message("sysex", data=body))

    def send_cc(self, channel: int, cc: int, value: int) -> None:
        with self._lock:
            self.out.send(self._mido.Message("control_change", channel=channel, control=cc, value=value))

    def send_note(self, kind: str, channel: int, note: int, velocity: int) -> None:
        if not self.notes:
            raise RuntimeError(f"notes port '{self.port_names['notes']}' is not available")
        t = "note_on" if kind == "on" else "note_off"
        self.notes.send(self._mido.Message(t, channel=channel, note=note, velocity=velocity))

    def send_notes_raw(self, kind: str, channel: int, a: int, b: int = 0) -> None:
        if not self.notes:
            raise RuntimeError(f"notes port '{self.port_names['notes']}' is not available")
        M = self._mido.Message
        if kind == "cc":
            self.notes.send(M("control_change", channel=channel, control=a, value=b))
        elif kind == "pitchwheel":
            self.notes.send(M("pitchwheel", channel=channel, pitch=a))
        elif kind == "program":
            self.notes.send(M("program_change", channel=channel, program=a))

    def describe(self) -> dict:
        return {"to_cubase": self.out_name, "from_cubase": self.in_name, "notes": self.notes_name,
                "virtual_ports_created": self.created_virtual}

    def close(self) -> None:
        for p in (self.out, self.inp, self.notes):
            try:
                if p:
                    p.close()
            except Exception:
                pass
        self.out = self.inp = self.notes = None
