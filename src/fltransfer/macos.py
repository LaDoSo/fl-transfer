"""macOS integration with FL Studio and Finder."""
from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path


FL_BUNDLE_ID = "com.image-line.flstudio"
FL_APP_PROMPT = "请选择 FL Studio 的 .app 应用。"
ACCESS_MESSAGE = ("在「系统设置 → 隐私与安全性 → 辅助功能」中允许 FL Transfer，"
                  "然后回到这里重试。这样才能识别当前工程并让 FL 保存。")


def is_fl_app(path) -> bool:
    if not isinstance(path, (str, os.PathLike)):
        return False
    app = Path(path)
    if not app.is_absolute() or app.suffix.casefold() != ".app":
        return False
    try:
        with (app / "Contents" / "Info.plist").open("rb") as info:
            info = plistlib.load(info)
        bundle = info["CFBundleIdentifier"].casefold()
        exe = info["CFBundleExecutable"]
        return (bundle.startswith(FL_BUNDLE_ID) and Path(exe).name == exe
                and (app / "Contents" / "MacOS" / exe).is_file())
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False


def _app_path(app) -> str | None:
    if app is None or app.isTerminated():
        return None
    bundle = app.bundleIdentifier()
    url = app.bundleURL()
    if bundle and bundle.casefold().startswith(FL_BUNDLE_ID) and url:
        return str(url.path())
    return None


def running_fl() -> dict[int, str]:
    from AppKit import NSWorkspace

    found = {}
    for app in NSWorkspace.sharedWorkspace().runningApplications():
        path = _app_path(app)
        if path:
            found[app.processIdentifier()] = path
    return found


def find_fl(pid: int | None, remembered) -> str | None:
    from AppKit import NSWorkspace

    running = running_fl()
    if pid:
        return running.get(pid)
    if running:
        return next(iter(running.values()))
    if is_fl_app(remembered):
        return remembered
    url = NSWorkspace.sharedWorkspace().URLForApplicationWithBundleIdentifier_(FL_BUNDLE_ID)
    if url and is_fl_app(url.path()):
        return str(url.path())
    for folder in (Path("/Applications"), Path.home() / "Applications"):
        for app in sorted(folder.glob("FL Studio*.app"), reverse=True):
            if is_fl_app(app):
                return str(app)
    return None


def data_roots(app: str | None) -> tuple[str | None, str]:
    factory = Path(app) / "Contents" / "Resources" / "FL" if app else None
    user = Path.home() / "Documents" / "Image-Line" / "FL Studio"
    return str(factory) if factory and factory.is_dir() else None, str(user)


def accessibility(*, prompt: bool = False) -> bool:
    import ApplicationServices as ax

    if prompt:
        return ax.AXIsProcessTrustedWithOptions({ax.kAXTrustedCheckOptionPrompt: True})
    return ax.AXIsProcessTrusted()


def _attribute(element, name):
    import ApplicationServices as ax

    status, value = ax.AXUIElementCopyAttributeValue(element, name, None)
    return value if status == ax.kAXErrorSuccess else None


def _window(pid: int):
    import ApplicationServices as ax

    app = ax.AXUIElementCreateApplication(pid)
    ax.AXUIElementSetMessagingTimeout(app, 0.25)
    window = _attribute(app, ax.kAXMainWindowAttribute)
    return window if window is not None else _attribute(app, ax.kAXFocusedWindowAttribute)


def _document_path(window) -> str | None:
    from Foundation import NSURL

    if window is None:
        return None
    value = _attribute(window, "AXDocument")
    if not value or not isinstance(value, str):
        return None
    if value.startswith("file:"):
        url = NSURL.URLWithString_(value)
        value = url.path() if url and url.isFileURL() else None
    if value and Path(value).is_absolute() and Path(value).suffix.casefold() in (".flp", ".zip"):
        return str(value)
    return None


def document_path(pid: int) -> str | None:
    return _document_path(_window(pid)) if accessibility() else None


def fl_windows() -> list[tuple[int, int, str]]:
    # FL has one main document per process. Detached plugin windows are not targets.
    trusted = accessibility()
    result = []
    for pid, path in running_fl().items():
        window = _window(pid) if trusted else None
        document = _document_path(window)
        if document:
            title = f"{Path(document).name} - FL Studio"
        else:
            title = (_attribute(window, "AXTitle") if window is not None else None) or Path(path).stem
        result.append((pid, pid, str(title)))
    return result


def pointer_fl_pid() -> int | None:
    from AppKit import NSRunningApplication
    import Quartz as cg

    event = cg.CGEventCreate(None)
    if event is None:
        return None
    point = cg.CGEventGetLocation(event)
    flags = cg.kCGWindowListOptionOnScreenOnly | cg.kCGWindowListExcludeDesktopElements
    for window in cg.CGWindowListCopyWindowInfo(flags, cg.kCGNullWindowID) or ():
        bounds = window.get(cg.kCGWindowBounds)
        if not bounds or window.get(cg.kCGWindowAlpha, 1) <= 0:
            continue
        valid, rect = cg.CGRectMakeWithDictionaryRepresentation(bounds, None)
        if valid and cg.CGRectContainsPoint(rect, point):
            pid = window.get(cg.kCGWindowOwnerPID)
            if pid and _app_path(NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)):
                return pid
            return None
    return None


def fl_blocked(pid: int) -> bool:
    window = _window(pid) if accessibility() else None
    return bool(window is not None and (_attribute(window, "AXModal") or _attribute(window, "AXSheets")))


def press_save(pid: int) -> bool:
    import Quartz as cg

    if not accessibility() or pid not in running_fl() or fl_blocked(pid):
        return False
    keys = [cg.CGEventCreateKeyboardEvent(None, 1, down) for down in (True, False)]  # ANSI S
    if any(event is None for event in keys):
        return False
    for event in keys:
        cg.CGEventSetFlags(event, cg.kCGEventFlagMaskCommand)
        cg.CGEventPostToPid(pid, event)
    return True


def reveal(path) -> None:
    subprocess.Popen(["/usr/bin/open", "-R", os.path.abspath(path)], close_fds=True)
