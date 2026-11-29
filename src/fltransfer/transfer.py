"""Copy channels and patterns from one project into another.

Nothing here touches a file on disk except save_new(), which refuses to
overwrite.  The destination Project is modified in memory only by inserting
events; none of its existing events are changed, and verify() proves that.

Layout facts this relies on (FL Studio 24.x and 25.x, see docs/FORMAT.md):

  head      version, tempo, ... then one (65, 224) pair per pattern that has
            notes, then three 226 events
  channels  one block per channel starting with 64 <iid>; iids are 0..n-1 in
            file order; the header's channel count equals n
  meta      pattern name/colour blocks starting with 65 sit after the first
            channel block
  tail      99 (arrangement), playlist, tracks, mixer
"""
from __future__ import annotations

import os
import struct
import sys
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from . import flp
from .flp import CH_LAYER_CHILD, LAYER, Event, FLPError, Project

CH_MIXER_TRACK = 104      # word: mixer insert the channel is routed to, 0 = master
CH_GROUP = 145            # dword: index into the channel filter groups (231)
HEAD_END = (226, 227)     # first events after the pattern note blocks

SAMPLER, PLUGIN, AUDIO_CLIP, AUTOMATION = 0, 2, 4, 5
COPYABLE = {SAMPLER: "sampler", AUDIO_CLIP: "audio clip", PLUGIN: "plugin"}
MIN_TARGET = (24,)
MIN_SOURCE = (20,)


class TransferError(FLPError):
    pass


MAX_PATTERN = 999


def check_pattern_range(first: int, count: int) -> None:
    if count < 1 or first < 1 or first + count - 1 > MAX_PATTERN:
        raise TransferError(f"从 Pattern #{first} 起追加 {count} 个 Pattern 会超出 FL 的编号范围（1–{MAX_PATTERN}）。")


def remap_notes(data: bytes, channels: dict[int, int], source_ppq: int, target_ppq: int) -> bytes:
    if len(data) % flp.NOTE_SIZE or min(source_ppq, target_ppq) <= 0:
        raise TransferError("音符记录或工程时间精度（PPQ）无效。")
    out = bytearray(data)
    for off in range(0, len(data), flp.NOTE_SIZE):
        pos, _, chan, length = struct.unpack_from("<IHHI", data, off)
        if chan not in channels:
            raise TransferError(f"音符引用的通道 #{chan} 没有对应的目标通道。")
        struct.pack_into("<H", out, off + 6, channels[chan])
        if source_ppq != target_ppq:
            pos = round(pos * target_ppq / source_ppq)
            length = max(1, round(length * target_ppq / source_ppq)) if length else 0
            if max(pos, length) > 0xffffffff:
                raise TransferError("按目标工程的时间精度换算后，音符位置或时值超出文件范围。")
            struct.pack_into("<I", out, off, pos)
            struct.pack_into("<I", out, off + 8, length)
    return bytes(out)


def _ver(p: Project) -> tuple[int, ...]:
    return flp._version_tuple(p.version.encode())


def _text(s: str) -> bytes:
    return s.encode("utf-16-le") + b"\0\0"


def empty_sampler_channel(iid: int, original: dict, *, unicode: bool = True) -> list[Event]:
    """A new native Sampler with the source channel's label and color."""
    name = original["name"] or f"通道 {original['iid']}"
    name_id = flp.PLUGIN_NAME if unicode else flp.CH_NAME_OLD
    name_data = (name + "\0").encode("utf-16-le" if unicode else "latin-1", "replace")
    events = [
        Event(flp.CH_NEW, struct.pack("<H", iid)),
        Event(flp.CH_TYPE, bytes([SAMPLER])),
        Event(name_id, name_data),
    ]
    if original["color"] is not None:
        events.append(Event(flp.CH_COLOR, bytes(original["color"]) + b"\0"))
    events.extend([
        Event(flp.CH_ENABLED, b"\x01"),
        Event(CH_MIXER_TRACK, struct.pack("<H", 0)),
        Event(CH_GROUP, struct.pack("<I", 0)),
    ])
    return events


def pattern_channel_order(channels: dict[int, dict], note_channels: Iterable[int], *,
                          midi_only: bool = False) -> list[int]:
    """Collect each needed channel once, placing children ahead of their Layers."""
    requested = sorted(set(note_channels))
    used = set(requested)
    layers = []
    for iid in requested:
        channel = channels.get(iid)
        if channel is None:
            raise TransferError(f"Pattern 的音符引用了不存在的通道 #{iid}。")
        if midi_only:
            continue
        kind = channel["type"]
        if kind == LAYER:
            layers.append(iid)
            label = channel["name"] or f"#{iid}"
            for child in channel["children"]:
                item = channels.get(child)
                if item is None:
                    raise TransferError(f"Layer「{label}」引用的子通道 #{child} 在来源工程里找不到。")
                if item["type"] not in COPYABLE:
                    name = item["name"] or f"#{child}"
                    raise TransferError(f"Layer「{label}」的子通道「{name}」无法带音源导入。")
                used.add(child)
        elif kind not in COPYABLE:
            raise TransferError(f"Pattern 用到的通道 #{iid} 类型为 {flp.CH_TYPES.get(kind, kind)}，"
                                "保留音源模式暂不支持。可以开启「Pattern 仅导入 MIDI」传送音符。")
    # FL processes child links as it reads a Layer, using positions in the receiving project.
    return sorted(used.difference(layers)) + layers


def copy_channel_block(events: list[Event], *, layer_links: dict[int, int] | None = None) -> list[Event]:
    """Copy a block with target IDs for active links and omit inactive source references."""
    block = []
    for event in events:
        if event.id != CH_LAYER_CHILD:
            block.append(Event(event.id, event.data))
        elif layer_links is not None:
            child = event.value
            if child not in layer_links:
                raise TransferError(f"Layer 的子通道 #{child} 没有对应的目标通道。")
            block.append(Event(event.id, struct.pack("<H", layer_links[child])))
    return block


@dataclass
class Layout:
    first_ch: int                      # index of the first 64, or of the tail
    tail: int                          # index of event 99 (end of channel area)
    channels: list[tuple[int, int, int]] = field(default_factory=list)   # iid, start, end
    meta: dict[int, tuple[int, int]] = field(default_factory=dict)       # pattern -> start, end
    notes: dict[int, tuple[int, int]] = field(default_factory=dict)      # pattern -> start, end
    head_end: int = 0                  # where new (65, 224) groups go
    groups: list[str] = field(default_factory=list)

    @classmethod
    def of(cls, p: Project, *, for_source: bool = False) -> "Layout":
        ev = p.events
        ids = [e.id for e in ev]
        if flp.ARR_NEW in ids:
            tail = ids.index(flp.ARR_NEW)
        elif for_source and p.format == 0 and (10,) <= _ver(p) < (13,):
            # Before multiple arrangements, FL wrote playlist items or tracks immediately
            # after the channels. An empty playlist can begin with its first track.
            tail = next((i for i, eid in enumerate(ids) if eid in (flp.PLAYLIST, flp.TRACK_DATA)), None)
            if tail is None or any(eid in (flp.CH_NEW, flp.PAT_NEW) for eid in ids[tail:]):
                raise TransferError("无法确定旧工程的通道边界，请在 FL 中另存为新的 .flp。")
        else:
            raise TransferError("缺少编排记录（99），无法确定工程的通道边界。请在 FL 中另存为新的 .flp。")
        first = ids.index(flp.CH_NEW) if flp.CH_NEW in ids[:tail] else tail
        lay = cls(first, tail)
        uni = p.unicode
        lay.groups = [e.text(uni) for e in ev[:first] if e.id == flp.GROUP_NAME]
        # head: pattern note groups
        lay.head_end = next((i for i in range(first) if ids[i] in HEAD_END), first)
        i = 0
        while i < lay.head_end:
            if ids[i] == flp.PAT_NEW:
                j = i + 1
                while j < lay.head_end and ids[j] != flp.PAT_NEW:
                    j += 1
                lay.notes[ev[i].value] = (i, j)
                i = j
            else:
                i += 1
        # channel area: channel blocks and pattern meta blocks
        i = first
        while i < tail:
            j = i + 1
            while j < tail and ids[j] not in (flp.CH_NEW, flp.PAT_NEW):
                j += 1
            if ids[i] == flp.CH_NEW:
                lay.channels.append((ev[i].value, i, j))
            elif ids[i] == flp.PAT_NEW:
                lay.meta[ev[i].value] = (i, j)
            else:
                raise TransferError(f"unexpected event {ids[i]} at the start of the channel area")
            i = j
        iids = [c[0] for c in lay.channels]
        if iids != list(range(len(iids))):
            raise TransferError(f"channel ids are not 0..n-1 in file order: {iids[:20]}")
        if p.n_channels != len(iids):
            raise TransferError(f"header says {p.n_channels} channels, file has {len(iids)}")
        if for_source:
            all_notes = sum(len(e.data) for e in ev if e.id == flp.PAT_NOTES)
            located = sum(len(e.data) for a, b in lay.notes.values() for e in ev[a:b] if e.id == flp.PAT_NOTES)
            if located != all_notes:
                raise TransferError("无法完整定位来源工程的 Pattern 音符。请在 FL 中另存为新的 .flp。")
        return lay

    def meta_insert(self) -> int:
        """Pattern meta blocks follow the first channel block."""
        if self.meta:
            return max(end for _, end in self.meta.values())
        if self.channels:
            return self.channels[0][2]
        return self.tail


@dataclass
class Report:
    channels: list[tuple[int, int, str]] = field(default_factory=list)   # src iid, new iid, name
    patterns: list[tuple[int, int, str, int]] = field(default_factory=list)  # src, new, name, notes
    reused: list[tuple[int, int, str]] = field(default_factory=list)     # src iid, dst iid, name
    warnings: list[str] = field(default_factory=list)
    missing_samples: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"新增通道 #{d}：{name}（来源 #{s}）" for s, d, name in self.channels]
        out += [f"复用已有通道 #{d}：{name}（来源 #{s}）" for s, d, name in self.reused]
        out += [f"新增 Pattern #{d}：{name or '（未命名）'}，{n} 个音符（来源 #{s}）" for s, d, name, n in self.patterns]
        out += [f"找不到采样文件：{m}" for m in self.missing_samples]
        out += [f"注意：{w}" for w in self.warnings]
        return out


class Transfer:
    """One copy operation from src into dst.  Use add_channels / add_patterns, then verify/save."""

    def __init__(self, src: Project, dst: Project, *, force: bool = False,
                 keep_routing: bool = False, src_path: str | None = None, midi_only: bool = False):
        self.src, self.dst = src, dst
        self.keep_routing = keep_routing
        self.midi_only = midi_only
        self.src_dir = os.path.dirname(os.path.abspath(src_path)) if src_path else None
        self.report = Report()
        self._original = [(e, e.id, e.data) for e in dst.events]
        self._original_count = dst.n_channels
        self._inserted: set[int] = set()        # id() of events this transfer added
        self._chan_map: dict[int, int] = {}     # src iid -> dst iid
        for label, p in (("source", src), ("target", dst)):
            problems = p.sanity()
            if problems:
                raise TransferError(f"{label} project fails the structure check: {problems[0]}")
        sv, dv = _ver(src), _ver(dst)
        if not force:
            if dv < MIN_TARGET:
                raise TransferError(f"target was saved by FL {dst.version}; only FL 24 and later are supported")
            if sv < MIN_SOURCE:
                raise TransferError(f"source was saved by FL {src.version}; only FL 20 and later are supported")
            if sv[:2] > dv[:2]:
                raise TransferError(
                    f"source (FL {src.version}) is newer than target (FL {dst.version}); "
                    "re-save the target in the newer FL first")
        if sv[:2] != dv[:2]:
            self.report.warnings.append(f"来源是 FL {src.version} 存的，目标是 FL {dst.version} 存的")
        if not (src.unicode and dst.unicode):
            raise TransferError("projects older than FL 11.5 are not supported")
        self.src_lay = Layout.of(src, for_source=True)
        self.src_channels = {c["iid"]: c for c in src.channels()}
        self.src_patterns = src.patterns()

    # ---- helpers ---------------------------------------------------------
    def _insert(self, index: int, events: list[Event]) -> None:
        self.dst.events[index:index] = events
        self._inserted.update(id(e) for e in events)

    def _dst_group_for(self, src_block: list[Event]) -> int:
        """Pick the target filter group: same name if it exists, else Unsorted, else 0."""
        dst_groups = Layout.of(self.dst).groups
        src_groups = self.src_lay.groups
        idx = next((e.value for e in src_block if e.id == CH_GROUP), 0)
        name = src_groups[idx] if idx < len(src_groups) else None
        for want in (name, "Unsorted"):
            if want in dst_groups:
                return dst_groups.index(want)
        return 0

    def _resolve_sample(self, path: str) -> str | None:
        """Absolute file path of a sample reference, or None if it cannot be resolved here."""
        if not path:
            return None
        if sys.platform == "darwin":
            return self._resolve_mac_sample(path)
        p = path
        if p.startswith("%"):
            return None  # FL variable such as %FLStudioFactoryData%: FL resolves it itself
        if not os.path.isabs(p) and self.src_dir:
            p = os.path.join(self.src_dir, p)
        return p

    def _resolve_mac_sample(self, path: str) -> str | None:
        from .export import _find_nearby, expand_fl_path

        expanded = expand_fl_path(path)
        if os.path.isfile(expanded) and os.path.isabs(expanded):
            return expanded
        if self.src_dir:
            if not os.path.isabs(expanded) and not PureWindowsPath(path).drive and not path.startswith("%"):
                expanded = os.path.join(self.src_dir, expanded)
                if os.path.isfile(expanded):
                    return expanded
            found = _find_nearby(self.src_dir, path, reject_ambiguous=True)
            if found:
                return str(found)
        return expanded if not path.startswith("%") else path.replace("\\", "/")

    # ---- channels --------------------------------------------------------
    def add_channel(self, src_iid: int) -> int:
        if src_iid in self._chan_map:
            return self._chan_map[src_iid]
        info = self.src_channels.get(src_iid)
        if info is None:
            raise TransferError(f"source has no channel #{src_iid}")
        if not self.midi_only and info["type"] not in COPYABLE:
            kind = flp.CH_TYPES.get(info["type"], str(info["type"]))
            raise TransferError(f"channel #{src_iid} {info['name']!r} is a {kind} channel; "
                                "only sampler, audio clip and plugin channels can be copied")
        return self._append_channel(src_iid)

    def _append_channel(self, src_iid: int) -> int:
        info = self.src_channels[src_iid]
        lay = Layout.of(self.dst)
        new_iid = len(lay.channels)
        if new_iid >= 0xffff:
            raise TransferError("目标工程没有足够的通道编号可用。")
        if self.midi_only:
            block = empty_sampler_channel(new_iid, info)
        else:
            _, start, end = next(c for c in self.src_lay.channels if c[0] == src_iid)
            layer_links = self._chan_map if info["type"] == LAYER else None
            block = copy_channel_block(self.src.events[start:end], layer_links=layer_links)
            group = self._dst_group_for(block)
            for e in block:
                if e.id == flp.CH_NEW:
                    e.data = struct.pack("<H", new_iid)
                elif e.id == CH_MIXER_TRACK and not self.keep_routing:
                    e.data = struct.pack("<H", 0)
                elif e.id == CH_GROUP:
                    e.data = struct.pack("<I", group)
                elif e.id == flp.SAMPLE_PATH:
                    path = e.text(True)
                    real = self._resolve_sample(path)
                    if real and real != path:
                        e.data = _text(real)
                    if real and not os.path.isfile(real):
                        self.report.missing_samples.append(real)
        self._insert(lay.tail, block)
        self.dst.n_channels += 1
        self._chan_map[src_iid] = new_iid
        self.report.channels.append((src_iid, new_iid, info["name"]))
        if not self.midi_only and info["type"] == PLUGIN:
            self.report.warnings.append(
                f"通道 {info['name']} 是插件（{info['internal']}），目标电脑上要装有这个插件")
        return new_iid

    def reuse_channel(self, src_iid: int, dst_iid: int) -> None:
        """Make notes of src channel play an existing target channel instead of copying it."""
        dst = {c["iid"]: c for c in self.dst.channels()}
        if dst_iid not in dst:
            raise TransferError(f"target has no channel #{dst_iid}")
        if src_iid not in self.src_channels:
            raise TransferError(f"source has no channel #{src_iid}")
        self._chan_map[src_iid] = dst_iid
        self.report.reused.append((src_iid, dst_iid, dst[dst_iid]["name"]))

    # ---- patterns --------------------------------------------------------
    def add_pattern(self, src_num: int) -> int:
        info = self.src_patterns.get(src_num)
        if info is None:
            raise TransferError(f"source has no pattern #{src_num}")
        if info["legacy"]:
            raise TransferError(f"pattern #{src_num} uses a pre-FL4 note layout")
        new_num = max((e.value for e in self.dst.events if e.id == flp.PAT_NEW), default=0) + 1
        check_pattern_range(new_num, 1)
        missing = info["channels"].difference(self._chan_map)
        ordered = pattern_channel_order(self.src_channels, missing, midi_only=self.midi_only)
        if self.dst.n_channels + sum(iid not in self._chan_map for iid in ordered) > 0xffff:
            raise TransferError("目标工程没有足够的通道编号可用。")
        for iid in ordered:
            if iid not in self._chan_map:
                self._append_channel(iid)
        lay = Layout.of(self.dst)
        head: list[Event] = []
        if src_num in self.src_lay.notes:
            a, b = self.src_lay.notes[src_num]
            for e in self.src.events[a:b]:
                if e.id == flp.PAT_NEW:
                    head.append(Event(e.id, struct.pack("<H", new_num)))
                elif e.id == flp.PAT_NOTES:
                    head.append(Event(e.id, remap_notes(e.data, self._chan_map, self.src.ppq, self.dst.ppq)))
                elif e.id == flp.PAT_CTRL and e.data:
                    self.report.warnings.append(
                        f"Pattern #{src_num} 里的事件自动化（{len(e.data) // 12} 个点）没有复制")
        meta: list[Event] = []
        taken = {d["name"] for d in self.dst.patterns().values() if d["name"]}
        name = info["name"]
        if src_num in self.src_lay.meta:
            a, b = self.src_lay.meta[src_num]
            for e in self.src.events[a:b]:
                if e.id == flp.PAT_NEW:
                    meta.append(Event(e.id, struct.pack("<H", new_num)))
                elif e.id == flp.PAT_NAME:
                    name = _unique(e.text(True), taken)
                    meta.append(Event(e.id, _text(name)))
                elif not self.midi_only or e.id == flp.PAT_COLOR:
                    meta.append(Event(e.id, e.data))
        # insert the later position first so the earlier index stays valid
        if meta:
            self._insert(lay.meta_insert(), meta)
        if head:
            self._insert(lay.head_end, head)
        self.report.patterns.append((src_num, new_num, name, info["notes"]))
        return new_num

    # ---- finishing ---------------------------------------------------------
    def verify(self) -> None:
        """Raise unless the result is the original target plus inserted events, and parses cleanly."""
        kept = [e for e in self.dst.events if id(e) not in self._inserted]
        if len(kept) != len(self._original) or any(
                e is not o or e.id != oid or e.data is not odata
                for e, (o, oid, odata) in zip(kept, self._original)):
            raise TransferError("internal error: original target events were disturbed")
        again = Project.parse(self.dst.dump())
        problems = again.sanity()
        if problems:
            raise TransferError(f"result fails the structure check: {problems[0]}")
        lay = Layout.of(again)
        if len(lay.channels) != self._original_count + len(self.report.channels):
            raise TransferError("internal error: channel count mismatch")
        n = len(lay.channels)
        for num, d in again.patterns().items():
            bad = [c for c in d["channels"] if c >= n]
            if bad:
                raise TransferError(f"pattern #{num} has notes for missing channels {bad}")

    def save_new(self, path) -> Path:
        path = Path(path)
        if path.exists():
            raise TransferError(f"refusing to overwrite {path}")
        self.verify()
        with tempfile.TemporaryDirectory(dir=path.parent, prefix=".fltransfer-") as stage:
            tmp = Path(stage) / "project.part"
            tmp.write_bytes(self.dst.dump())
            try:
                if os.name == "nt":
                    tmp.rename(path)     # Windows rename fails if another save claimed the name.
                else:
                    os.link(tmp, path)   # Publish the complete file without replacing an existing name.
            except FileExistsError as exc:
                raise TransferError(f"refusing to overwrite {path}") from exc
        return path


def _unique(name: str, taken: set[str]) -> str:
    if name not in taken:
        return name
    n = 2
    while f"{name} ({n})" in taken:
        n += 1
    return f"{name} ({n})"


def default_output(target_path) -> Path:
    """'Song.flp' -> 'Song (transfer).flp', then '(transfer 2)' and so on."""
    target = Path(target_path)
    out = target.with_name(f"{target.stem} (transfer){target.suffix}")
    n = 2
    while out.exists():
        out = target.with_name(f"{target.stem} (transfer {n}){target.suffix}")
        n += 1
    return out


def find_channel(p: Project, key: str) -> int:
    """'#3' selects by number, anything else by exact then case-insensitive name."""
    chans = p.channels()
    if key.startswith("#") and key[1:].isdigit():
        iid = int(key[1:])
        if any(c["iid"] == iid for c in chans):
            return iid
        raise TransferError(f"no channel {key}")
    for test in (lambda c: c["name"] == key, lambda c: c["name"].lower() == key.lower()):
        hits = [c["iid"] for c in chans if test(c)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise TransferError(f"{len(hits)} channels are named {key!r}; use #number: {hits}")
    raise TransferError(f"no channel named {key!r}")


def find_pattern(p: Project, key: str) -> int:
    pats = p.patterns()
    if key.startswith("#") and key[1:].isdigit():
        num = int(key[1:])
        if num in pats:
            return num
        raise TransferError(f"no pattern {key}")
    for test in (lambda d: d["name"] == key, lambda d: d["name"].lower() == key.lower()):
        hits = [n for n, d in pats.items() if test(d)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise TransferError(f"{len(hits)} patterns are named {key!r}; use #number: {hits}")
    raise TransferError(f"no pattern named {key!r}")
