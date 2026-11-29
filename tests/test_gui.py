import struct
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zipfile import ZIP_DEFLATED, ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fltransfer import flp, gui, live
from fltransfer.flp import NOTE_STRUCT, Project
from fltransfer.model import Clip
from test_transfer import channel, layered_source, note, project, source, target


def hidden_root(test, *, dnd=False):
    try:
        root = gui.TkinterDnD.Tk() if dnd else gui.tk.Tk()
    except gui.tk.TclError as exc:
        test.skipTest(str(exc))
    root.withdraw()

    def close():
        for job in root.tk.splitlist(root.tk.call("after", "info")):
            root.after_cancel(job)
        root.destroy()

    test.addCleanup(close)
    return root


class GuiSearchTests(unittest.TestCase):
    def test_selection_belongs_to_the_loaded_project(self):
        root = hidden_root(self)
        with tempfile.TemporaryDirectory() as folder, patch.object(gui, "HAVE_DND", False):
            base = Path(folder)
            first, second = base / "First.flp", base / "Second.flp"
            first.write_bytes(source().dump())
            second.write_bytes(target().dump())
            with patch.object(live, "_memo_path", return_value=base / "memo.json"), \
                    patch.object(live, "last_save_log", ""):
                app = gui.App(root, str(first))
                app.select(["p1"])
                app.reload()
                self.assertEqual(app.chosen(), ["p1"])

                missing = str(base / "Missing.flp")
                app.path_var.set(missing)
                self.assertFalse(app.open(missing))
                self.assertEqual(app.path_var.get(), str(first))
                self.assertEqual(app.chosen(), ["p1"])

                broken = base / "Broken.flp"
                unsupported = source()
                unsupported.events = [e for e in unsupported.events if e.id != flp.ARR_NEW]
                broken.write_bytes(unsupported.dump())
                self.assertFalse(app.open(str(broken)))
                self.assertEqual(app.path_var.get(), str(first))
                self.assertEqual(app.source.path, str(first))
                self.assertEqual(app.chosen(), ["p1"])

                self.assertTrue(app.open(str(second)))
                self.assertIn("p1", app.clips)
                self.assertEqual(app.selected, [])

    def test_matches_channel_and_filenames_without_matching_directories(self):
        clip = Clip("c0", "audio", "底鼓", "采样", None, True,
                    sample=str(Path("Drums") / "Relocated.wav"), sample_name="KICK_01.wav")
        for query in ("底", "  kick_01  ", "RELOCATED", "  "):
            with self.subTest(query=query):
                self.assertTrue(gui.sample_matches(clip, query))
        self.assertFalse(gui.sample_matches(clip, "Drums"))
        self.assertTrue(gui.sample_matches(replace(clip, sample=""), "01.wav"))

    def test_filter_selection_drag_refresh_and_clear(self):
        root = hidden_root(self)
        with patch.object(gui, "HAVE_DND", False):
            app = gui.App(root)
        first = Clip("c0", "audio", "底鼓", "采样", None, True, sample_name="Kick 1.wav")
        snare = replace(first, key="c1", name="军鼓", sample_name="Snare.wav")
        last = replace(first, key="c2", name="KICK 2", sample_name="Drum.wav")
        pattern = Clip("p1", "pattern", "Beat", "", None, True)
        clips = [pattern, first, snare, last]
        app.source = SimpleNamespace(path="source.flp", clips=lambda: clips, summary=lambda: "",
                                     project=SimpleNamespace(ppq=96))
        app.fill()
        app.select(["p1", "c0", "c1"])
        app.sample_search.insert(0, "kick")
        self.assertEqual(app.sample_search_count.get(), "2 / 3")
        self.assertEqual(list(app.boxes), ["p1", "c0", "c2"])
        self.assertEqual(app.chosen(), ["p1", "c0"])
        self.assertEqual(app.dragged_keys("c1"), [])

        app.select(["c0"])
        x, y = app.boxes["c2"][:2]
        app.click(SimpleNamespace(x=x + 25, y=y + 5 - app.canvas.canvasy(0),
                                  x_root=0, y_root=0, state=1))
        self.assertEqual(app.chosen(), ["c0", "c2"])
        self.assertEqual(app.dragged_keys("c0"), ["c0", "c2"])
        app.select_all()
        self.assertEqual(app.chosen(), ["p1", "c0", "c2"])

        clips[-1] = replace(last, name="Ride")
        app.fill()
        self.assertEqual(app.sample_search_count.get(), "1 / 3")
        self.assertEqual(app.chosen(), ["p1", "c0"])
        app.sample_search_var.set("不存在")
        self.assertEqual(list(app.boxes), ["p1"])
        self.assertEqual(app.sample_search_count.get(), "0 / 3")
        labels = [app.canvas.itemcget(i, "text") for i in app.canvas.find_all() if app.canvas.type(i) == "text"]
        self.assertIn("没有找到匹配的采样", labels)
        app.clear_sample_search()
        self.assertEqual(list(app.boxes), ["p1", "c0", "c1", "c2"])
        self.assertEqual(app.sample_search_count.get(), "3 / 3")
        self.assertEqual(app.selected, ["p1"])


class GuiInstallTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(live, "_memo_path", return_value=Path(folder) / "targets.json"))
        self.enterContext(patch.object(live, "last_save_log", ""))

    def test_manual_choice_is_validated_and_reused(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            exe = base / "Custom Install" / "FL.exe"
            exe.parent.mkdir()
            exe.touch()
            wrong = base / "wrong.exe"
            wrong.touch()
            app = gui.App.__new__(gui.App)
            app.root = None
            with patch.object(live, "_settings_path", return_value=base / "settings.json"), \
                    patch.object(live, "_memo_path", return_value=base / "memo.json"), \
                    patch.object(live, "_process_image", return_value=None), \
                    patch.object(live, "fl_registry_paths", return_value=[]), \
                    patch.dict(gui.os.environ, {"ProgramFiles": "", "ProgramW6432": "", "ProgramFiles(x86)": ""}), \
                    patch.object(gui.filedialog, "askopenfilename", side_effect=[str(wrong), str(exe)]) as choose:
                with self.assertRaises(live.LiveError):
                    app.fl_executable(42)
                self.assertIsNone(live.setting("fl_exe"))
                self.assertEqual(app.fl_executable(42), str(exe))
                self.assertEqual(app.fl_executable(42), str(exe))
                self.assertEqual(choose.call_count, 2)

    def test_source_note_error_is_copied_instead_of_a_previous_send_log(self):
        root = hidden_root(self)
        path = live._memo_path().parent / "Broken notes.flp"
        p = project([channel(0, "Sampler")], {1: ("Pattern", [note(0, 0)])}, version=b"26.1.0.5530\0")
        next(e for e in p.events if e.id == flp.PAT_NOTES).data = bytes(10)
        path.write_bytes(p.dump())
        offset = next(e.offset for e in Project.load(path).events if e.id == flp.PAT_NOTES)
        live.record_send_log("Earlier send", new=True)
        with patch.object(gui, "HAVE_DND", False), patch.object(gui, "recent_projects", return_value=[]):
            app = gui.App(root, str(path))
        self.assertIsNone(app.source)
        self.assertIn("音符块长度异常", app.log_text)
        before = live.copyable_log()
        self.assertFalse(app.open(str(path)))
        self.assertEqual(live.copyable_log(), before)
        with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as clipboard:
            app.copy_log_button.invoke()
        log = clipboard.call_args.args[0]
        self.assertIn("读取来源工程失败", log)
        self.assertIn(str(path), log)
        self.assertIn("26.1.0.5530", log)
        self.assertIn(f"ID 224，文件偏移 {offset}", log)
        self.assertIn("10 字节", log)
        self.assertNotIn("Earlier send", log)

    def test_cancelling_exe_picker_precedes_saving_or_sending_pattern(self):
        app = gui.App.__new__(gui.App)
        app.sending = False
        app.source = Mock()
        app.root = Mock()
        app.midi_only = SimpleNamespace(get=lambda: False)
        app.chosen = Mock()
        app.chosen.return_value = ["p1"]
        app.find_target = Mock()
        app.find_target.return_value.pid = 42
        app.may_save = Mock()
        app.say = Mock()
        app.flash_cards = Mock()
        app.flash = {}
        with patch.object(live, "fl_running", return_value=1), patch.object(live, "find_fl", return_value=None), \
                patch.object(gui.filedialog, "askopenfilename", return_value=""), patch.object(live, "send") as send:
            app.send()
        app.find_target.assert_called_once_with(for_pattern=True, drop_pid=None)
        app.may_save.assert_not_called()
        send.assert_not_called()
        self.assertFalse(app.sending)
        self.assertIn("已取消", app.say.call_args.args[0])

    def test_wait_timeout_uses_the_file_selected_after_a_manual_save(self):
        app = gui.App.__new__(gui.App)
        app.root = Mock()
        app.say = Mock()
        expected = live.Target("Project_1.flp", "A/Project_1.flp", 42, 1, 96, 8, 2)
        actual = live.Target("Project_1.flp", "B/Project_1.flp", 42, 2, 96, 16, 5)
        with patch.object(live, "find_target", side_effect=[live.SaveUnconfirmed("未检测到更新"), actual]) as find, \
                patch.object(gui, "SaveTimeoutDialog", return_value=SimpleNamespace(result=True)), \
                patch.object(gui.filedialog, "askopenfilename", return_value=actual.path):
            self.assertIs(app.save_target(expected), actual)
        self.assertEqual(find.call_args_list[0].kwargs["path"], expected.path)
        self.assertTrue(find.call_args_list[0].kwargs["save"])
        self.assertEqual(find.call_args_list[1].kwargs,
                         {"path": actual.path, "pid": 42, "hwnd": None, "confirmed_saved": True, "continue_log": True})

    def test_pattern_send_saves_before_reading_an_incomplete_target(self):
        root = hidden_root(self)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            src = directory / "Source.flp"
            dst = directory / "Project_15.flp"
            src.write_bytes(source().dump())
            compact = project([channel(i, f"Sampler {i}")[:4] for i in range(5)],
                              {1: ("Existing Pattern", [note(0, 1)])})
            self.assertGreater(sum(e.id == flp.CH_ENABLED for e in compact.events[:40]), 3)
            saved = compact.dump()
            partial = bytearray(saved + b"\xff\x18\0")
            struct.pack_into("<I", partial, 18, len(partial) - 22)
            dst.write_bytes(partial)
            recent = [str(dst)]
            with patch.object(gui, "HAVE_DND", False), patch.object(gui, "recent_projects", return_value=recent):
                app = gui.App(root, str(src))

            def save_target(hwnd):
                dst.write_bytes(saved)
                return live.KeyPostResult(key_down=True, key_up=True)

            app.save_first.set(True)
            app.select(["p1"])
            with patch("fltransfer.model.recent_projects", return_value=recent), \
                    patch.object(live, "_memo_path", return_value=directory / "targets.json"), \
                    patch.object(live, "last_save_log", ""), \
                    patch.object(live, "fl_windows", return_value=[(10, 42, f"{dst.name} - FL Studio")]), \
                    patch.object(live, "fl_blocked", return_value=False), \
                    patch.object(live, "find_fl", return_value="FL64.exe"), \
                    patch.object(live, "press_save", side_effect=save_target) as save, \
                    patch.object(live, "send") as send, \
                    patch.object(app, "show_in_fl", return_value=True), \
                    patch("fltransfer.export.drag_dir", return_value=directory):
                app.send()
                save.assert_called_once_with(10)
                send.assert_called_once()
                preset = Project.load(send.call_args.args[0])
                notes = next(e.data for e in preset.events if e.id == flp.PAT_NOTES)
                self.assertEqual([n[2] for n in NOTE_STRUCT.iter_unpack(notes)], [5, 6, 5])
                self.assertIn("工程读取成功", live.last_save_log)

    def test_drag_sends_pattern_to_the_drop_window_and_copies_the_attempt(self):
        root = hidden_root(self, dnd=gui.HAVE_DND)
        directory = live._memo_path().parent
        src = directory / "来源.flp"
        dst = directory / "Graze The Roof (2).zip"
        exe = directory / "FL64.exe"
        exe.touch()
        src.write_bytes(layered_source().dump())
        wins = [(10, 42, f"{dst.name} - FL Studio 2026")]
        sent = []

        def write_zip(p):
            with ZipFile(dst, "w", compression=ZIP_DEFLATED) as archive:
                archive.writestr("Graze The Roof.flp", p.dump())
                archive.writestr("sample.wav", b"Sample data")

        write_zip(source())

        def save(hwnd):
            self.assertEqual(hwnd, 10)
            write_zip(target())
            return live.KeyPostResult(key_down=True, key_up=True)

        def deliver(args, **kwargs):
            self.assertEqual(args[0], str(exe))
            path = args[1]
            sent.append(Project.load(path))
            code = 0 if app.midi_only.get() else 3221227010
            proc = Mock(returncode=code)
            proc.poll.return_value = code
            return proc

        with patch.object(gui, "recent_projects", return_value=[]):
            app = gui.App(root, str(src))
        root.update()
        app.redraw()
        app.canvas.winfo_id()
        x, y, _, _ = app.boxes["p1"]

        timestamp = 0

        def drag():
            nonlocal timestamp
            timestamp += 1000
            app.canvas.event_generate("<Button-1>", x=x + 30, y=y + 9, rootx=100, rooty=100, time=timestamp)
            app.canvas.event_generate("<B1-Motion>", x=x + 70, y=y + 9, rootx=140, rooty=100, time=timestamp + 50)
            self.assertEqual(app.carry, ["p1"])
            app.canvas.event_generate("<ButtonRelease-1>", x=180, y=150, rootx=640, rooty=400, time=timestamp + 200)
            self.assertFalse(app.carry)
            self.assertFalse(app.sending)

        app.save_first.set(True)
        with patch("fltransfer.model.recent_projects", return_value=[]), \
                patch.object(gui.filedialog, "askopenfilename", return_value=str(dst)) as choose, \
                patch.object(live, "fl_windows", side_effect=lambda: wins), \
                patch.object(live, "fl_blocked", return_value=False), \
                patch.object(live, "pointer_fl_pid", return_value=42), \
                patch.object(live, "find_fl", return_value=str(exe)), \
                patch.object(live, "press_save", side_effect=save) as pressed, \
                patch.object(live, "_helpers", []), \
                patch.object(live.subprocess, "Popen", side_effect=deliver) as forwarded, \
                patch.object(app, "show_in_fl", return_value=True), \
                patch("fltransfer.export.drag_dir", return_value=directory):
            for midi_only in (False, True):
                with self.subTest(midi_only=midi_only):
                    app.midi_only.set(midi_only)
                    drag()
                    p = sent[-1]
                    data = next(e.data for e in p.events if e.id == 224)
                    self.assertEqual([n[2] for n in NOTE_STRUCT.iter_unpack(data)],
                                     [2, 3, 4] if midi_only else [5, 2, 3])
                    imported = p.channels()
                    self.assertEqual(len(imported), 3 if midi_only else 4)
                    self.assertEqual(any(c["sample"] for c in imported), not midi_only)
                    self.assertEqual(imported[-1]["children"], [] if midi_only else [4, 3])
                    self.assertIn("拖入 Pattern", live.last_save_log)
                    self.assertIn(f"自动保存后读取目标 = {dst}", live.last_save_log)
                    self.assertIn("目标通道数 = 2", live.last_save_log)
                    self.assertIn(f"FL 传送进程退出码 = {0 if midi_only else 3221227010}", live.last_save_log)
                    self.assertIn("导入位置 = Pattern #2", live.last_save_log)
                    self.assertTrue(live.last_save_log.endswith("发送结果 = 导入成功"))
                    self.assertEqual(app.log_text, "导入成功")
            self.assertEqual(pressed.call_count, 2)
            self.assertEqual(forwarded.call_count, 2)
            choose.assert_called_once()
            self.assertEqual(choose.call_args.kwargs["initialfile"], dst.name)
            self.assertIn(("FL Studio 工程", ("*.flp", "*.zip")), choose.call_args.kwargs["filetypes"])

            wins.append((20, 77, "其它.flp - FL Studio"))
            drag()
            self.assertEqual(pressed.call_count, 2)
            self.assertEqual(forwarded.call_count, 2)
            self.assertIn("开着多个 FL Studio 窗口", live.last_save_log)
            self.assertNotIn("FL 传送进程退出码", live.last_save_log)
            with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as copy:
                app.copy_log_button.invoke()
                copy.assert_called_once_with(live.last_save_log)

    def test_mixed_batch_partial_handoff_is_identified_in_copyable_log(self):
        root = hidden_root(self)
        base = live._memo_path().parent
        src = base / "Source.flp"
        src.write_bytes(source().dump())
        current = live.Target("Target.flp", str(base / "Target.flp"), 42, 1, 96, 2, 1, hwnd=10)
        with patch.object(gui, "HAVE_DND", False), patch.object(gui, "recent_projects", return_value=[]):
            app = gui.App(root, str(src))
        app.select(["p1", "c1"])
        app.save_first.set(True)
        with patch.object(live, "fl_windows", return_value=[(10, 42, "Target.flp - FL Studio")]), \
                patch.object(live, "fl_blocked", return_value=False), \
                patch.object(app, "find_target", return_value=current), patch.object(app, "save_target", return_value=current), \
                patch.object(live, "find_fl", return_value="FL64.exe"), \
                patch.object(live, "send", side_effect=["FL64.exe", live.DeliveryUnconfirmed("仍在加载")]) as handoff, \
                patch("fltransfer.export.drag_dir", return_value=base / "out"):
            app.send()
        self.assertEqual(handoff.call_count, 2)
        self.assertIn("部分已发送", app.log_text)
        with patch.object(root, "clipboard_clear"), patch.object(root, "clipboard_append") as clipboard:
            app.copy_log_button.invoke()
        text = clipboard.call_args.args[0]
        self.assertIn("已完成发送 = Kick.fst", text)
        self.assertIn("发送结果 = 部分已发送", text)
        self.assertIn("Lead.fst 发送结果待确认", text)
        self.assertNotIn("发送结果 = 导入成功", text)

    def test_copy_log_from_timeout_dialog_and_main_window(self):
        root = hidden_root(self)
        with patch.object(gui, "HAVE_DND", False), patch.object(live, "last_save_log", ""):
            app = gui.App(root)
            self.assertEqual(app.copy_log_button.winfo_manager(), "pack")
            self.assertEqual(app.copy_log_button.pack_info()["side"], "right")
            with patch.object(root, "clipboard_clear") as clear:
                app.copy_log_button.invoke()
                clear.assert_not_called()
        self.assertIn("还没有日志", app.log_text)
        entry = "目标工程 = Project_1.flp\n修改时间有变化 = 否"
        dialog_feedback = []

        def exercise(dialog, parent):
            def copy_and_close():
                try:
                    dialog.initial_focus.invoke()
                    dialog_feedback.append(dialog.feedback.cget("text"))
                    dialog_feedback.append(dialog.winfo_exists())
                    dialog_feedback.append(dialog.result)
                finally:
                    dialog.cancel()
            parent.after_idle(copy_and_close)

        with patch.object(live, "last_save_log", entry), \
                patch.object(root, "clipboard_clear") as clear, patch.object(root, "clipboard_append") as append:
            with patch.object(gui.simpledialog, "_place_window", side_effect=exercise), \
                    patch.object(gui.SaveTimeoutDialog, "wait_visibility"), \
                    patch.object(gui.SaveTimeoutDialog, "grab_set"):
                gui.SaveTimeoutDialog(app, "未检测到目标工程重新保存。")
            self.assertEqual(dialog_feedback, ["已复制本次日志，可直接粘贴。", 1, None])
            append.assert_called_once_with(entry)

            app.say("已取消发送。", "bad")
            self.assertEqual(app.copy_log_button.winfo_manager(), "pack")
            app.copy_log_button.invoke()
            self.assertEqual(clear.call_count, 2)
            self.assertEqual(append.call_count, 2)
            append.assert_called_with(entry)


if __name__ == "__main__":
    unittest.main()
