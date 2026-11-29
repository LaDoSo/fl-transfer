import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from test_transfer import channel, layered_source, note, project, source, target  # noqa: E402
from fltransfer import live  # noqa: E402
from fltransfer.flp import Event, NOTE_STRUCT, Project  # noqa: E402
from fltransfer.model import PRESET, SAMPLE, Source  # noqa: E402
from fltransfer.transfer import TransferError  # noqa: E402


class ModelTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.src_path = Path(self.dir.name) / "A.flp"
        self.dst_path = Path(self.dir.name) / "B.flp"
        self.src_path.write_bytes(source().dump())
        self.dst_path.write_bytes(target().dump())
        self.s = Source(self.src_path)

    def tearDown(self):
        self.dir.cleanup()

    def test_rows(self):
        rows = {r.key: r for r in self.s.rows()}
        self.assertEqual(list(rows), ["c0", "c1", "c2", "c3", "p1", "p1c0", "p1c2", "p2", "p3"])
        self.assertTrue(rows["c0"].draggable and rows["c1"].draggable)
        self.assertFalse(rows["c3"].draggable)                 # layer
        self.assertFalse(rows["p1"].draggable)                 # two channels: drag the parts
        self.assertEqual((rows["p1c0"].parent, rows["p1c0"].detail), ("p1", "2 个音符"))
        self.assertTrue(rows["p2"].draggable)                  # single channel
        self.assertFalse(rows["p3"].draggable)                 # no notes
        self.assertIn("kick.wav", rows["c0"].detail)

    def test_drag_files(self):
        f = self.s.drag_file("p1c2")
        self.assertEqual(f.name, "Drums - Hat.fsc")
        self.assertEqual(Project.load(f).format, 16)
        self.assertEqual(self.s.drag_file("p2").name, "Pattern 2 - Lead.fsc")
        self.assertEqual(self.s.drag_file("c0", PRESET).name, "Kick.fst")
        with self.assertRaises(TransferError):
            self.s.drag_file("c0", SAMPLE)                     # sample file is not on this machine
        with self.assertRaises(TransferError):
            self.s.drag_file("p1")

    def test_merge_into_writes_new_file_only(self):
        before = self.dst_path.read_bytes()
        out, report = self.s.merge_into(str(self.dst_path), ["p1", "c1"])
        self.assertEqual(out.name, "B (transfer).flp")
        self.assertEqual(self.dst_path.read_bytes(), before)
        p = Project.load(out)
        self.assertEqual([c["name"] for c in p.channels()], ["Sampler", "Bass", "Lead", "Kick", "Hat"])
        self.assertEqual(len(report.patterns), 1)

    def test_midi_only_merge_adds_empty_samplers_and_leaves_target_file_intact(self):
        original = self.dst_path.read_bytes()
        out, report = self.s.merge_into(str(self.dst_path), ["p1", "p2", "c1"], midi_only=True)
        self.assertEqual(self.dst_path.read_bytes(), original)
        result = Project.load(out)
        added = result.channels()[2:]
        self.assertEqual([(c["name"], c["type"], c["sample"]) for c in added],
                         [("Kick", 0, ""), ("Hat", 0, ""), ("Lead", 0, "")])
        self.assertEqual(result.patterns()[2]["channels"], {2, 3})
        self.assertEqual(result.patterns()[3]["channels"], {4})
        self.assertEqual(report.missing_samples, [])

    def test_mixed_patterns_send_with_layer_children_and_independent_notes(self):
        p = layered_source()
        self.src_path.write_bytes(p.dump())
        src = Source(self.src_path)
        base = self.src_path.parent
        for name in ("Child A.wav", "Child B.wav"):
            (base / name).touch()
        receiver = live.Target("B.flp", str(self.dst_path), 42, 1, 192, 5, 3)
        with patch("fltransfer.export.drag_dir", return_value=base / "out"):
            [(path, added, patterns)] = src.send_plan(["p1", "p2", "c4"], receiver)
            [(midi, midi_count, _)] = src.send_plan(["p1", "p2", "c4"], receiver, midi_only=True)
        self.assertEqual((added, patterns), (5, 2))
        result = Project.load(path)
        imported = result.channels()
        self.assertEqual([c["name"] for c in imported],
                         ["Independent Synth", "Child A", "Child B", "Layer Lead", "Layer Accent"])
        self.assertEqual([c["children"] for c in imported[3:]], [[7, 6], [7]])
        self.assertEqual(sum(e.id == 94 for e in result.events), 3)
        self.assertEqual([c["sample"] for c in imported[1:3]],
                         [str(base / "Child A.wav"), str(base / "Child B.wav")])
        first_notes = next(e.data for e in result.events if e.id == 224)
        self.assertEqual([(n[0], n[2]) for n in NOTE_STRUCT.iter_unpack(first_notes)], [(0, 8), (48, 5), (96, 6)])
        self.assertEqual(result.patterns()[5]["channels"], {9})
        flags = [e.value for e in result.events if e.id == 144]
        self.assertEqual(flags, [3, 3])
        just_notes = Project.load(midi)
        self.assertEqual(midi_count, 4)
        self.assertTrue(all(c["type"] == 0 and not c["sample"] and not c["children"] for c in just_notes.channels()))
        self.assertEqual(just_notes.patterns()[4]["channels"], {5, 6, 7})

    def test_reload_on_change(self):
        self.assertFalse(self.s.changed_on_disk())
        import os
        os.utime(self.src_path, (1, 1))
        self.assertTrue(self.s.changed_on_disk())
        self.s.load()
        self.assertFalse(self.s.changed_on_disk())

    def test_legacy_playlist_boundaries_keep_tracks_out_of_exported_channels(self):
        from fltransfer import export
        for has_playlist in (True, False):
            with self.subTest(has_playlist=has_playlist):
                old = project([channel(0, "Lead", kind=2)], {4: ("Notes", [note(0, 0)])}, version=b"12.5.0.59\0")
                old.events = [e for e in old.events if e.id not in (99, 241) and (has_playlist or e.id != 233)]
                old.events.append(Event(203, "Mixer effect".encode("utf-16-le")))
                self.src_path.write_bytes(old.dump())
                s = Source(self.src_path)
                self.assertEqual(s.clips()[0].notes, ((0, 24, 60, 0),))
                for mode in (False, True):
                    raw, _ = export.pattern_preset(s.project, [4], 5, 3, 96, midi_only=mode)
                    result = Project.parse(raw)
                    self.assertEqual(result.patterns()[3]["channels"], {5})
                    self.assertEqual(result.channels()[0]["type"], 0 if mode else 2)
                    self.assertTrue({233, 238}.isdisjoint(e.id for e in result.events))

    def test_pattern_preview_and_export_can_read_an_extension_before_notes(self):
        from fltransfer import export
        p = project([channel(0, "Sampler")], {1: ("Test", [note(0, 0)])}, version=b"26.1.0.5530\0")
        notes = next(i for i, e in enumerate(p.events) if e.id == 224)
        p.events.insert(notes, Event(0x100, b"\xe0"))
        self.src_path.write_bytes(p.dump())
        source_project = Source(self.src_path)
        self.assertEqual(source_project.clips()[0].notes, ((0, 24, 60, 0),))
        raw, _ = export.pattern_preset(source_project.project, [1], 5, 3, 96)
        self.assertEqual(Project.parse(raw).patterns()[3]["channels"], {5})


class ClipTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        (self.root / "samples").mkdir()
        (self.root / "samples" / "kick.wav").write_bytes(b"RIFF")
        self.path = self.root / "A.flp"
        self.path.write_bytes(source().dump())
        self.s = Source(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_clips(self):
        clips = {c.key: c for c in self.s.clips()}
        self.assertEqual([c.key for c in self.s.clips()], ["p1", "p2", "p3", "c0", "c2", "c1", "c3"])
        self.assertEqual([clips[k].kind for k in ("p1", "c0", "c1", "c3")], ["pattern", "audio", "plugin", "other"])
        p1 = clips["p1"]
        self.assertEqual([n[0] for n in p1.notes], [0, 48, 96])
        self.assertEqual([n[3] for n in p1.notes], [0, 2, 0])
        self.assertEqual(p1.channels, ((0, "Kick"), (2, "Hat")))
        self.assertEqual(p1.length % (self.s.project.ppq * 4), 0)
        self.assertGreaterEqual(p1.length, 96)
        self.assertFalse(clips["p3"].enabled)
        self.assertFalse(clips["c3"].enabled)

    def test_sample_found_next_to_project(self):
        clips = {c.key: c for c in self.s.clips()}
        self.assertEqual(Path(clips["c0"].sample), self.root / "samples" / "kick.wav")   # C:\smp\kick.wav is gone
        self.assertEqual(clips["c0"].sample_name, "kick.wav")
        self.assertEqual(clips["c2"].sample, "")
        self.assertEqual(clips["c2"].sample_name, "hat.wav")

    def test_preset_points_at_the_found_sample(self):
        from unittest import mock
        with mock.patch("fltransfer.export.drag_dir", return_value=self.root):
            preset = Project.load(self.s.files_for("c0")[0])
            sample = self.s.files_for("c0", SAMPLE)
            with self.assertRaises(TransferError):                # a pattern never leaves as a bare file
                self.s.files_for("p1")
            fallback = self.s.files_for("c2", SAMPLE)             # no file on disk: falls back to the preset
        self.assertEqual(preset.channels()[0]["sample"], str(self.root / "samples" / "kick.wav"))
        self.assertEqual(preset.sanity(), [])
        self.assertEqual(sample, [self.root / "samples" / "kick.wav"])
        self.assertEqual([f.suffix for f in fallback], [".fst"])


if __name__ == "__main__":
    unittest.main()
