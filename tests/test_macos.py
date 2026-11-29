import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fltransfer import audition, export, live, macos  # noqa: E402
from fltransfer.flp import Project  # noqa: E402
from fltransfer.model import Source  # noqa: E402
from test_transfer import channel, note, project, target  # noqa: E402


class MacTest(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(self.folder)

    def test_custom_app_bundle_uses_its_metadata(self):
        app = self.root / "FL Renamed.app"
        exe = app / "Contents" / "MacOS" / "OsxFL"
        exe.parent.mkdir(parents=True)
        exe.touch()
        info = {"CFBundleIdentifier": macos.FL_BUNDLE_ID, "CFBundleExecutable": "OsxFL"}
        plist = app / "Contents" / "Info.plist"
        plist.write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        self.assertTrue(macos.is_fl_app(str(app)))
        info["CFBundleIdentifier"] = "com.example.other"
        plist.write_bytes(plistlib.dumps(info))
        self.assertFalse(macos.is_fl_app(str(app)))

    def test_live_handoff_uses_open_and_refuses_an_ambiguous_receiver(self):
        preset = self.root / "合成器.fst"
        preset.touch()
        fl = str(self.root / "FL Studio 2025.app")
        with patch.object(sys, "platform", "darwin"), \
                patch.object(macos, "is_fl_app", return_value=True), \
                patch.object(macos, "running_fl", return_value={42: fl}) as running, \
                patch.object(live, "mark_unsure") as unsure, \
                patch.object(live, "_helpers", []), patch.object(live.subprocess, "Popen") as process:
            live.send(preset, exe=fl)
            process.assert_called_once_with(["/usr/bin/open", "-a", fl, str(preset.resolve())], close_fds=True)
            unsure.assert_called_once()
            running.return_value[43] = str(self.root / "FL Studio Beta.app")
            with self.assertRaisesRegex(live.LiveError, "多个 FL Studio"):
                live.send(preset, exe=fl)
            self.assertEqual(process.call_count, 1)

    def test_live_target_uses_document_path_even_with_the_same_file_name(self):
        correct = self.root / "Song.flp"
        wrong = self.root / "Other" / correct.name
        wrong.parent.mkdir()
        for path in (correct, wrong):
            path.touch()
        window = (42, 42, "Song.flp - FL Studio")
        with patch.object(sys, "platform", "darwin"), \
                patch.object(macos, "document_path", return_value=str(correct)), \
                patch.object(macos, "accessibility", return_value=True), \
                patch.object(live, "fl_windows", return_value=[window]):
            self.assertEqual(live.locate_target(known=[str(wrong)]).path, str(correct))
            with self.assertRaisesRegex(live.LiveError, "另一份工程"):
                live.locate_target(path=wrong)

    def test_relocated_windows_sample_survives_preset_and_project_merge(self):
        audio = self.root / "Kit" / "底鼓.wav"
        audio.parent.mkdir()
        audio.touch()
        path = self.root / "Source.flp"
        src = project([channel(0, "Kick", sample=r"X:\Old\Kit\底鼓.wav")],
                      {1: ("Beat", [note(0, 0)])})
        path.write_bytes(src.dump())
        dst = self.root / "Target.flp"
        original = target().dump()
        dst.write_bytes(original)
        with patch.object(sys, "platform", "darwin"), patch.object(export, "drag_dir", return_value=self.root / "out"):
            source = Source(path)
            clip = next(c for c in source.clips() if c.key == "c0")
            self.assertEqual(Path(clip.sample), audio)
            preset = source.drag_file("c0")
            merged, _ = source.merge_into(str(dst), ["p1"])
        self.assertEqual(Path(Project.load(preset).channels()[0]["sample"]), audio)
        self.assertEqual(Path(Project.load(merged).channels()[-1]["sample"]), audio)
        self.assertEqual(dst.read_bytes(), original)

    def test_audition_tracks_seek_and_stops_at_the_preview_limit(self):
        player = Mock()
        player.duration.return_value = 300
        player.isPlaying.return_value = True
        output = audition._MacAudio(player, None, at=0.5)
        player.setCurrentTime_.assert_called_once_with(150)
        self.assertTrue(output.cut)
        player.currentTime.return_value = 175
        self.assertEqual(output.position(), 175)
        self.assertFalse(output.done())
        player.currentTime.return_value = 270
        self.assertTrue(output.done())
        output.close()
        player.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
