"""Lossless event-level reader/writer for FL Studio project files.

An FLP is a "FLhd" header chunk followed by one "FLdt" chunk holding a flat
stream of events.  The event ID alone decides the payload size:

    0..63     one byte
    64..127   two bytes   (little endian)
    128..191  four bytes  (little endian)
    192..255  varint length + that many bytes

Everything is kept as raw bytes, so parse() -> dump() is byte-identical for
any file, including events this module knows nothing about.  .fst (channel
preset) and .fsc (score) files use the same container.

FL 25.2+ can write an extended event as 0xAC followed by a little-endian
32-bit ID.  Its top two bits select the same four payload sizes.  For example,
AC 01 01 00 C0 encodes the variable-length ID 0xC0000101. Consuming 0xC0 as
an ordinary event ID also reaches the next record in this example, but
cannot handle the fixed-width extended events used in other files.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path


class FLPError(ValueError):
    pass


# Event IDs used by this project. Names follow the community FLP notes.
CH_ENABLED = 0
CH_TYPE = 21
CH_ROUTED_TO = 22        # mixer insert, FL 20
CH_INSERT = 104           # mixer insert, FL 21 and later (word)
CH_NEW = 64
PAT_NEW = 65
CUR_PAT = 67
CH_LAYER_CHILD = 94
ARR_NEW = 99
CH_COLOR = 128
PAT_COLOR = 150
TEMPO = 156
CH_NAME_OLD = 192
PAT_NAME = 193
TITLE = 194
SAMPLE_PATH = 196
FL_VERSION = 199
PLUGIN_INTERNAL = 201
PLUGIN_NAME = 203
INSERT_NAME = 204
PLUGIN_PARAMS = 213
PAT_CTRL = 223
PAT_NOTES = 224
GROUP_NAME = 231
PLAYLIST = 233
INSERT_FLAGS = 236
TRACK_DATA = 238
ARR_NAME = 241

EXTENDED_EVENT = 0xAC
EXTENDED_EVENT_SINCE = (25, 2)
FL_VERSION_BANNER = 0xC0000101

LAYER = 3
CH_TYPES = {0: "sampler", 2: "plugin", LAYER: "layer", 4: "audio clip", 5: "automation"}
NOTE_SIZE = 24
NOTE_STRUCT = struct.Struct("<IHHIHHBBBBBBBB")
PATTERN_BASE = 20480


def _version_tuple(raw: bytes) -> tuple[int, ...]:
    out = []
    for part in raw.rstrip(b"\0").decode("ascii", "replace").split("."):
        if not part.isdigit():
            break
        out.append(int(part))
    return tuple(out)


def _fixed_size(event_id: int) -> int | None:
    size_class = event_id >> (30 if event_id > 0xff else 6)
    return 1 << size_class if size_class < 3 else None


@dataclass
class Event:
    id: int
    data: bytes
    offset: int | None = field(default=None, compare=False, repr=False)

    @property
    def value(self) -> int:
        """Integer value of a byte/word/dword event."""
        if _fixed_size(self.id) is None:
            raise FLPError(f"event {self.id} holds data, not an integer")
        return int.from_bytes(self.data, "little")

    def text(self, unicode: bool = True) -> str:
        if unicode:
            return self.data.decode("utf-16-le", "replace").rstrip("\0")
        return self.data.decode("latin-1").rstrip("\0")


@dataclass
class Project:
    format: int
    n_channels: int
    ppq: int
    events: list[Event] = field(default_factory=list)

    # ---- container -------------------------------------------------------
    @classmethod
    def parse(cls, raw: bytes) -> "Project":
        if raw[:4] != b"FLhd":
            raise FLPError("not an FL Studio file: missing FLhd")
        if len(raw) < 8:
            raise FLPError(f"FLhd header is incomplete ({len(raw)} bytes on disk)")
        (hlen,) = struct.unpack_from("<I", raw, 4)
        if hlen != 6:
            raise FLPError(f"unexpected header length {hlen}")
        if len(raw) < 8 + hlen + 8:
            raise FLPError(f"FLhd or FLdt header is incomplete ({len(raw)} bytes on disk)")
        fmt, nch, ppq = struct.unpack_from("<hHH", raw, 8)
        pos = 8 + hlen
        if raw[pos:pos + 4] != b"FLdt":
            raise FLPError("missing FLdt chunk")
        (dlen,) = struct.unpack_from("<I", raw, pos + 4)
        pos += 8
        end = pos + dlen
        if end != len(raw):
            raise FLPError(f"FLdt declares {dlen} data bytes, but the file contains {len(raw) - pos}")
        events: list[Event] = []
        version: tuple[int, ...] = ()
        while pos < end:
            offset = pos
            eid = raw[pos]
            pos += 1
            if eid == EXTENDED_EVENT and version >= EXTENDED_EVENT_SINCE:
                if end - pos < 4:
                    raise FLPError(f"incomplete extended event ID at byte {offset} (saved with FL {'.'.join(map(str, version))})")
                (eid,) = struct.unpack_from("<I", raw, pos)
                pos += 4
                if eid <= 0xff:
                    raise FLPError(f"invalid extended event ID {eid} at byte {offset} (saved with FL {'.'.join(map(str, version))})")
            size = _fixed_size(eid)
            if size is None:
                size = shift = 0
                while pos < end and shift < 35:
                    b = raw[pos]
                    pos += 1
                    size |= (b & 0x7F) << shift
                    shift += 7
                    if not b & 0x80:
                        break
                else:
                    saved_by = ".".join(map(str, version)) or "unknown"
                    raise FLPError(f"invalid length for event {eid} at byte {offset} (saved with FL {saved_by})")
            if pos + size > end:
                saved_by = ".".join(map(str, version)) or "unknown"
                raise FLPError(
                    f"event {eid} runs past the end of the file at byte {offset} "
                    f"(needs {size} bytes, {end - pos} available, saved with FL {saved_by})"
                )
            events.append(Event(eid, raw[pos:pos + size], offset=offset))
            if eid == FL_VERSION and not version:
                version = _version_tuple(events[-1].data)
            pos += size
        return cls(fmt, nch, ppq, events)

    @classmethod
    def load(cls, path) -> "Project":
        return cls.parse(Path(path).read_bytes())

    def dump(self) -> bytes:
        out = bytearray()
        for e in self.events:
            if e.id > 0xff:
                out.append(EXTENDED_EVENT)
                out += struct.pack("<I", e.id)
            else:
                out.append(e.id)
            if _fixed_size(e.id) is None:
                n = len(e.data)
                while True:
                    b = n & 0x7F
                    n >>= 7
                    out.append(b | (0x80 if n else 0))
                    if not n:
                        break
            out += e.data
        head = b"FLhd" + struct.pack("<IhHH", 6, self.format, self.n_channels, self.ppq)
        return head + b"FLdt" + struct.pack("<I", len(out)) + bytes(out)

    # ---- read-only views ---------------------------------------------------
    @property
    def version(self) -> str:
        for e in self.events:
            if e.id == FL_VERSION:
                return e.data.decode("ascii", "replace").rstrip("\0")
        return ""

    @property
    def unicode(self) -> bool:
        """FL 11.5 and later store text as UTF-16-LE."""
        v = _version_tuple(self.version.encode())
        return not v or v >= (11, 5)

    def sanity(self) -> list[str]:
        """Cheap structural checks; an empty list means nothing looks wrong."""
        problems = []
        if self.format == 0 and not self.ppq:
            problems.append("工程头里的时间精度（PPQ）为零。")
        if not self.events or self.events[0].id != FL_VERSION:
            problems.append("first event is not the FL version")
        version = self.version
        legacy_notes = version.startswith(("1.", "2.", "3."))
        for i, e in enumerate(self.events):
            size = _fixed_size(e.id)
            if size is not None and len(e.data) != size:
                problems.append(f"event #{i} id {e.id} has {len(e.data)} payload bytes, expected {size}")
            if e.id == PAT_NOTES and len(e.data) % NOTE_SIZE and not legacy_notes:
                location = f"，文件偏移 {e.offset}" if e.offset is not None else ""
                problems.append(f"音符块长度异常（FL {version or '未知'}，记录 #{i}，ID {PAT_NOTES}{location}）。"
                                f"读到 {len(e.data)} 字节，预期为 {NOTE_SIZE} 的倍数。")
        # A short preamble can put several real channel blocks in the first 40 events.
        head = self.events[:40]
        first_channel = next((i for i, e in enumerate(head) if e.id == CH_NEW), len(head))
        if sum(e.id == CH_ENABLED for e in head[:first_channel]) > 3:
            problems.append(f"many channel events before the first channel: stream drift? (saved with FL {self.version})")
        return problems

    def channels(self) -> list[dict]:
        """One dict per channel rack entry, in file order."""
        out: list[dict] = []
        cur = None
        uni = self.unicode
        for i, e in enumerate(self.events):
            if e.id == CH_NEW:
                cur = {"iid": e.value, "start": i, "end": i + 1, "type": None,
                       "name": "", "internal": "", "sample": "", "insert": None, "color": None, "children": []}
                out.append(cur)
                continue
            if cur is None:
                continue
            if e.id in (ARR_NEW, PLAYLIST, TRACK_DATA, INSERT_FLAGS, PAT_NEW, CUR_PAT):
                cur = None
                continue
            cur["end"] = i + 1
            if e.id == CH_TYPE:
                cur["type"] = e.value
            elif e.id == CH_LAYER_CHILD and cur["type"] == LAYER:
                cur["children"].append(e.value)
            elif e.id == CH_COLOR:
                cur["color"] = tuple(e.data[:3])        # red, green, blue
            elif e.id in (CH_ROUTED_TO, CH_INSERT):
                cur["insert"] = int.from_bytes(e.data, "little", signed=True)
            elif e.id in (PLUGIN_NAME, CH_NAME_OLD) and not cur["name"]:
                cur["name"] = e.text(uni)
            elif e.id == PLUGIN_INTERNAL:
                cur["internal"] = e.text(uni)
            elif e.id == SAMPLE_PATH:
                cur["sample"] = e.text(uni)
        return out

    def patterns(self) -> dict[int, dict]:
        """Pattern number -> name, note count and the channel iids it plays."""
        out: dict[int, dict] = {}
        cur = None
        uni = self.unicode
        for e in self.events:
            if e.id == PAT_NEW:
                cur = out.setdefault(e.value, {"name": "", "notes": 0, "channels": set(),
                                               "length": 0, "ctrl_bytes": 0, "legacy": False,
                                               "color": None})
            elif e.id in (CH_NEW, ARR_NEW, PLAYLIST, TRACK_DATA, INSERT_FLAGS):
                cur = None
            elif cur is None:
                continue
            elif e.id == PAT_NAME:
                cur["name"] = e.text(uni)
            elif e.id == PAT_COLOR:
                cur["color"] = tuple(e.data[:3])
            elif e.id == PAT_NOTES:
                if len(e.data) % NOTE_SIZE:
                    cur["legacy"] = True  # pre-FL4 score layout, not handled
                    continue
                for off in range(0, len(e.data), NOTE_SIZE):
                    n = NOTE_STRUCT.unpack_from(e.data, off)
                    cur["notes"] += 1
                    cur["channels"].add(n[2])
                    cur["length"] = max(cur["length"], n[0] + n[3])
            elif e.id == PAT_CTRL:
                cur["ctrl_bytes"] += len(e.data)
        return out

    def playlist_blocks(self) -> list[int]:
        return [len(e.data) for e in self.events if e.id == PLAYLIST]
