import os
import struct
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from test_transfer import channel, note, project, source, target  # noqa: E402
from fltransfer import export, live  # noqa: E402
from fltransfer.flp import FLPError, Project  # noqa: E402
from fltransfer.model import Source  # noqa: E402


class LiveTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.enterContext(mock.patch.object(live, "_memo_path", return_value=self.root / "targets.json"))
        self.enterContext(mock.patch.object(live, "last_save_log", ""))

    def tearDown(self):
        self.dir.cleanup()

    def test_refuses_other_file_types(self):
        for name in ("a.flp", "a.wav", "a"):
            f = self.root / name
            f.write_bytes(b"x")
            with self.assertRaises(live.LiveError):
                live.send(f, exe="FL64.exe", require_running=False)

    def test_failed_manual_target_read_keeps_diagnostics_for_copy(self):
        path = self.root / "Project_15.flp"
        data = bytearray(target().dump() + b"\xff\x18\0")
        struct.pack_into("<I", data, 18, len(data) - 22)
        path.write_bytes(data)
        with mock.patch.object(live, "fl_windows", return_value=[(1, 42, f"{path.name} - FL Studio")]), \
                mock.patch.object(live, "fl_blocked", return_value=False), \
                self.assertRaisesRegex(live.LiveError, "另存为新的 .flp"):
            live.find_target(path=path, pid=42, confirmed_saved=True)
        self.assertIn(str(path), live.last_save_log)
        self.assertIn("event 255 runs past the end of the file", live.last_save_log)
        self.assertIn("saved with FL 25.2.5.5319", live.last_save_log)
        self.assertIn(live.last_save_log, (self.root / "save.log").read_text(encoding="utf-8"))

    def test_refuses_missing_file_and_missing_fl(self):
        with self.assertRaises(live.LiveError):
            live.send(self.root / "none.fst", exe="FL64.exe", require_running=False)
        f = self.root / "a.fst"
        f.write_bytes(b"x")
        with mock.patch.object(live, "find_fl", return_value=None), self.assertRaises(live.LiveError):
            live.send(f, require_running=False)
        with mock.patch.object(live, "fl_running", return_value=0), self.assertRaises(live.LiveError):
            live.send(f, exe="FL64.exe")

    def test_send_starts_fl_with_the_file(self):
        f = self.root / "a.fsc"
        f.write_bytes(b"x")
        with mock.patch.object(live.subprocess, "Popen") as popen, \
                mock.patch.object(live, "fl_running", return_value=1):
            live.send(f, exe="X:/FL64.exe")
        self.assertEqual(popen.call_args[0][0], ["X:/FL64.exe", str(f)])

    def test_helper_failure_is_not_reported_as_delivery(self):
        path = self.root / "a.fst"
        path.touch()
        proc = mock.Mock(returncode=5)
        proc.poll.side_effect = [None, 5, 5]
        pump = mock.Mock()
        with mock.patch.object(live, "_helpers", []), mock.patch.object(live.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(live.DeliveryUnconfirmed, "退出码为 5"):
                live.send(path, exe="FL64.exe", require_running=False, wait=True, on_wait=pump)
        pump.assert_called_once()

    @unittest.skipUnless(sys.platform == "win32", "Windows helper termination status")
    def test_known_helper_exit_is_uncertain_if_the_target_window_changes(self):
        path = self.root / "Pattern.fst"
        exe = self.root / "FL64.exe"
        for file in (path, exe):
            file.touch()
        code = 3221227010
        proc = mock.Mock(returncode=code)
        proc.poll.return_value = code
        target = live.Target("Song.flp", str(self.root / "Song.flp"), 42, 1, 96, 8, 1, hwnd=10)
        windows = [(10, 42, "Song.flp - FL Studio")]

        def handoff(*args, **kwargs):
            windows[0] = (10, 42, "Other.flp - FL Studio")
            return proc

        on_exit = mock.Mock()
        with mock.patch.object(live, "_helpers", []), \
                mock.patch.object(live, "fl_windows", return_value=windows), \
                mock.patch.object(live, "fl_blocked", return_value=False), \
                mock.patch.object(live.subprocess, "Popen", side_effect=handoff):
            with self.assertRaisesRegex(live.DeliveryUnconfirmed, "暂时无法核对目标工程"):
                live.send(path, exe=str(exe), wait=True, pattern_target=target, on_exit=on_exit)
        on_exit.assert_called_once_with(code)

    def test_copyable_log_after_reopening_uses_only_the_latest_attempt(self):
        live.record_send_log("第一次\n目标工程 = A.flp", new=True)
        live.record_send_log("第二次\n目标工程 = B.flp", new=True)
        live.record_send_log("发送结果 = 拒绝")
        expected = live.last_save_log
        live.last_save_log = ""
        self.assertEqual(live.copyable_log(), expected)

    def test_target_channel_count_and_disk_snapshot_are_validated(self):
        path = self.root / "Song.flp"
        data = target()
        data.n_channels += 1
        path.write_bytes(data.dump())
        with mock.patch.object(live, "fl_windows", return_value=[(1, 42, f"{path.name} - FL Studio")]), \
                mock.patch.object(live, "fl_blocked", return_value=False):
            for confirmed in (False, True):
                with self.subTest(confirmed=confirmed), self.assertRaisesRegex(live.LiveError, "通道表不完整"):
                    live.find_target(path=path, confirmed_saved=confirmed)
            path.write_bytes(target().dump())
            current = live.find_target(path=path, confirmed_saved=True)
            os.utime(path, (2000, 2000))
            with self.assertRaisesRegex(live.LiveError, "目标工程又更新"):
                live.check_send_target(current, verify_file=True)

    def test_bad_or_ambiguous_zip_project_is_reported_in_log(self):
        path = self.root / "Project.zip"
        with mock.patch.object(live, "fl_windows", return_value=[(1, 42, f"{path.name} - FL Studio")]), \
                mock.patch.object(live, "fl_blocked", return_value=False):
            path.write_bytes(b"PK\x03\x04")
            with self.assertRaisesRegex(live.LiveError, "无法读取 ZIP 工程包"):
                live.find_target(path=path, confirmed_saved=True)
            self.assertIn("无法读取 ZIP 工程包", live.last_save_log)
            for count in (0, 2):
                with self.subTest(count=count):
                    with ZipFile(path, "w") as archive:
                        archive.writestr("sample.wav", b"audio")
                        for n in range(count):
                            archive.writestr(f"Project {n}.FLP", target().dump())
                    with self.assertRaisesRegex(live.LiveError, f"找到 {count} 份"):
                        live.find_target(path=path, confirmed_saved=True)
                    self.assertIn(f"找到 {count} 份", live.last_save_log)

    def test_same_size_and_timestamp_save_and_change_before_handoff(self):
        base = self.root
        preset = base / "Kick.fst"
        preset.touch()
        old = target()
        new = target()
        for event in new.events:
            if event.id == 65:
                event.data = struct.pack("<H", 7)
        for suffix in (".flp", ".zip"):
            path = base / ("目标工程" + suffix)

            def write(p):
                if suffix == ".zip":
                    with ZipFile(path, "w") as z:
                        z.writestr("inner.flp", p.dump())
                        z.writestr("audio.wav", b"audio data")
                else:
                    path.write_bytes(p.dump())
                os.utime(path, (1000, 1000))

            def save(hwnd):
                write(new)
                return live.KeyPostResult(True, True, method="SendInput")

            write(old)
            initial = live._file_stamp(path)
            with self.subTest(suffix=suffix), \
                    mock.patch.object(live, "fl_windows", return_value=[(10, 42, path.name + " - FL Studio")]), \
                    mock.patch.object(live, "fl_blocked", return_value=False), \
                    mock.patch.object(live, "press_save", side_effect=save), \
                    mock.patch.object(live.subprocess, "Popen") as launch:
                current = live.find_target(path=path, save=True, timeout=2)
                self.assertEqual(current.last_pattern, 7)
                self.assertEqual(current.stamp, initial)
                self.assertIn("修改时间有变化 = 否", live.copyable_log())
                self.assertIn("已核实工程内容有变化", live.copyable_log())
                write(old)  # An equally sized save reused the timestamp while the preset was being prepared.
                with self.assertRaisesRegex(live.LiveError, "目标工程又更新"):
                    live.send(preset, "FL64.exe", pattern_target=current)
                launch.assert_not_called()

    def test_changed_but_locked_file_keeps_the_read_error_in_log(self):
        path = self.root / "Song.flp"
        path.write_bytes(target().dump())
        os.utime(path, (1000, 1000))

        def save(hwnd):
            os.utime(path, (2000, 2000))
            return live.KeyPostResult(True, True)

        with mock.patch.object(live, "fl_blocked", return_value=False), \
                mock.patch.object(live, "press_save", side_effect=save), \
                mock.patch.object(live, "_read_target_project", side_effect=PermissionError(13, "sharing violation")), \
                self.assertRaisesRegex(live.SaveUnconfirmed, "sharing violation"):
            live.save_in_fl(10, str(path), timeout=0.5)
        self.assertIn("修改时间有变化 = 是", live.copyable_log())
        self.assertIn("检测到目标工程更新", live.copyable_log())
        self.assertIn("sharing violation", live.copyable_log())

    def test_running_fl_on_custom_path_is_used_for_sending(self):
        exe = self.root / "音乐 工具" / "FL Studio 21" / "FL64.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        other = self.root / "FL.exe"
        other.touch()
        preset = self.root / "My Pattern.fst"
        preset.touch()
        with mock.patch.object(live, "fl_windows", return_value=[(1, 42, "Song.flp - FL Studio")]), \
                mock.patch.object(live, "_process_image", return_value=str(exe)) as lookup, \
                mock.patch.object(live, "setting", return_value=str(other)), \
                mock.patch.object(live, "_helpers", []), mock.patch.object(live.subprocess, "Popen") as launch:
            self.assertEqual(live.send(preset), str(exe))
        lookup.assert_called_once_with(42)
        launch.assert_called_once_with([str(exe), str(preset)], close_fds=True)

    @unittest.skipUnless(sys.platform == "win32", "Windows process lookup")
    def test_reads_native_executable_path(self):
        import _winapi
        self.assertTrue(os.path.samefile(live._process_image(os.getpid()), _winapi.GetModuleFileName(0)))

    def test_machine_registry_can_supply_exe_without_install_or_shared_data(self):
        exe = self.root / "FL64.exe"
        exe.touch()
        reg = mock.Mock(HKEY_CURRENT_USER=1, HKEY_LOCAL_MACHINE=2, KEY_READ=8, KEY_WOW64_64KEY=32, KEY_WOW64_32KEY=16)
        records = {(1, 8 | 32): {"Install path": str(self.root / "Removed FL")},
                   (2, 8 | 16): {"FL Studio": str(exe)}}

        def open_key(hive, subkey, reserved, flags):
            self.assertEqual(subkey, r"SOFTWARE\Image-Line\Shared\Paths")
            if (hive, flags) not in records:
                raise FileNotFoundError
            return nullcontext(records[hive, flags])

        def read_value(key, name):
            if name not in key:
                raise FileNotFoundError
            return key[name], 1

        reg.OpenKey.side_effect = open_key
        reg.QueryValueEx.side_effect = read_value
        with mock.patch.dict(sys.modules, winreg=reg), mock.patch.object(live, "fl_windows", return_value=[]), \
                mock.patch.object(live, "setting", return_value=None):
            self.assertEqual(live.find_fl(), str(exe))
            self.assertEqual(export._fl_dirs(), (str(self.root), None))
            records[1, 8 | 32]["Shared data"] = str(self.root / "User data")
            self.assertEqual(export._fl_dirs(), (str(self.root), str(self.root / "User data" / "FL Studio")))

    def test_invalid_saved_and_registry_paths_still_find_default_install(self):
        exe = self.root / "Image-Line" / "FL Studio 20" / "FL.exe"
        exe.parent.mkdir(parents=True)
        exe.touch()
        other = self.root / "another.exe"
        other.touch()
        with mock.patch.dict(os.environ, {"ProgramW6432": "", "ProgramFiles": "", "ProgramFiles(x86)": str(self.root)}), \
                mock.patch.object(live, "fl_windows", return_value=[]), \
                mock.patch.object(live, "setting", return_value=str(self.root / "moved" / "FL64.exe")), \
                mock.patch.object(live, "fl_registry_paths", return_value=[("FL Studio", str(other))]):
            self.assertEqual(live.find_fl(), str(exe))

    def test_pattern_travels_with_its_channels(self):
        from fltransfer import flp
        path = self.root / "A.flp"
        path.write_bytes(source().dump())
        with mock.patch("fltransfer.export.drag_dir", return_value=self.root):
            s = Source(path)
            self.assertEqual([(f.suffix, c, p) for f, c, p in s.send_plan(["c0"])], [(".fst", 1, 0)])
            with self.assertRaises(FLPError):          # no target: a pattern cannot be numbered
                s.send_plan(["p1"])
            target = live.Target("B.flp", "B.flp", 1, 0.0, s.project.ppq * 2, channels=7, last_pattern=4)
            used = sorted(s.patterns[1]["channels"])                   # pattern 1 uses two channels
            plan = s.send_plan(["p1", f"c{used[0]}"], target)
        self.assertEqual([(c, p) for _, c, p in plan], [(len(used), 1)])   # the channel card is not sent twice
        made = Project.load(plan[0][0])
        self.assertEqual(made.format, 32)
        self.assertEqual(made.ppq, target.ppq)
        self.assertEqual(plan[0][0].stem, s.channels[used[0]]["name"])   # FL names the first channel after the file
        ids = [e.id for e in made.events]
        self.assertEqual(ids.count(flp.CH_NEW), len(used))
        self.assertLess(max(i for i, x in enumerate(ids) if x == flp.CH_NEW), ids.index(flp.PAT_NEW))
        self.assertEqual({e.value for e in made.events if e.id == flp.PAT_NEW}, {5})
        notes = next(e.data for e in made.events if e.id == flp.PAT_NOTES)
        fields = {struct.unpack_from("<H", notes, off + 6)[0] for off in range(0, len(notes), flp.NOTE_SIZE)}
        self.assertEqual(fields, {7, 8})                               # positions the new channels will get
        before = next(e.data for e in s.project.events if e.id == flp.PAT_NOTES)
        self.assertEqual(struct.unpack_from("<I", notes, 8)[0], 2 * struct.unpack_from("<I", before, 8)[0])

    def test_several_patterns_share_one_file(self):
        from fltransfer import flp
        path = self.root / "A.flp"
        path.write_bytes(source().dump())
        with mock.patch("fltransfer.export.drag_dir", return_value=self.root):
            s = Source(path)
            target = live.Target("B.flp", "B.flp", 1, 0.0, s.project.ppq, channels=3, last_pattern=0)
            plan = s.send_plan(["p1", "p2"], target)
        self.assertEqual(len(plan), 1)
        made = Project.load(plan[0][0])
        union = set(s.patterns[1]["channels"]) | set(s.patterns[2]["channels"])
        self.assertEqual((plan[0][1], plan[0][2]), (len(union), 2))
        self.assertEqual(sum(1 for e in made.events if e.id == flp.CH_NEW), len(union))
        self.assertEqual({e.value for e in made.events if e.id == flp.PAT_NEW}, {1, 2})

    def test_midi_only_pattern_preset_keeps_note_channels_separate(self):
        from fltransfer import flp
        from fltransfer.transfer import CH_LAYER_CHILD, SAMPLER

        color = flp.Event(flp.CH_COLOR, bytes([42, 65, 108, 0]))
        lead = channel(0, "Lead", kind=2) + [color, flp.Event(flp.PLUGIN_PARAMS, b"plugin state")]
        snare = channel(1, "Snare", sample=r"C:\Samples\snare.wav")
        layer = channel(2, "Layer", kind=3) + [flp.Event(CH_LAYER_CHILD, b"\x00\x00")]
        unused = channel(3, "Other instrument", kind=2)
        first = [note(0, 0, length=17, key=74), note(96, 1, length=5, key=48)]
        second = [note(48, 0), note(72, 2)]
        path = self.root / "Source.flp"
        path.write_bytes(project([lead, snare, layer, unused], {1: ("Beat", first), 2: ("Top", second)}).dump())
        src = Source(path)
        target = live.Target("B.flp", "B.flp", 1, 0.0, 192, channels=7, last_pattern=4)
        with mock.patch("fltransfer.export.drag_dir", return_value=self.root), \
                mock.patch("fltransfer.export.sample_file") as find_sample:
            [(preset, added, patterns)] = src.send_plan(["p1", "p2", "c3"], target, midi_only=True)
        find_sample.assert_not_called()
        self.assertEqual((added, patterns), (3, 2))
        result = Project.load(preset)
        channels = result.channels()
        self.assertEqual([(c["name"], c["type"], c["sample"]) for c in channels],
                         [("Lead", SAMPLER, ""), ("Snare", SAMPLER, ""), ("Layer", SAMPLER, "")])
        self.assertEqual(channels[0]["color"], (42, 65, 108))
        self.assertFalse({flp.PLUGIN_PARAMS, flp.SAMPLE_PATH, CH_LAYER_CHILD} & {e.id for e in result.events})
        groups = [list(flp.NOTE_STRUCT.iter_unpack(e.data)) for e in result.events if e.id == flp.PAT_NOTES]
        expected = []
        for notes in (first, second):
            group = []
            for raw in notes:
                pos, flags, iid, length, *properties = flp.NOTE_STRUCT.unpack(raw)
                group.append((pos * 2, flags, 7 + iid, length * 2, *properties))
            expected.append(group)
        self.assertEqual(groups, expected)
        self.assertEqual([result.patterns()[n]["name"] for n in (5, 6)], ["Beat", "Top"])

    def test_target_is_read_from_the_saved_file_and_counts_what_was_sent(self):
        path = self.root / "Song.flp"
        path.write_bytes(source().dump())
        memo = self.root / "targets.json"
        saved = Project.load(path)
        with mock.patch.object(live, "_memo_path", return_value=memo), \
                mock.patch.object(live, "fl_windows", return_value=[(1, 77, "Song.flp - FL Studio 2025")]), \
                mock.patch("fltransfer.model.recent_projects", return_value=[]):
            with self.assertRaises(live.TargetUnknown) as caught:
                live.find_target()
            self.assertEqual(caught.exception.name, "Song.flp")
            t = live.find_target(known=[str(path)])
            self.assertEqual((t.next_channel, t.pid), (len(saved.channels()), 77))
            self.assertEqual(t.next_pattern, max(saved.patterns()) + 1)
            t.sent(2, 1)
            again = live.find_target(known=[str(path)])
            self.assertEqual((again.next_channel, again.next_pattern), (t.channels + 2, t.last_pattern + 2))
            live.remember_path(path)
            self.assertEqual(live.find_target().path, str(path.resolve()))
            with mock.patch.object(live, "fl_windows", return_value=[(1, 78, "Song.flp - FL Studio 2025")]):
                self.assertEqual(live.find_target().added_channels, 0)      # FL was restarted: start over
            with mock.patch.object(live, "fl_windows", return_value=[(1, 77, "FL Studio 2025")]):
                with self.assertRaises(live.TargetUnknown) as caught:
                    live.find_target()
                self.assertIsNone(caught.exception.name)                    # never saved: nothing to read

    def test_save_first_waits_for_the_new_file(self):
        path = self.root / "Song.flp"
        path.write_bytes(source().dump())
        import os
        os.utime(path, (1000, 1000))
        queued = live.KeyPostResult(key_down=True, key_up=True, method="SendInput")

        def fl_saves(hwnd):
            path.write_bytes(source().dump())           # mtime moves to now
            return queued

        with mock.patch.object(live, "press_save", side_effect=fl_saves) as pressed:
            live.save_in_fl(5, str(path), timeout=5)
        pressed.assert_called_once_with(5)
        log_path = self.root / "save.log"
        log = log_path.read_text(encoding="utf-8")
        self.assertIn(f"目标工程 = {path}", log)
        self.assertIn("Ctrl+S 方式 = SendInput", log)
        self.assertIn("Ctrl+S 按下 = Windows 已入队", log)
        self.assertIn("1000000000000 ns", log)
        self.assertIn("修改时间有变化 = 是", log)

        os.utime(path, (1000, 1000))
        on_wait = mock.Mock()
        with mock.patch.object(live, "press_save", return_value=queued), self.assertRaises(live.SaveUnconfirmed) as caught:
            live.save_in_fl(5, str(path), timeout=1, on_wait=on_wait)
        self.assertIn(str(path), str(caught.exception))
        self.assertGreater(on_wait.call_count, 1)
        log = log_path.read_text(encoding="utf-8")
        self.assertIn("修改时间有变化 = 否", log)
        self.assertIn("结果 = 未检测到目标工程重新保存", log)
        self.assertEqual(live.last_save_log, log.strip().split("\n\n")[-1])

    @unittest.skipUnless(sys.platform == "win32", "Windows keyboard input")
    def test_save_uses_normal_keyboard_input_for_the_confirmed_foreground_window(self):
        import ctypes
        from ctypes import wintypes

        user32 = mock.Mock()
        user32.GetForegroundWindow.side_effect = [20, 10]
        user32.SetForegroundWindow.return_value = True
        user32.GetAsyncKeyState.return_value = 0

        def get_pid(hwnd, pid):
            self.assertEqual(hwnd, 20)
            ctypes.cast(pid, wintypes.LPDWORD).contents.value = os.getpid()

        def send_keys(count, events, size):
            self.assertEqual(size, 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
            self.assertEqual(
                [(event.type, event.data.keyboard.vk, event.data.keyboard.flags) for event in events],
                [(1, 0x11, 0), (1, ord("S"), 0), (1, ord("S"), 2), (1, 0x11, 2)],
            )
            return count

        user32.GetWindowThreadProcessId.side_effect = get_pid
        user32.SendInput.side_effect = send_keys
        windows = [(10, 42, "Song.flp - FL Studio 2026")]
        with mock.patch.object(ctypes, "WinDLL", return_value=user32), \
                mock.patch.object(live, "fl_windows", return_value=windows), \
                mock.patch.object(live, "fl_blocked", return_value=False), \
                mock.patch.object(live, "post_key") as post, mock.patch.object(live.time, "sleep"):
            result = live.press_save(10)
        user32.SetForegroundWindow.assert_called_once_with(10)
        user32.SendInput.assert_called_once()
        post.assert_not_called()
        self.assertTrue(result.key_down and result.key_up)
        self.assertEqual(result.method, "SendInput")

    @unittest.skipUnless(sys.platform == "win32", "Windows keyboard input")
    def test_save_leaves_other_apps_in_the_foreground(self):
        import ctypes
        from ctypes import wintypes

        user32 = mock.Mock()
        user32.GetForegroundWindow.return_value = 20

        def get_pid(hwnd, pid):
            ctypes.cast(pid, wintypes.LPDWORD).contents.value = os.getpid() + 1

        user32.GetWindowThreadProcessId.side_effect = get_pid
        windows = [(10, 42, "Song.flp - FL Studio 2026")]
        with mock.patch.object(ctypes, "WinDLL", return_value=user32), \
                mock.patch.object(live, "fl_windows", return_value=windows), \
                mock.patch.object(live, "post_key", return_value=live.KeyPostResult()) as post:
            result = live.press_save(10)
        user32.SetForegroundWindow.assert_not_called()
        user32.SendInput.assert_not_called()
        post.assert_called_once_with(10, ord("S"), ctrl=True)
        self.assertEqual(result.method, "PostMessageW")

    @unittest.skipUnless(sys.platform == "win32", "Windows message posting")
    def test_save_log_records_windows_rejecting_the_shortcut(self):
        import ctypes

        path = self.root / "Song.flp"
        path.write_bytes(source().dump())
        user32 = mock.Mock()
        user32.GetWindowThreadProcessId.return_value = 7
        user32.MapVirtualKeyW.return_value = 31
        kernel32 = mock.Mock()
        kernel32.GetCurrentThreadId.return_value = 8

        def reject_message(*args):
            ctypes.set_last_error(5)
            return 0

        user32.PostMessageW.side_effect = reject_message
        with mock.patch.object(ctypes, "WinDLL", return_value=user32), \
                mock.patch.object(ctypes.windll, "kernel32", kernel32), \
                mock.patch.object(live, "fl_windows", return_value=[]), \
                mock.patch.object(live, "fl_blocked", return_value=False), mock.patch.object(live.time, "sleep"), \
                mock.patch.object(live, "_wait_for_save") as wait:
            with self.assertRaises(live.SaveUnconfirmed):
                live.save_in_fl(5, str(path))
            wait.assert_not_called()
        log = (self.root / "save.log").read_text(encoding="utf-8")
        self.assertIn("Ctrl+S 按下 = 提交失败", log)
        self.assertIn("PostMessageW(WM_KEYDOWN) Windows 错误码 = 5", log)
        self.assertIn("修改时间有变化 = 否", log)
        self.assertEqual(user32.PostMessageW.call_args_list[0].args[:3], (5, 0x0100, ord("S")))
        user32.AttachThreadInput.assert_called_with(8, 7, False)

    def test_same_name_projects_require_an_explicit_target(self):
        name = "Project_1.flp"
        first = self.root / "Source" / name
        second = self.root / "Target" / name
        for path in (first, second):
            path.parent.mkdir()
            path.write_bytes(source().dump())
        with mock.patch.object(live, "_memo_path", return_value=self.root / "targets.json"), \
                mock.patch.object(live, "fl_windows", return_value=[(1, 77, f"{name} - FL Studio 2025")]), \
                mock.patch("fltransfer.model.recent_projects", return_value=[str(second)]), \
                mock.patch.object(live, "fl_blocked", return_value=False), \
                mock.patch.object(live, "save_in_fl") as save:
            live.remember_path(first)
            with self.assertRaises(live.TargetUnknown) as caught:
                live.find_target(known=[first], save=True)
            self.assertEqual(caught.exception.name, name)
            save.assert_not_called()

            target = live.find_target(path=second, pid=77, save=True)
            self.assertEqual(target.path, str(second))
            self.assertEqual(save.call_args.args, (1, str(second)))
            target.sent(2, 1)
            self.assertEqual(live.find_target(path=second).added_channels, 2)
            manual = live.find_target(path=second, pid=77, confirmed_saved=True)
            self.assertEqual((manual.added_channels, manual.added_patterns), (0, 0))
            save.assert_called_once()

    def test_does_not_use_saved_counts_if_fl_switches_projects_while_waiting(self):
        path = self.root / "Project_1.flp"
        path.write_bytes(source().dump())
        windows = [(1, 77, "Project_1.flp - FL Studio")]

        def switched(*args, on_wait, **kwargs):
            windows[0] = (1, 77, "Another.flp - FL Studio")
            on_wait()

        with mock.patch.object(live, "_memo_path", return_value=self.root / "targets.json"), \
                mock.patch.object(live, "fl_windows", side_effect=lambda: windows), \
                mock.patch.object(live, "save_in_fl", side_effect=switched) as save:
            with self.assertRaisesRegex(live.LiveError, "工程已切换"):
                live.find_target(path=path, pid=77, save=True)
            save.assert_called_once()

    def test_save_waits_while_fl_shows_a_message_box(self):
        path = self.root / "Song.flp"
        path.write_bytes(source().dump())
        import os
        os.utime(path, (1000, 1000))
        said = []
        state = {"blocked": True}
        queued = live.KeyPostResult(key_down=True, key_up=True)
        with mock.patch.object(live, "fl_blocked", side_effect=lambda hwnd: state["blocked"]), \
                mock.patch.object(live, "press_save") as pressed, self.assertRaises(live.LiveError):
            live.save_in_fl(5, str(path))               # a dialog is already up: do not even try
        pressed.assert_not_called()
        self.assertIn("Ctrl+S = 未尝试", (self.root / "save.log").read_text(encoding="utf-8"))

        calls = {"n": 0}

        def blocked(hwnd):                              # box appears after the key, user clicks it away later
            calls["n"] += 1
            if calls["n"] == 1:
                return False
            if calls["n"] == 9:
                path.write_bytes(source().dump())       # FL finishes the save once the box is gone
            return calls["n"] < 9

        with mock.patch.object(live, "fl_blocked", side_effect=blocked), mock.patch.object(live, "press_save", return_value=queued):
            live.save_in_fl(5, str(path), timeout=2.5, notice=said.append, patience=20)
        self.assertEqual(len(said), 1)
        self.assertIn("提示框", said[0])

        os.utime(path, (1000, 1000))
        calls["n"] = 0

        def stuck(hwnd):                                # the box is never dismissed
            calls["n"] += 1
            return calls["n"] > 1

        with mock.patch.object(live, "fl_blocked", side_effect=stuck), \
                mock.patch.object(live, "press_save", return_value=queued), self.assertRaises(live.LiveError) as caught:
            live.save_in_fl(5, str(path), timeout=2, patience=3)
        self.assertIn("一直没有处理", str(caught.exception))

    def test_settings_are_kept_outside_the_scratch_folder(self):
        memo = self.root / "targets.json"
        memo.write_text('{"settings": {"save_first": true}}', encoding="utf-8")       # written by an older version
        with mock.patch.object(live, "_memo_path", return_value=memo), \
                mock.patch.object(live, "_settings_path", return_value=self.root / "keep" / "settings.json"):
            self.assertIs(live.setting("save_first"), True)          # still honoured
            self.assertIsNone(live.setting("other"))
            live.set_setting("save_first", False)
            self.assertIs(live.setting("save_first"), False)
            memo.unlink()                                            # scratch folder emptied
            self.assertIs(live.setting("save_first"), False)

    def test_show_pattern_presses_keypad_keys(self):
        keys = []

        def post(hwnd, key, ctrl=False):
            keys.append(key)
            return live.KeyPostResult(key_down=True, key_up=True)

        with mock.patch.object(live.sys, "platform", "win32"), \
                mock.patch.object(live, "fl_windows", return_value=[(9, 77, "Song.flp - FL Studio 2025")]), \
                mock.patch.object(live, "fl_blocked", return_value=False), \
                mock.patch.object(live, "post_key", side_effect=post):
            self.assertTrue(live.show_pattern(7))
            self.assertEqual(keys, [0x67])                       # keypad 7 picks pattern 7
            keys.clear()
            self.assertTrue(live.show_pattern(11))
            self.assertEqual(keys, [0x69, 0x6B, 0x6B])           # keypad 9, then "next pattern" twice
            with mock.patch.object(live, "fl_blocked", return_value=True):
                keys.clear()
                self.assertFalse(live.show_pattern(3))           # a dialog is up in FL: press nothing
                self.assertEqual(keys, [])
            with mock.patch.object(live, "post_key", return_value=live.KeyPostResult(key_down=False)):
                self.assertFalse(live.show_pattern(3))

    def test_uncounted_arrivals_make_the_count_unsure_until_a_save(self):
        path = self.root / "Song.flp"
        path.write_bytes(source().dump())
        memo = self.root / "targets.json"
        with mock.patch.object(live, "_memo_path", return_value=memo), \
                mock.patch.object(live, "fl_windows", return_value=[(1, 77, "Song.flp - FL Studio 2025")]), \
                mock.patch("fltransfer.model.recent_projects", return_value=[]):
            self.assertFalse(live.find_target(known=[str(path)]).unsure)
            live.mark_unsure()                                   # e.g. a sample card was dropped into FL
            self.assertTrue(live.find_target().unsure)
            with mock.patch.object(live, "save_in_fl"):          # FL saved: the file is the truth again
                self.assertFalse(live.find_target(save=True).unsure)
            self.assertFalse(live.find_target().unsure)
            live.mark_unsure()
            import os
            os.utime(path, (2000, 2000))                         # the user saved in FL
            self.assertFalse(live.find_target().unsure)

    def test_title(self):
        self.assertEqual(live.title_project("我的 歌.flp - FL Studio 2025"), "我的 歌.flp")
        self.assertEqual(live.title_project("Graze The Roof (2).ZIP - FL Studio 2026"), "Graze The Roof (2).ZIP")
        self.assertIsNone(live.title_project("FL Studio 2025"))


if __name__ == "__main__":
    unittest.main()
