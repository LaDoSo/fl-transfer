"""Hand a generated file to the FL Studio that is already running.

Starting FL64.exe with a file path while FL is open does not start a second copy: the running
instance takes the file.  Checked with FL 25.2.5:
  .fst  -> a new channel appears in the open project, named after the file
  .fst  -> a preset that also holds patterns adds those patterns too; their notes name the
           channel by its position in the open project, so the tool has to know how many
           channels that project has (see Target)
  .fsc  -> the notes go into the current pattern on a new channel called "ScoreTrack"
  .flp  -> replaces the open project (never sent from here)
  .wav  -> nothing happens (so samples are sent as a channel preset instead)
No mouse, keyboard or window focus is involved.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from zipfile import BadZipFile, ZipFile, ZipInfo

from . import __version__, flp, macos
from .export import fl_registry_paths
from .flp import FLPError, Project

SENDABLE = (".fst", ".fsc")
EXE_NAMES = ("FL64.exe", "FL.exe", "FL64 (scaled).exe", "FL (scaled).exe")
FL_NOT_RUNNING = "FL Studio 没有在运行。先在 FL 里打开目标工程，再发送。"
MULTIPLE_FL = "开着多个 FL Studio 窗口，发送时无法指定接收工程。请只保留目标工程所在的 FL 窗口，再发送。"
STATUS_FAIL_FAST_EXCEPTION = 0xC0000602


class LiveError(Exception):
    pass


class DeliveryUnconfirmed(LiveError):
    """The helper started, but its handoff could not be confirmed."""


def _process_image(pid: int) -> str | None:
    """Read the executable path for a window's process, including paths on other drives."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, wintypes.LPDWORD)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        length = wintypes.DWORD(len(path))
        if kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
            return path.value
        return None
    finally:
        kernel.CloseHandle(handle)


def is_fl_exe(path) -> bool:
    if sys.platform == "darwin":
        return macos.is_fl_app(path)
    return (isinstance(path, str) and os.path.isabs(path)
            and os.path.basename(path).casefold() in {name.casefold() for name in EXE_NAMES}
            and os.path.isfile(path))


def _exe_in(folder: str) -> str | None:
    for name in EXE_NAMES:
        exe = os.path.join(folder, name)
        if os.path.isfile(exe):
            return exe
    return None


def find_fl(pid: int | None = None) -> str | None:
    """Prefer the FL instance with the target project over any other installed version."""
    if sys.platform == "darwin":
        return macos.find_fl(pid, setting("fl_exe"))
    if not pid:
        windows = fl_windows()
        pid = windows[0][1] if windows else None
    if pid:
        running = _process_image(pid)
        if is_fl_exe(running):
            return running
    remembered = setting("fl_exe")
    if is_fl_exe(remembered):
        return remembered
    for _, path in fl_registry_paths("FL Studio", "Install path"):
        if is_fl_exe(path):
            return path
        exe = _exe_in(path)
        if exe:
            return exe
    for env in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if not base or not os.path.isabs(base):
            continue
        folder = os.path.join(base, "Image-Line")
        try:
            names = sorted(os.listdir(folder), reverse=True)
        except OSError:
            continue
        for name in names:
            exe = _exe_in(os.path.join(folder, name))
            if exe:
                return exe
    return None


_helpers: list = []         # the short-lived FL64 processes that carried a file to the running FL


def reap() -> None:
    """Let go of helper processes that have finished, so they do not linger as dead FL64 entries."""
    _helpers[:] = [p for p in _helpers if p.poll() is None]


def fl_running() -> int:
    """How many FL Studio processes are running (0 when unknown)."""
    if sys.platform == "darwin":
        return len(macos.running_fl())
    if sys.platform != "win32":
        return 0
    reap()
    try:
        shown = len({w[1] for w in fl_windows()})        # a helper or a finished process has no main window
        if shown:
            return shown
    except OSError:
        pass
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True,
                             errors="replace", creationflags=0x08000000).stdout
    except OSError:
        return 0
    names = {n.lower() for n in EXE_NAMES}
    return sum(1 for line in out.splitlines() if line.split(",")[0].strip('"').lower() in names)


def send(path, exe: str | None = None, require_running: bool = True, *,
         wait: bool = False, timeout: float = 120.0, on_wait=None,
         pattern_target: Target | None = None, on_exit=None) -> str:
    """Hand a preset to the running FL Studio. Returns the executable or app bundle used."""
    path = Path(path)
    if path.suffix.lower() not in SENDABLE:
        raise LiveError(f"只能发送 .fst 或 .fsc，不能发送 {path.suffix or path.name}")
    if not path.is_file():
        raise LiveError(f"文件不存在：{path}")
    if require_running and fl_running() == 0:
        raise LiveError(FL_NOT_RUNNING)
    exe = exe or find_fl()
    if not exe:
        if sys.platform == "darwin":
            raise LiveError(macos.FL_APP_PROMPT)
        raise LiveError("没有找到 FL Studio 程序。请在 FL Transfer 窗口点“发送到 FL”，按提示选择 FL64.exe 或 FL.exe。")
    command = [exe, str(path)]
    if sys.platform == "darwin":
        if not macos.is_fl_app(exe):
            raise LiveError(macos.FL_APP_PROMPT)
        running = macos.running_fl()
        if require_running and len(running) > 1:
            raise LiveError(MULTIPLE_FL)
        receivers = [pid for pid, app in running.items() if os.path.realpath(app) == os.path.realpath(exe)]
        if require_running and not receivers:
            raise LiveError(FL_NOT_RUNNING)
        if pattern_target and receivers != [pattern_target.pid]:
            raise LiveError("接收预设的 FL Studio 应用已切换，请重新选择目标工程。")
        command = ["/usr/bin/open", "-a", exe, str(path.resolve())]
    reap()
    if pattern_target:
        check_send_target(pattern_target, verify_file=True)
    proc = subprocess.Popen(command, close_fds=True)
    _helpers.append(proc)
    if sys.platform == "darwin":
        # Launch Services reports the handoff, while FL loads the preset asynchronously.
        mark_unsure(pattern_target.pid if pattern_target else None)
    if wait:
        limit = time.monotonic() + timeout
        while proc.poll() is None:
            if time.monotonic() >= limit:
                raise DeliveryUnconfirmed("FL 仍在加载或等待处理。请在 FL 中查看导入结果，再决定是否重试。")
            if on_wait:
                on_wait()
            time.sleep(0.05)
        code = proc.returncode
        if on_exit:
            on_exit(code)
        reap()
        if code:
            # FL 25.2.5 has handed off a Pattern successfully before its launcher hit
            # this COM exception. Only accept it with the same live project still open.
            if (sys.platform == "win32" and (code & 0xFFFFFFFF) == STATUS_FAIL_FAST_EXCEPTION
                    and require_running and pattern_target and path.suffix.lower() == ".fst" and is_fl_exe(exe)):
                try:
                    check_send_target(pattern_target)
                except LiveError as exc:
                    raise DeliveryUnconfirmed(f"FL 传送进程退出码为 {code}，暂时无法核对目标工程。"
                                              "请在 FL 中查看是否导入。") from exc
            else:
                raise DeliveryUnconfirmed(f"FL 传送进程退出码为 {code}。请在 FL 中查看是否导入。")
    return exe


# ---- the project open in FL -------------------------------------------------------------------
MAIN_CLASS = "TFruityLoopsMainForm"


def fl_windows() -> list[tuple[int, int, str]]:
    """(window, process id, title) of every FL Studio main window."""
    if sys.platform == "darwin":
        return macos.fl_windows()
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    found: list[tuple[int, int, str]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        cls = ctypes.create_unicode_buffer(64)
        u.GetClassNameW(hwnd, cls, 64)
        if cls.value == MAIN_CLASS and u.IsWindowVisible(hwnd):
            title = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, title, 512)
            pid = wintypes.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            found.append((hwnd, pid.value, title.value))
        return True

    u.EnumWindows(each, 0)
    return found


def pointer_fl_pid() -> int | None:
    """The FL instance under the mouse, including its editor child windows."""
    if sys.platform == "darwin":
        return macos.pointer_fl_pid()
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    pt = wintypes.POINT()
    if not u.GetCursorPos(ctypes.byref(pt)):
        return None
    u.WindowFromPoint.argtypes = [wintypes.POINT]
    u.WindowFromPoint.restype = wintypes.HWND
    hwnd = u.WindowFromPoint(pt)
    if not hwnd:
        return None
    pid = wintypes.DWORD()
    u.GetWindowThreadProcessId.argtypes = (wintypes.HWND, wintypes.LPDWORD)
    u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value if any(w[1] == pid.value for w in fl_windows()) else None


def pointer_over_fl() -> bool:
    return pointer_fl_pid() is not None


def title_project(title: str) -> str | None:
    """Get the name of the .flp or zipped project currently open in FL."""
    m = re.match(r"^(.+\.(?:flp|zip))\s+-\s+FL Studio", title, re.I)
    return m.group(1) if m else None


def pattern_window(pid: int | None = None, hwnd: int | None = None,
                   name: str | None = None) -> tuple[int, int, str]:
    """File handoff can be bound to a project only when a single FL window is open."""
    wins = fl_windows()
    if not wins:
        raise LiveError(FL_NOT_RUNNING)
    if len(wins) != 1:
        raise LiveError(MULTIPLE_FL)
    if sys.platform == "darwin" and not macos.accessibility():
        raise LiveError(macos.ACCESS_MESSAGE)
    window = wins[0]
    current = title_project(window[2])
    if (pid and window[1] != pid or hwnd and window[0] != hwnd or
            name is not None and (current is None or current.casefold() != name.casefold())):
        raise LiveError("FL 当前工程已切换或与所选文件不一致。请确认目标工程后再发送。")
    return window


def _memo_path() -> Path:
    return Path(tempfile.gettempdir()) / "FLTransfer" / "targets.json"


def _memo() -> dict:
    try:
        data = json.loads(_memo_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _memo_save(data: dict) -> None:
    try:
        _memo_path().parent.mkdir(parents=True, exist_ok=True)
        _memo_path().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _settings_path() -> Path:
    """Choices the user made (kept apart from the scratch folder, which cleaners may empty)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "FLTransfer" / "settings.json"
    base = os.environ.get("APPDATA")
    return (Path(base) if base else Path(tempfile.gettempdir())) / "FLTransfer" / "settings.json"


def _settings() -> dict:
    try:
        data = json.loads(_settings_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def setting(name: str, default=None):
    data = _settings()
    if name in data:
        return data[name]
    return _memo().get("settings", {}).get(name, default)      # where versions before 1.0 kept them


def set_setting(name: str, value) -> None:
    data = _settings()
    data[name] = value
    try:
        _settings_path().parent.mkdir(parents=True, exist_ok=True)
        _settings_path().write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


@dataclass
class KeyPostResult:
    key_down: bool | None = None
    key_up: bool | None = None
    errors: list[tuple[str, int]] = field(default_factory=list)
    method: str = "PostMessageW"


def post_key(hwnd: int, key: int, ctrl: bool = False) -> KeyPostResult:
    """Post a key and report whether Windows queued its press and release."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.windll.kernel32
    u.GetWindowThreadProcessId.argtypes = (wintypes.HWND, wintypes.LPDWORD)
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    u.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    result = KeyPostResult()

    def checked(name, function, *args):
        ctypes.set_last_error(0)
        value = function(*args)
        if not value:
            result.errors.append((name, ctypes.get_last_error()))
        return value

    tid = checked("GetWindowThreadProcessId", u.GetWindowThreadProcessId, hwnd, None)
    if not tid:
        return result
    me = k.GetCurrentThreadId()
    # FL reads the Ctrl state from its own input queue.
    attached = me != tid and checked("AttachThreadInput", u.AttachThreadInput, me, tid, True)
    if ctrl and me != tid and not attached:
        return result
    keyboard_changed = False
    try:
        state = (ctypes.c_ubyte * 256)()
        if checked("GetKeyboardState", u.GetKeyboardState, state):
            saved = bytes(state)
            if ctrl:
                state[0x11] |= 0x80
            else:
                for mod in (0x10, 0x11, 0x12):
                    state[mod] &= 0x7F
            keyboard_changed = bool(checked("SetKeyboardState", u.SetKeyboardState, state))
        if ctrl and not keyboard_changed:
            return result
        scan = u.MapVirtualKeyW(key, 0)
        result.key_down = bool(checked("PostMessageW(WM_KEYDOWN)", u.PostMessageW, hwnd, 0x0100, key,
                                       1 | (scan << 16)))
        time.sleep(0.15)
        result.key_up = bool(checked("PostMessageW(WM_KEYUP)", u.PostMessageW, hwnd, 0x0101, key,
                                     1 | (scan << 16) | (3 << 30)))
        time.sleep(0.15)
    finally:
        if keyboard_changed:
            checked("SetKeyboardState(restore)", u.SetKeyboardState, (ctypes.c_ubyte * 256)(*saved))
        if attached:
            checked("AttachThreadInput(detach)", u.AttachThreadInput, me, tid, False)
    return result


def _save_in_foreground(hwnd: int) -> KeyPostResult | None:
    """Use normal keyboard input when the verified FL window is in the foreground."""
    import ctypes
    from ctypes import wintypes

    windows = fl_windows()
    if len(windows) != 1 or windows[0][0] != hwnd:
        return None

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.GetForegroundWindow.restype = wintypes.HWND
    u.GetWindowThreadProcessId.argtypes = (wintypes.HWND, wintypes.LPDWORD)
    u.SetForegroundWindow.argtypes = (wintypes.HWND,)
    u.GetAsyncKeyState.argtypes = (ctypes.c_int,)
    u.GetAsyncKeyState.restype = wintypes.SHORT
    foreground = u.GetForegroundWindow()
    if foreground != hwnd:
        foreground_pid = wintypes.DWORD()
        if not foreground:
            return None
        u.GetWindowThreadProcessId(foreground, ctypes.byref(foreground_pid))
        if foreground_pid.value != os.getpid() or not u.SetForegroundWindow(hwnd):
            return None
        time.sleep(0.05)

    class KeyboardInput(ctypes.Structure):
        _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("extra", wintypes.WPARAM)]

    class MouseInput(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", wintypes.WPARAM)]

    class InputData(ctypes.Union):
        _fields_ = [("keyboard", KeyboardInput), ("mouse", MouseInput)]

    class Input(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("data", InputData)]

    control, save_key, keyup = 0x11, ord("S"), 0x0002
    sequence = (Input * 4)(
        *(Input(1, InputData(keyboard=KeyboardInput(key, 0, flags)))
          for key, flags in ((control, 0), (save_key, 0), (save_key, keyup), (control, keyup)))
    )
    u.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int)
    u.SendInput.restype = wintypes.UINT
    if fl_windows() != windows or fl_blocked(hwnd):
        raise LiveError("准备保存时 FL 当前工程或窗口状态已改变。请确认目标后再发送。")
    if any(u.GetAsyncKeyState(key) & 0x8000 for key in (control, save_key, 0x10, 0x12, 0x5B, 0x5C)):
        return None
    if u.GetForegroundWindow() != hwnd:
        return None
    ctypes.set_last_error(0)
    sent = u.SendInput(len(sequence), sequence, ctypes.sizeof(Input))
    if sent == len(sequence):
        return KeyPostResult(key_down=True, key_up=True, method="SendInput")
    error = ctypes.get_last_error()
    if not sent:
        result = post_key(hwnd, save_key, ctrl=True)
        result.errors.insert(0, ("SendInput", error))
        return result

    # Release any key pressed by a partially inserted shortcut without submitting a second save.
    releases = sequence[2:] if sent == 2 else sequence[3:]
    pending = (Input * len(releases))(*releases)
    ctypes.set_last_error(0)
    released = u.SendInput(len(pending), pending, ctypes.sizeof(Input))
    errors = [("SendInput", error)]
    if released != len(pending):
        errors.append(("SendInput(松开按键)", ctypes.get_last_error()))
    return KeyPostResult(sent >= 2, sent >= 3 or (sent == 2 and released > 0), errors, method="SendInput")


def press_save(hwnd: int) -> KeyPostResult:
    if sys.platform == "darwin":
        posted = macos.press_save(hwnd)
        return KeyPostResult(posted, posted, method="CGEventPostToPid")
    if sys.platform == "win32":
        result = _save_in_foreground(hwnd)
        if result is not None:
            return result
    return post_key(hwnd, ord("S"), ctrl=True)


def pending() -> bool:
    """True while FL is still taking a file that was sent (see wait_delivered)."""
    return any(proc.poll() is None for proc in _helpers)


def wait_delivered(timeout: float = 90.0) -> bool:
    """Wait until FL has taken every file sent so far.

    The helper process that carries a file stays alive until the running FL has finished
    loading it (plugins included), so its exit marks the moment the new channels exist.
    """
    limit = time.time() + timeout
    for proc in list(_helpers):
        try:
            proc.wait(max(0.1, limit - time.time()))
        except subprocess.TimeoutExpired:
            return False
    reap()
    return True


def show_pattern(number: int, target: TargetFile | None = None, *, on_wait=None) -> bool:
    """Make the running FL display a pattern, with the keys a user would press on the numeric keypad.

    1 to 9 pick that pattern directly; above that, 9 followed by "next pattern" presses.
    """
    if sys.platform != "win32" or number < 1 or number > 60:
        return False
    for key in [0x60 + min(number, 9)] + [0x6B] * max(0, number - 9):
        if on_wait:
            on_wait()
        try:
            hwnd = pattern_window(target.pid, target.hwnd, target.name)[0] if target else pattern_window()[0]
        except LiveError:
            return False
        if fl_blocked(hwnd):
            return False
        posted = post_key(hwnd, key)
        if not (posted.key_down and posted.key_up):
            return False
    return True


def fl_blocked(hwnd: int) -> bool:
    """True while FL's main window is disabled, which is how it looks with a message box or dialog up."""
    if sys.platform == "darwin":
        return macos.fl_blocked(hwnd)
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    u.IsWindow.argtypes = (wintypes.HWND,)
    u.IsWindowEnabled.argtypes = (wintypes.HWND,)
    return bool(u.IsWindow(hwnd)) and not u.IsWindowEnabled(hwnd)


class SaveUnconfirmed(LiveError):
    """FL Transfer did not see a new save at the expected path."""


last_save_log = ""


def _log_label() -> str:
    started = datetime.now().astimezone().isoformat(sep=" ", timespec="milliseconds")
    return f"[{started} PID {os.getpid()}]"


def start_send_log(source: str, method: str, count: int) -> None:
    windows = " / ".join(f"{title} (PID {pid})" for _, pid, title in fl_windows())
    record_send_log(
        f"{_log_label()} FL Transfer {__version__} {method}\n"
        f"来源工程 = {source}\n选择项数 = {count}\nFL 窗口 = {windows or '未找到'}",
        new=True,
    )


def record_send_log(text: str, *, new: bool = False) -> None:
    global last_save_log
    text = text.strip()
    last_save_log = text if new or not last_save_log else f"{last_save_log}\n{text}"
    _write_save_log(("\n" if new else "") + text)


def copyable_log() -> str:
    if last_save_log:
        return last_save_log
    path = _memo_path().with_name("save.log")
    try:
        with path.open("rb") as log:
            size = log.seek(0, os.SEEK_END)
            log.seek(max(0, size - 64 * 1024))
            tail = log.read().replace(b"\r\n", b"\n").rstrip()
            return tail.rsplit(b"\n\n", 1)[-1].decode("utf-8", "replace").strip()
    except OSError:
        return ""


def _write_save_log(text: str) -> None:
    path = _memo_path().with_name("save.log")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", errors="backslashreplace") as log:
            log.write(text + "\n")
    except OSError:
        pass


def _file_stamp(path: str) -> tuple[int, int]:
    stat = os.stat(path)
    return stat.st_mtime_ns, stat.st_size


def _zip_project_member(archive: ZipFile) -> ZipInfo:
    members = [entry for entry in archive.infolist()
               if not entry.is_dir() and Path(entry.filename).suffix.casefold() == ".flp"]
    if len(members) != 1:
        raise FLPError(f"ZIP 工程包内应有一份 .flp，实际找到 {len(members)} 份。")
    return members[0]


def _project_fingerprint(path: str) -> bytes | tuple[str, int, int]:
    """Identify the project data without reading the audio members of a ZIP."""
    if Path(path).suffix.casefold() == ".zip":
        try:
            with ZipFile(path) as archive:
                member = _zip_project_member(archive)
                return member.filename, member.file_size, member.CRC
        except (BadZipFile, EOFError, UnicodeError) as exc:
            raise FLPError(f"无法读取 ZIP 工程目录：{exc}") from exc
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").digest()


def _read_zip_project(path: str) -> Project:
    try:
        with ZipFile(path) as archive:
            member = _zip_project_member(archive)
            raw = archive.read(member)
    except (BadZipFile, EOFError, RuntimeError, UnicodeError, zlib.error) as exc:
        raise FLPError(f"无法读取 ZIP 工程包：{exc}") from exc
    try:
        return Project.parse(raw)
    except FLPError as exc:
        raise FLPError(f"ZIP 内的 {member.filename} 读取失败：{exc}") from exc


def _read_target_project(path: str) -> tuple[Project, tuple[int, int]]:
    stamp = _file_stamp(path)
    project = _read_zip_project(path) if Path(path).suffix.casefold() == ".zip" else Project.load(path)
    if project.format != 0 or not project.ppq:
        raise FLPError("目标文件没有有效的 FL Studio 工程头。")
    problems = project.sanity()
    if problems:
        raise FLPError(f"工程结构检查未通过：{problems[0]}")
    ids = sorted(c["iid"] for c in project.channels())
    if project.n_channels != len(ids) or ids != list(range(len(ids))):
        raise FLPError(f"目标工程通道表不完整（工程头 {project.n_channels}，读到 {len(ids)}）。")
    if _file_stamp(path) != stamp:
        raise OSError("读文件时目标工程仍在保存。")
    return project, stamp


def _mtime_text(stamp: tuple[int, int] | None) -> str:
    if stamp is None:
        return "未读到"
    ns, size = stamp
    try:
        time_text = datetime.fromtimestamp(ns / 1_000_000_000).astimezone().isoformat(sep=" ", timespec="milliseconds")
    except (OSError, OverflowError, ValueError):
        return f"{ns} ns, {size} 字节"
    return f"{time_text} ({ns} ns, {size} 字节)"


def record_project_read_failure(path: str, detail: str, *, target: bool = False, continue_log: bool = False) -> None:
    try:
        stamp = _file_stamp(path)
    except OSError:
        stamp = None
    name = "目标工程" if target else "来源工程"
    entry = (f"FL Transfer {__version__} 读取{name}失败\n"
             f"{name} = {path}\n文件修改时间 = {_mtime_text(stamp)}\n结果 = {detail}")
    if continue_log or not last_save_log.endswith(entry):
        record_send_log(f"{_log_label()} {entry}", new=not continue_log)


def save_in_fl(hwnd: int, path: str, timeout: float = 45.0, notice=None, patience: float = 180.0,
               *, on_wait=None, continue_log: bool = False) -> tuple[Project, tuple[int, int]]:
    """Have FL save the open project and wait until the file on disk is the new one.

    If FL answers the save with a message box (it does when the project holds notes that point
    at channels which do not exist), notice(text) is called once and the wait goes on for up to
    patience seconds, so the save can finish after the user has dismissed the box.
    """
    path = os.path.abspath(path)
    shortcut_name = "Command+S" if sys.platform == "darwin" else "Ctrl+S"
    submitted = "macOS 已提交" if sys.platform == "darwin" else "Windows 已入队"
    record_send_log(f"{_log_label()} FL Transfer {__version__} 自动保存\n目标工程 = {path}", new=not continue_log)
    before = None
    shortcut = None
    attempted = False
    outcome = "等待中断"
    try:
        if on_wait:
            on_wait()
        try:
            before = _file_stamp(path)
        except OSError as exc:
            raise LiveError(f"读不了目标工程 {path}：{exc}") from exc
        try:
            before_key = _project_fingerprint(path)
        except (OSError, FLPError):
            before_key = None  # A save can replace an incomplete or temporarily locked file.
        if on_wait:
            on_wait()
        latest = _file_stamp(path)
        if latest != before:
            before, before_key = latest, None
        if fl_blocked(hwnd):
            raise LiveError("FL 里开着一个对话框，现在没法让它保存。没有发送。\n请先在 FL 里把对话框处理掉，再发一次。")
        record_send_log(f"{_log_label()} 保存前修改时间 = {_mtime_text(before)}")
        attempted = True
        shortcut = press_save(hwnd)
        key_status = {None: "未提交", False: "提交失败", True: submitted}
        errors = "\n".join(f"{api} Windows 错误码 = {code}" for api, code in shortcut.errors)
        record_send_log(
            f"{_log_label()} {shortcut_name} 方式 = {shortcut.method}\n"
            f"{shortcut_name} 按下 = {key_status[shortcut.key_down]}\n"
            f"{shortcut_name} 松开 = {key_status[shortcut.key_up]}"
            + (f"\n{errors}" if errors else "")
        )
        if shortcut.key_down is not True:
            system = "macOS" if sys.platform == "darwin" else "Windows"
            raise SaveUnconfirmed(f"{system} 未提交 {shortcut_name}。\n{path}")
        saved = _wait_for_save(hwnd, path, before, before_key, timeout, notice, patience, on_wait)
        outcome = ("修改时间和大小相同，已核实工程内容有变化，工程读取成功"
                   if saved[1] == before else "检测到文件更新，工程读取成功")
        return saved
    except Exception as exc:
        outcome = str(exc).replace("\n", " / ") or type(exc).__name__
        raise
    finally:
        try:
            after = _file_stamp(path)
        except OSError:
            after = None
        if before is None or after is None:
            changed = "无法比较"
        else:
            changed = "是" if before[0] != after[0] else "否"
        if shortcut is None:
            if not attempted:
                record_send_log(f"{_log_label()} 保存前修改时间 = {_mtime_text(before)}")
            record_send_log(f"{shortcut_name} = {'未取得提交结果' if attempted else '未尝试'}")
        record_send_log(f"{_log_label()} 保存后修改时间 = {_mtime_text(after)}\n"
                        f"修改时间有变化 = {changed}\n结果 = {outcome}")


def _wait_for_save(hwnd: int, path: str, before: tuple[int, int], before_key,
                   timeout: float, notice, patience: float, on_wait) -> tuple[Project, tuple[int, int]]:
    name = os.path.basename(path)
    start = time.monotonic()
    limit = start + timeout
    told = answered = False
    read_problem = None
    observed_update = False
    next_probe = start
    while time.monotonic() < limit:
        if on_wait:
            on_wait()
        time.sleep(0.3)
        try:
            updated = _file_stamp(path)
            content_key = None
            if updated == before:
                blocked = fl_blocked(hwnd)
                if blocked and not told and time.monotonic() - start > 1.5:
                    told = True
                    limit = max(limit, start + patience)
                    if notice:
                        notice(f"FL 在保存 {name} 时弹出了提示框，正在等你到 FL 里回答它…\n"
                               "请在 FL 里查看提示内容并确认后，再回到这里。")
                elif told and not blocked and not answered:
                    answered = True                      # box gone: the save follows at once, or not at all
                    limit = min(limit, time.monotonic() + max(15, timeout))
                now = time.monotonic()
                if blocked or before_key is None or now < next_probe:
                    continue
                next_probe = now + 2
                content_key = _project_fingerprint(path)
                if content_key == before_key:
                    continue
            observed_update = True
            time.sleep(0.4)                              # FL may still be writing
            if _file_stamp(path) != updated:
                continue
            saved = _read_target_project(path)
            if saved[1] == updated and (content_key is None or _project_fingerprint(path) == content_key):
                return saved
        except (FLPError, OSError) as exc:
            read_problem = exc
    if told and fl_blocked(hwnd):
        raise LiveError(f"FL 弹出的提示框一直没有处理，{name} 没有保存下来。没有发送。\n到 FL 里处理掉提示框，再发一次。")
    if observed_update or read_problem is not None:
        reason = str(read_problem) if read_problem is not None else "读取期间文件一直在变化。"
        status = "检测到目标工程更新" if observed_update else "等待目标工程保存时"
        if isinstance(read_problem, FLPError):
            raise LiveError(f"{status}，但工程读取失败。请在 FL 里另存为新的 .flp 后重试。\n{path}\n{reason}")
        raise SaveUnconfirmed(f"{status}，未能读到稳定、可用的文件。\n{path}\n{reason}")
    raise SaveUnconfirmed(f"未检测到目标工程重新保存。\n{path}")


def remember_path(path) -> None:
    """Note where a project file lives, so its name in FL's title bar can be resolved later."""
    data = _memo()
    data.setdefault("paths", {})[os.path.basename(str(path)).lower()] = os.path.abspath(str(path))
    _memo_save(data)


class TargetUnknown(LiveError):
    """The project open in FL could not be read from disk; .name is its file name, if it has one."""

    def __init__(self, message: str, name: str | None = None):
        super().__init__(message)
        self.name = name


@dataclass
class TargetFile:
    """The target path and its FL process, available before parsing the disk file."""
    name: str
    path: str
    pid: int
    hwnd: int | None = field(default=None, kw_only=True)


@dataclass
class Target(TargetFile):
    """The project open in FL, as far as it can be known from outside.

    FL cannot be asked how many channels the open project has.  The count is taken from the
    project file as last saved, plus whatever this tool has added since that save.
    """
    mtime: float
    ppq: int
    channels: int               # in the saved file
    last_pattern: int           # highest pattern number in the saved file
    added_channels: int = 0     # sent by this tool since that save
    added_patterns: int = 0
    unsure: bool = False        # something reached FL that this tool could not count (see mark_unsure)
    stamp: tuple[int, int] | None = field(default=None, kw_only=True)

    @property
    def next_channel(self) -> int:
        return self.channels + self.added_channels

    @property
    def next_pattern(self) -> int:
        return self.last_pattern + self.added_patterns + 1

    def sent(self, channels: int, patterns: int = 0) -> None:
        """Record what was just handed to FL, so the next file is numbered after it."""
        self.added_channels += channels
        self.added_patterns += patterns
        data = _memo()
        data.setdefault("sent", {})[self.path] = {"mtime": self.mtime, "pid": self.pid,
                                                  "channels": self.added_channels, "patterns": self.added_patterns}
        _memo_save(data)


def mark_unsure(pid: int | None = None) -> None:
    """Note that the channel count kept for the running FL can no longer be trusted.

    Called when a card was dropped into FL as a file (FL decides whether that makes a new
    channel) or a channel was sent while the open project could not be identified.  The mark
    goes away when the project is saved, by the user or through find_target(save=True).
    """
    window = next((win for win in fl_windows() if pid is None or win[1] == pid), None)
    if window is None:
        return
    mtime = None
    name = title_project(window[2])
    path = _memo().get("paths", {}).get(name.lower()) if name else None
    if path:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            pass
    data = _memo()
    data["unsure"] = {"pid": window[1], "mtime": mtime}
    _memo_save(data)


def _locate_target(path, known, window: tuple[int, int, str] | None) -> TargetFile:
    if sys.platform == "darwin" and window:
        document = macos.document_path(window[1])
        if document:
            if path and os.path.realpath(path) != os.path.realpath(document):
                try:
                    same = os.path.samefile(path, document)
                except OSError:
                    same = False
                if not same:
                    raise LiveError(f"FL 当前打开的是另一份工程。\n{document}")
            path = document
    if path is None:
        if not window:
            raise LiveError(FL_NOT_RUNNING)
        name = title_project(window[2])
        if name is None:
            if sys.platform == "darwin":
                raise TargetUnknown("未能识别 FL 当前打开的工程。请在 FL 保存目标工程，或选择「合并到工程文件…」。")
            raise TargetUnknown("FL 里开着的工程还没有保存过，读不到它有多少个通道。\n"
                                "请先在 FL 里保存目标工程，再发送 Pattern。")
        from .model import recent_projects
        remembered = _memo().get("paths", {}).get(name.lower())
        matches = {}
        for cand in ([remembered] if remembered else []) + [str(k) for k in known] + recent_projects(60):
            if os.path.basename(cand).lower() == name.lower() and os.path.isfile(cand):
                full_path = os.path.abspath(cand)
                matches.setdefault(os.path.normcase(full_path), full_path)
        if not matches:
            raise TargetUnknown(f"FL 里开着的是 {name}，但不知道这个文件放在哪里。", name)
        if len(matches) > 1:
            raise TargetUnknown(f"找到了多份同名的 {name}。请选择 FL 里当前打开的那份。", name)
        path = next(iter(matches.values()))
    path = os.path.abspath(str(path))
    return TargetFile(os.path.basename(path), path, window[1] if window else 0,
                      hwnd=window[0] if window else None)


def locate_target(path=None, known=(), *, pid: int | None = None, hwnd: int | None = None) -> TargetFile:
    """Locate the saved file while FL may still be writing it."""
    return _locate_target(path, known, pattern_window(pid, hwnd))


def check_send_target(target: Target, *, verify_file: bool = False) -> None:
    window = pattern_window(target.pid, target.hwnd, target.name)
    hwnd = window[0]
    if sys.platform == "darwin":
        _locate_target(target.path, (), window)
    if fl_blocked(hwnd):
        raise LiveError("FL 里有一个提示框。请处理后再发送。")
    if verify_file and target.stamp:
        changed = "发送前目标工程又更新了。请重新发送，以便读取最新通道。"
        if _file_stamp(target.path) != target.stamp:
            raise LiveError(changed)
        # A coarse file timestamp can survive a rewrite with a different channel or Pattern table.
        project, stamp = _read_target_project(target.path)
        if stamp != target.stamp or _routing(project) != (target.channels, target.last_pattern, target.ppq):
            raise LiveError(changed)
        window = pattern_window(target.pid, target.hwnd, target.name)
        hwnd = window[0]
        if sys.platform == "darwin":
            _locate_target(target.path, (), window)
        if fl_blocked(hwnd):
            raise LiveError("FL 里有一个提示框。请处理后再发送。")


def _routing(project: Project) -> tuple[int, int, int]:
    last_pattern = max((e.value for e in project.events if e.id == flp.PAT_NEW), default=0)
    return project.n_channels, last_pattern, project.ppq


def find_target(path=None, known=(), save: bool = False, notice=None, *,
                pid: int | None = None, hwnd: int | None = None, confirmed_saved: bool = False,
                timeout: float = 45.0, on_wait=None, continue_log: bool = False) -> Target:
    """Resolve the target and read its channel count, optionally after a confirmed save."""
    fresh = save or confirmed_saved
    window = (pattern_window(pid, hwnd) if fresh else
              next((w for w in fl_windows() if (pid is None or w[1] == pid) and (hwnd is None or w[0] == hwnd)), None))
    location = _locate_target(path, known, window)
    path = location.path
    saved = None
    if fresh:
        def still_open():
            current = pattern_window(location.pid, location.hwnd, location.name)
            if sys.platform == "darwin":
                _locate_target(path, (), current)

        still_open()
        if save:
            def saving():
                if on_wait:
                    on_wait()
                still_open()

            saved = save_in_fl(window[0], path, timeout=timeout, notice=notice,
                               on_wait=saving, continue_log=continue_log)
            still_open()
        if fl_blocked(window[0]):
            raise LiveError("请先在 FL 里处理完保存提示框，再发送。")
    try:
        if saved is None or _file_stamp(path) != saved[1]:
            saved = _read_target_project(path)
        project, stamp = saved
        mtime = stamp[0] / 1_000_000_000
    except (OSError, FLPError) as exc:
        if fresh:
            record_project_read_failure(path, str(exc), target=True, continue_log=continue_log or save)
            raise LiveError(f"目标工程读取失败。请在 FL 里另存为新的 .flp 后重试。\n{path}\n{exc}") from exc
        raise LiveError(f"读不了目标工程 {path}：{exc}") from exc
    channels, last_pattern, ppq = _routing(project)
    target = Target(location.name, path, location.pid, mtime, ppq, channels, last_pattern,
                    hwnd=location.hwnd, stamp=stamp)
    data = _memo()
    data.setdefault("paths", {})[location.name.lower()] = path
    mark = data.get("unsure")
    sent = data.get("sent", {})
    if fresh:
        sent.pop(path, None)
        if mark and mark.get("pid") == target.pid:
            data.pop("unsure")
    else:
        target.unsure = bool(mark and mark.get("pid") == target.pid and mark.get("mtime") in (None, mtime))
        old = sent.get(path)
        if old and old.get("mtime") == mtime and old.get("pid") == target.pid:
            target.added_channels = int(old.get("channels", 0))
            target.added_patterns = int(old.get("patterns", 0))
    _memo_save(data)
    if fresh and continue_log:
        method = "手动确认保存" if confirmed_saved else "自动保存"
        record_send_log(
            f"{method}后读取目标 = {path}\n修改时间 = {_mtime_text(stamp)}\n"
            f"目标通道数 = {target.channels}，最高 Pattern 编号 = {target.last_pattern}，PPQ = {target.ppq}"
        )
    return target
