import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from test_transfer import W, channel, layered_source, project, source  # noqa: E402
from fltransfer import export  # noqa: E402
from fltransfer.flp import FL_VERSION_BANNER, NOTE_STRUCT, Project  # noqa: E402
from fltransfer.transfer import TransferError  # noqa: E402


class ExportTest(unittest.TestCase):
    def test_score_holds_one_channels_notes(self):
        raw = export.score(source(), 1, 0)
        p = Project.parse(raw)
        self.assertEqual((p.format, p.n_channels, p.ppq), (16, 1, 96))
        self.assertEqual([e.id for e in p.events], [199, FL_VERSION_BANNER, 65, 224])
        self.assertEqual(p.events[2].value, 0)
        data = p.events[-1].data
        notes = [NOTE_STRUCT.unpack_from(data, o) for o in range(0, len(data), 24)]
        self.assertEqual([(n[0], n[2]) for n in notes], [(0, 0), (96, 0)])   # Kick notes only, channel field 0
        hat = Project.parse(export.score(source(), 1, 2)).events[-1].data
        self.assertEqual(NOTE_STRUCT.unpack_from(hat)[:3:2], (48, 0))

    def test_score_refuses_empty(self):
        with self.assertRaises(TransferError):
            export.score(source(), 1, 1)
        with self.assertRaises(TransferError):
            export.score(source(), 3, 0)

    def test_ppq_keeps_short_notes_and_original_zero_length_in_both_routes(self):
        from fltransfer.transfer import Transfer
        from test_transfer import note
        src = project([channel(0, "Piano")], {1: ("Short", [note(0, 0, 1), note(8, 0, 0)])}, ppq=96)
        dst = project([channel(0, "Existing")], {}, ppq=24)
        transfer = Transfer(src, dst)
        transfer.add_pattern(1)
        transfer.verify()
        preset, _ = export.pattern_preset(src, [1], 1, 1, 24)
        for result in (Project.parse(preset), dst):
            data = next(e.data for e in result.events if e.id == 224)
            self.assertEqual([(n[0], n[2], n[3]) for n in NOTE_STRUCT.iter_unpack(data)], [(0, 1, 1), (2, 1, 0)])

    def test_last_pattern_number_and_batch_overflow(self):
        from fltransfer.transfer import Transfer
        src = source()
        for first, numbers in [(999, [1, 2]), (1000, [1])]:
            with self.subTest(first=first), self.assertRaisesRegex(TransferError, "999"):
                export.pattern_preset(src, numbers, 1, first)
        raw, _ = export.pattern_preset(src, [1], 1, 999)
        self.assertEqual(set(Project.parse(raw).patterns()), {999})
        dst = project([channel(0, "Existing")], {999: ("Keep", [])})
        before = dst.dump()
        with self.assertRaisesRegex(TransferError, "999"):
            Transfer(src, dst).add_pattern(1)
        self.assertEqual(dst.dump(), before)

    def test_pattern_layer_requires_real_supported_children(self):
        for reference in (99, 3):
            with self.subTest(reference=reference):
                p = layered_source()
                next(e for e in p.events if e.id == 94).data = W(reference)
                with self.assertRaisesRegex(TransferError, r"Layer「Layer Lead」.*子通道"):
                    export.pattern_preset(p, [1], 0, 1)
                raw, _ = export.pattern_preset(p, [1], 0, 1, midi_only=True)
                self.assertEqual(Project.parse(raw).patterns()[1]["notes"], 3)

    def test_relative_sample_is_resolved_from_source_even_when_cwd_has_a_copy(self):
        from contextlib import chdir
        from test_transfer import note
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            srcdir = base / "Music"
            srcdir.mkdir()
            correct = srcdir / "Kick.wav"
            correct.write_bytes(b"source sample")
            (base / "Kick.wav").write_bytes(b"unrelated sample")
            path = srcdir / "Song.flp"
            p = project([channel(0, "Kick", sample="Kick.wav")], {1: (None, [note(0, 0)])})
            with chdir(base), patch.object(export, "drag_dir", return_value=base / "out"):
                single = export.write_preset(p, path, 0)
                pattern, _ = export.write_pattern_preset(p, path, [1], 2, 3)
                for preset in (single, pattern):
                    self.assertEqual(Path(Project.load(preset).channels()[0]["sample"]), correct)

    def test_preset_is_the_channel_block(self):
        src = source()
        p = Project.parse(export.channel_preset(src, 0))
        self.assertEqual(p.format, 32)
        self.assertEqual([e.id for e in p.events[:3]], [199, FL_VERSION_BANNER, 64])
        (ch,) = p.channels()
        self.assertEqual((ch["name"], ch["sample"]), ("Kick", "C:\\smp\\kick.wav"))
        self.assertEqual(p.events[-1].id, 51)
        with self.assertRaises(TransferError):
            export.channel_preset(src, 3)          # layer

    def test_names_and_paths(self):
        self.assertEqual(export.safe_name('a/b:c*?"', "x"), "a_b_c___")
        self.assertEqual(export.safe_name("  ", "x"), "x")
        got = export.expand_fl_path("%FLStudioFactoryData%\\Data\\hat.wav", "D:\\FL", "C:\\U")
        self.assertEqual(got, "D:\\FL\\Data\\hat.wav")
        self.assertEqual(export.expand_fl_path("C:\\a.wav", "D:\\FL", "C:\\U"), "C:\\a.wav")

    def test_relocated_samples_preserve_kit_and_report_ambiguous_duplicates(self):
        from test_transfer import note
        with tempfile.TemporaryDirectory() as tmp, patch.object(export, "_nearby", {}):
            base = Path(tmp)
            for kit in ("Kit A", "Kit B"):
                (base / kit).mkdir()
                (base / kit / "Kick.wav").touch()
            path = base / "Song.flp"
            stored = r"X:\Old\Kit B\Kick.wav"
            p = project([channel(0, "Kick", sample=stored)], {1: ("Beat", [note(0, 0)])})
            with patch.object(export, "drag_dir", return_value=base / "out"):
                preset, _ = export.write_pattern_preset(p, path, [1], 4, 2)
                self.assertEqual(Path(Project.load(preset).channels()[0]["sample"]), base / "Kit B" / "Kick.wav")
                ambiguous = project([channel(0, "Kick", sample=r"X:\Old\Other\Kick.wav")], {1: ("Beat", [note(0, 0)])})
                self.assertIsNone(export.sample_file(ambiguous, path, 0))
                with self.assertRaisesRegex(TransferError, "多份同名采样 Kick.wav"):
                    export.write_pattern_preset(ambiguous, path, [1], 4, 2)
                with self.assertRaisesRegex(TransferError, "多份同名采样 Kick.wav"):
                    export.write_preset(ambiguous, path, 0)
                midi, _ = export.write_pattern_preset(ambiguous, path, [1], 4, 2, midi_only=True)
                self.assertEqual(Project.load(midi).channels()[0]["sample"], "")

    def test_write_files(self):
        src = source()
        f = export.write_score(src, "/tmp/My Song.flp", 1, 0)
        self.assertEqual(f.name, "Drums - Kick.fsc")
        self.assertEqual(Project.load(f).format, 16)
        g = export.write_preset(src, "/tmp/My Song.flp", 0)
        self.assertEqual(g.name, "Kick.fst")
        self.assertIsNone(export.sample_file(src, "/tmp/My Song.flp", 0))

    def test_equal_channel_names_and_repeated_pattern_sends_keep_their_own_files(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(export.tempfile, "gettempdir", return_value=folder):
            p = project([channel(0, "Same", sample="first.wav"), channel(1, "Same", sample="second.wav")], {})
            path = Path(folder) / "Source.flp"
            first = export.write_preset(p, path, 0)
            second = export.write_preset(p, path, 1)
            self.assertEqual(first.name, second.name)
            self.assertNotEqual(first, second)
            self.assertEqual(Project.load(first).channels()[0]["sample"], "first.wav")
            self.assertEqual(Project.load(second).channels()[0]["sample"], "second.wav")
            leading, _ = export.write_pattern_preset(source(), path, [1], 2, 3)
            following, _ = export.write_pattern_preset(source(), path, [1], 7, 5)
            self.assertEqual(leading.name, following.name)
            for preset, expected in [(leading, 2), (following, 7)]:
                data = next(e.data for e in Project.load(preset).events if e.id == 224)
                self.assertEqual(NOTE_STRUCT.unpack_from(data)[2], expected)


if __name__ == "__main__":
    unittest.main()
