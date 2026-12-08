"""Shapes of the data that the clients return and the tools pass around.

They are TypedDicts: at run time these are plain dicts (JSON goes straight to the MCP client), the classes only
name the fields.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional, Union

try:
    from typing import TypedDict
except ImportError:  # pragma: no cover
    from typing_extensions import TypedDict


class Channel(TypedDict):
    """A mixer channel as Cubase reports it through DirectAccess."""
    id: int
    title: Optional[str]
    type: str                   # AudioChannel, GroupChannel, FXChannel, InputChannel, OutputChannel...
    selected: Optional[bool]    # None when the script could not tell


class BankChannel(TypedDict):
    """A channel of the MIDI Remote mixer bank (the script's mirror)."""
    index: int
    name: str


class PluginSlot(TypedDict, total=False):
    """An instrument or insert slot of a channel."""
    object_id: int
    kind: str                   # "instrument" | "effect"
    section: str                # Inserts, Strip, Modulators...
    title: str
    type: str
    plugin: Optional[str]       # loaded plug-in, None when the slot is empty


class Parameter(TypedDict, total=False):
    """A DirectAccess parameter value."""
    tag: int
    title: str
    value: float                # normalised 0..1
    display: str
    units: str


class _SlotEntry(TypedDict):
    """Fields every snapshot chain entry has."""
    position: int               # rack position (index over all plug-in slots of the channel), unique per snapshot
    section: Optional[str]
    slot_title: Optional[str]
    param_count: int
    complete: bool
    params: List[Parameter]


class ReadablePlugin(_SlotEntry):
    """A loaded plug-in whose parameters were read (complete=False when some could not be)."""
    plugin: str
    object_id: int


class UnreadablePlugin(_SlotEntry):
    """A loaded plug-in (name known) whose parameter object could not be reached: params is empty."""
    plugin: str
    object_id: None
    unreadable: Literal[True]


class UnknownSlot(_SlotEntry):
    """A slot whose content cannot be read: it may hold a plug-in, so the chain is never complete."""
    plugin: None
    object_id: None
    occupancy: Literal["unknown"]
    unreadable: Literal[True]


PluginState = Union[ReadablePlugin, UnreadablePlugin, UnknownSlot]


class Snapshot(TypedDict):
    """A saved plug-in chain (see neocp.tools.snapshots). format: 2 (files without it are format 1)."""
    format: int
    name: str
    track: str
    time: str
    chain: List[PluginState]


class TimelineMark(TypedDict, total=False):
    """Where an event of a voice report happens: file time, project time and project bar."""
    t_s: float
    tc: str
    project_tc: str
    bar: Optional[float]


JSON = Dict[str, Any]
