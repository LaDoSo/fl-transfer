"""Write single-channel preset (.fst) and score (.fsc) files from a project.

FL Studio accepts both file types by drag and drop, which is what the live
window uses: nothing in the running project is touched by this tool, FL
itself adds the channel or the notes exactly as if the file came from its
own browser.

Both files use the project container with a different header format word:
16 for a score, 32 for a channel preset.  Their event lists, as written by
FL (checked against the factory library, see docs/FORMAT.md):

  score   199 159 [169] 28 [extended version banner] 37  65 <0>  224 <notes, channel field 0>
  preset  199 159 [169] 28 [extended version banner] 37  <one channel block starting at 64>

A preset may also carry patterns for the channels it brings (pattern_preset below).  FL then
adds the channels and the patterns in one go, which is how a pattern reaches a running FL
together with its instrument.  The note channel numbers in such a file are the positions the
new channels will get in the receiving project, so that project's channel count must be known.
"""
from __future__ import annotations

import hashlib
import os
import re
import struct
import sys
import tempfile
from pathlib import Path, PureWindowsPath

from . import flp
from .flp import Event, Project
from .transfer import (AUDIO_CLIP, LAYER, Layout, PLUGIN, SAMPLER, TransferError, check_pattern_range,
                       copy_channel_block, empty_sampler_channel, pattern_channel_order, remap_notes)

FORMAT_SCORE = 16
FORMAT_PRESET = 32
_PREAMBLE = (flp.FL_VERSION, 159, 169, 28, flp.FL_VERSION_BANNER, flp.CH_NAME_OLD, 37)


def _preamble(p: Project) -> list[Event]:
    """The leading version/build events of the project, as FL repeats them in preset files."""
    out = []
    for e in p.events:
        if e.id in _PREAMBLE:
            out.append(Event(e.id, e.data))
        elif e.id <= 0xff:
            break
    if not out or out[0].id != flp.FL_VERSION:
        raise TransferError("project does not start with a version event")
    return out


def score(p: Project, pattern: int, channel: int) -> bytes:
    """The notes one channel plays in one pattern, as an .fsc file."""
    lay = Layout.of(p, for_source=True)
    if pattern not in lay.notes:
        raise TransferError(f"pattern #{pattern} has no notes")
    a, b = lay.notes[pattern]
    picked = bytearray()
    for e in p.events[a:b]:
        if e.id != flp.PAT_NOTES:
            continue
        for off in range(0, len(e.data), flp.NOTE_SIZE):
            note = bytearray(e.data[off:off + flp.NOTE_SIZE])
            if struct.unpack_from("<H", note, 6)[0] == channel:
                struct.pack_into("<H", note, 6, 0)
                picked += note
    if not picked:
        raise TransferError(f"pattern #{pattern} has no notes for channel #{channel}")
    events = _preamble(p) + [Event(flp.PAT_NEW, struct.pack("<H", 0)), Event(flp.PAT_NOTES, bytes(picked))]
    return Project(FORMAT_SCORE, 1, p.ppq, events).dump()


def channel_preset(p: Project, iid: int, sample_path=None) -> bytes:
    """One channel with all its settings, as an .fst file.

    sample_path replaces the stored sample location; used when the project came from another
    computer and the file was found next to the project instead.
    """
    lay = Layout.of(p, for_source=True)
    hit = [c for c in lay.channels if c[0] == iid]
    if not hit:
        raise TransferError(f"no channel #{iid}")
    _, a, b = hit[0]
    kind = next((e.value for e in p.events[a:b] if e.id == flp.CH_TYPE), None)
    if kind not in (SAMPLER, AUDIO_CLIP, PLUGIN):
        raise TransferError(f"channel #{iid} is a {flp.CH_TYPES.get(kind, kind)} channel, which cannot be exported")
    block = copy_channel_block(p.events[a:b])
    if sample_path:                      # the stored path is dead, the file was found somewhere else
        for e in block:
            if e.id == flp.SAMPLE_PATH:
                e.data = (str(sample_path) + "\0").encode("utf-16-le" if p.unicode else "latin-1", "replace")
    return Project(FORMAT_PRESET, 1, p.ppq, _preamble(p) + block).dump()


def pattern_preset(p: Project, patterns: list[int], first_channel: int, first_pattern: int,
                   ppq: int | None = None, samples: dict | None = None, *,
                   midi_only: bool = False) -> tuple[bytes, list[int]]:
    """Patterns together with every channel they play, as one .fst file.

    first_channel is the number of channels the receiving project has now (the first new channel
    gets that position), first_pattern the first free pattern number there, ppq its resolution.
    samples maps a channel to the place its sample was found when the stored path is dead.
    Layers bring their linked child channels. midi_only creates one empty sampler per note channel.
    Returns the file and the source channels it carries, in the order FL will add them.
    """
    lay = Layout.of(p, for_source=True)
    info = p.patterns()
    for num in patterns:
        if num not in lay.notes or not info[num]["notes"] or info[num]["legacy"]:
            raise TransferError(f"pattern #{num} has no notes")
    channel_info = {c["iid"]: c for c in p.channels()}
    used = pattern_channel_order(channel_info, (c for num in patterns for c in info[num]["channels"]),
                                 midi_only=midi_only)
    if not used:
        raise TransferError("没有选中带音符的 Pattern。")
    check_pattern_range(first_pattern, len(patterns))
    if not 0 <= first_channel <= 0xffff - len(used):
        raise TransferError("目标工程没有足够的通道编号可用。")
    blocks = {c[0]: (c[1], c[2]) for c in lay.channels}
    place = {iid: first_channel + k for k, iid in enumerate(used)}
    events = _preamble(p)
    for iid in used:
        if iid not in blocks:
            raise TransferError(f"无法定位 Pattern 使用的通道 #{iid}。")
        if midi_only:
            events += empty_sampler_channel(iid, channel_info[iid], unicode=p.unicode)
            continue
        a, b = blocks[iid]
        layer_links = place if channel_info[iid]["type"] == LAYER else None
        block = copy_channel_block(p.events[a:b], layer_links=layer_links)
        if samples and samples.get(iid):
            for e in block:
                if e.id == flp.SAMPLE_PATH:
                    e.data = (str(samples[iid]) + "\0").encode("utf-16-le" if p.unicode else "latin-1", "replace")
        events += block
    target_ppq = p.ppq if ppq is None else ppq
    for k, num in enumerate(patterns):
        number = struct.pack("<H", first_pattern + k)
        a, b = lay.notes[num]
        raw = bytearray()
        for e in p.events[a:b]:
            if e.id == flp.PAT_NOTES:
                raw += remap_notes(e.data, place, p.ppq, target_ppq)
        events += [Event(flp.PAT_NEW, number), Event(flp.PAT_NOTES, bytes(raw))]
        if num in lay.meta:                                  # name, colour
            a, b = lay.meta[num]
            events += [
                Event(e.id, number if e.id == flp.PAT_NEW else e.data)
                for e in p.events[a:b]
                if not midi_only or e.id in (flp.PAT_NEW, flp.PAT_NAME, flp.PAT_COLOR)
            ]
    return Project(FORMAT_PRESET, 1, target_ppq, events).dump(), used


def write_pattern_preset(p: Project, project_path, patterns: list[int], first_channel: int,
                         first_pattern: int, ppq: int | None = None, *,
                         midi_only: bool = False) -> tuple[Path, int]:
    """Write pattern_preset() to the scratch folder. Returns the file and how many channels it adds."""
    chans = {c["iid"]: c for c in p.channels()}
    samples = {}
    if not midi_only:
        info = p.patterns()
        used = pattern_channel_order(chans, (c for num in patterns for c in info[num]["channels"]))
        for iid in used:
            samples[iid] = _preset_sample(p, project_path, iid, chans[iid]["sample"])
    raw, used = pattern_preset(p, patterns, first_channel, first_pattern, ppq, samples, midi_only=midi_only)
    # FL names the first new channel after the file, so the file carries that channel's name
    name = safe_name(chans[used[0]]["name"], f"Channel {used[0]}")
    return _write_drag_file(project_path, f"{name}.fst", raw), len(used)


def safe_name(name: str, fallback: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if hasattr(os.path, "isreserved") and os.path.isreserved(name.partition(".")[0].rstrip()):
        name = "_" + name
    return name[:64].rstrip(" .") or fallback


def drag_dir(project_path) -> Path:
    """Scratch folder for files handed to FL by drag and drop."""
    path = os.path.normcase(os.path.abspath(project_path))
    key = hashlib.sha256(os.fsencode(path)).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / "FLTransfer" / "exports" / key


def _write_drag_file(project_path, name: str, raw: bytes) -> Path:
    # Keep the visible name, with separate paths for different audio settings and note offsets.
    key = hashlib.sha256(raw).hexdigest()[:24]
    out = drag_dir(project_path) / key / name
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        if out.read_bytes() == raw:
            return out
    except FileNotFoundError:
        pass
    fd, tmp = tempfile.mkstemp(dir=out.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as pending:
            pending.write(raw)
        os.replace(tmp, out)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return out


def write_score(p: Project, project_path, pattern: int, channel: int) -> Path:
    pats, chans = p.patterns(), {c["iid"]: c for c in p.channels()}
    pname = safe_name(pats[pattern]["name"], f"Pattern {pattern}")
    cname = safe_name(chans[channel]["name"], f"Channel {channel}")
    return _write_drag_file(project_path, f"{pname} - {cname}.fsc", score(p, pattern, channel))


def write_preset(p: Project, project_path, iid: int) -> Path:
    chans = {c["iid"]: c for c in p.channels()}
    name = safe_name(chans[iid]["name"], f"Channel {iid}")
    found = _preset_sample(p, project_path, iid, chans[iid]["sample"])
    return _write_drag_file(project_path, f"{name}.fst", channel_preset(p, iid, found))


def _preset_sample(p: Project, project_path, iid: int, stored: str) -> Path | None:
    expanded = expand_fl_path(stored)
    if not expanded:
        return None
    if os.path.isabs(expanded) and os.path.isfile(expanded):
        return Path(expanded) if sys.platform == "darwin" and "\\" in stored else None
    return sample_file(p, project_path, iid, reject_ambiguous=True)


def sample_file(p: Project, project_path, iid: int, *, reject_ambiguous: bool = False) -> Path | None:
    """The audio file a sampler or audio clip channel plays, if it can be found on disk.

    Looks at the stored path first, then for a file of the same name in the project's own folder
    and its subfolders (projects moved from another computer usually keep their samples there).
    """
    chans = {c["iid"]: c for c in p.channels()}
    raw = chans[iid]["sample"]
    if not raw:
        return None
    path = expand_fl_path(raw)
    home = os.path.dirname(os.path.abspath(project_path))
    if not os.path.isabs(path) and not re.match(r"^[A-Za-z]:", path):
        path = os.path.join(home, path)
    if os.path.isfile(path):
        return Path(path)
    return _find_nearby(home, raw, reject_ambiguous=reject_ambiguous)


_nearby: dict[str, dict[str, list[Path]]] = {}


def _find_nearby(folder: str, stored: str, limit: int = 20000, *, reject_ambiguous: bool = False) -> Path | None:
    index = _nearby.get(folder)
    if index is None:
        index = {}
        seen = 0
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d.lower() != "backup"]
            for f in files:
                index.setdefault(f.casefold(), []).append(Path(root, f))
            seen += len(files)
            if seen > limit:
                break
        _nearby[folder] = index
    original = PureWindowsPath(stored)
    matches = [p for p in index.get(original.name.casefold(), ()) if p.is_file()]
    # A relocated kit often retains its last few directories, even when its drive changed.
    for depth, parent in enumerate(reversed(original.parts[:-1]), 2):
        if len(matches) < 2:
            break
        closer = [p for p in matches if len(p.parts) >= depth and p.parts[-depth].casefold() == parent.casefold()]
        if not closer:
            break
        matches = closer
    if len(matches) == 1:
        return matches[0]
    if matches and reject_ambiguous:
        raise TransferError(f"找到多份同名采样 {original.name}，无法确定来源工程使用哪一份。"
                            f"请在 FL 里重新定位采样并保存来源工程。\n{matches[0]}\n{matches[1]}")
    return None


def expand_fl_path(path: str, factory: str | None = None, user: str | None = None) -> str:
    """Replace FL's %FLStudioFactoryData% / %FLStudioUserData% prefixes with real folders."""
    if sys.platform == "darwin":
        path = path.replace("\\", "/")
    if not path.startswith("%"):
        return path
    if factory is None or user is None:
        f, u = _fl_dirs()
        factory, user = factory or f, user or u
    for var, real in (("%FLStudioFactoryData%", factory), ("%FLStudioUserData%", user)):
        if real and path.lower().startswith(var.lower()):
            return real.rstrip("\\/") + path[len(var):]
    return path


def fl_registry_paths(*names: str):
    """Yield Image-Line path values from per-user and machine-wide installations."""
    try:
        import winreg
    except ImportError:
        return
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Image-Line\Shared\Paths", 0, winreg.KEY_READ | view) as key:
                    for name in names:
                        try:
                            value, _ = winreg.QueryValueEx(key, name)
                        except OSError:
                            continue
                        if isinstance(value, str):
                            path = os.path.expandvars(value.strip().strip('"'))
                            if os.path.isabs(path):
                                yield name, os.path.normpath(path)
            except OSError:
                continue


def _fl_dirs() -> tuple[str | None, str | None]:
    if sys.platform == "darwin":
        from . import live, macos
        return macos.data_roots(live.find_fl())
    install = user = None
    for name, path in fl_registry_paths("Install path", "FL Studio", "Shared data"):
        if name == "Shared data":
            user = user or os.path.join(path, "FL Studio")
        elif not install:
            if os.path.isdir(path):
                install = path
            elif name == "FL Studio" and os.path.isfile(path):
                install = os.path.dirname(path)
        if install and user:
            break
    return install, user
