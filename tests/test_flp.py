"""Container tests that need no FL Studio files."""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from fltransfer.flp import Event, FLPError, FL_VERSION_BANNER, NOTE_STRUCT, Project  # noqa: E402


def build():
    note = NOTE_STRUCT.pack(96, 0x4000, 3, 48, 60, 0, 120, 0, 64, 0, 64, 100, 128, 128)
    ev = [
        Event(199, b"25.2.5.5319\0"),
        Event(65, struct.pack("<H", 1)),
        Event(224, note * 2),
        Event(64, struct.pack("<H", 3)),
        Event(21, b"\0"),
        Event(203, "Kick".encode("utf-16-le") + b"\0\0"),
        Event(196, "C:\\s\\kick.wav".encode("utf-16-le") + b"\0\0"),
        Event(213, bytes(300)),  # needs a two byte varint
        Event(65, struct.pack("<H", 1)),
        Event(193, "Drums".encode("utf-16-le") + b"\0\0"),
    ]
    return Project(0, 1, 96, ev)


class ContainerTest(unittest.TestCase):
    def test_incomplete_header_and_unterminated_event_length_are_reported(self):
        saved = build().dump()
        for end in (4, 9, 17, 21):
            with self.subTest(end=end), self.assertRaisesRegex(FLPError, "header is incomplete"):
                Project.parse(saved[:end])
        bad = bytearray(saved + b"\xff\x81")
        struct.pack_into("<I", bad, 18, len(bad) - 22)
        with self.assertRaisesRegex(FLPError, r"invalid length for event 255 at byte \d+ .*FL 25\.2\.5\.5319"):
            Project.parse(bad)

    def test_event_size_error_reports_saved_version_and_remaining_bytes(self):
        bad = bytearray(build().dump() + b"\xff\x18\0")
        struct.pack_into("<I", bad, 18, len(bad) - 22)
        with self.assertRaisesRegex(FLPError, r"event 255 runs past .*needs 24 bytes, 1 available, saved with FL"):
            Project.parse(bad)

    def test_roundtrip(self):
        raw = build().dump()
        again = Project.parse(raw)
        self.assertEqual(again.dump(), raw)
        self.assertEqual(len(again.events), 10)
        self.assertEqual(len(again.events[7].data), 300)

    def test_views(self):
        p = Project.parse(build().dump())
        self.assertEqual(p.version, "25.2.5.5319")
        (ch,) = p.channels()
        self.assertEqual((ch["iid"], ch["type"], ch["name"]), (3, 0, "Kick"))
        self.assertEqual(ch["sample"], "C:\\s\\kick.wav")
        pat = p.patterns()[1]
        self.assertEqual((pat["name"], pat["notes"], pat["channels"]), ("Drums", 2, {3}))
        self.assertEqual(pat["length"], 144)

    def test_fl25_version_banner_is_one_extended_event(self):
        p = build()
        text = "FL Studio 25.2.5.5319.5319".encode("utf-16-le") + b"\0\0"
        p.events.insert(1, Event(FL_VERSION_BANNER, text))
        raw = p.dump()
        self.assertIn(b"\xac\x01\x01\x00\xc0\x36F\x00L\x00", raw)
        again = Project.parse(raw)
        self.assertEqual([e.id for e in again.events[:3]], [199, FL_VERSION_BANNER, 65])
        self.assertEqual(again.events[1].data, text)
        self.assertEqual(again.patterns()[1]["notes"], 2)
        self.assertEqual(again.dump(), raw)

    def test_older_versions_keep_four_bytes(self):
        p = build()
        p.events[0] = Event(199, b"24.2.99.4720\0")
        p.events.insert(1, Event(172, b"\x01\x01\x00\xc0"))
        again = Project.parse(p.dump())
        self.assertEqual(again.events[1].data, b"\x01\x01\x00\xc0")
        self.assertEqual(again.events[2].id, 65)

    def test_fl26_keeps_extended_payloads_out_of_the_pattern_stream(self):
        p = build()
        p.events[0] = Event(199, b"26.1.0.5530\0")
        raw = p.dump()
        insertion = 24 + len(p.events[0].data)
        # The old reader can see the fixed payload bytes as a 10-byte note block or
        # a huge event 255. Neither byte belongs to the base event stream.
        extensions = bytes.fromhex(
            "ac 00 01 00 00 e0 0a 00 43 01 00 43 01 00 43 01 00 "
            "ac 00 01 00 40 34 12 "
            "ac 00 01 00 80 ff ff ff ff 58 00 00 "
            "ac 02 01 00 c0 02 ab cd"
        )
        raw = bytearray(raw[:insertion] + extensions + raw[insertion:])
        struct.pack_into("<I", raw, 18, len(raw) - 22)
        parsed = Project.parse(bytes(raw))
        self.assertEqual(parsed.dump(), bytes(raw))
        self.assertEqual(parsed.sanity(), [])
        props = [e for e in parsed.events if e.id > 0xff]
        self.assertEqual([(e.id, len(e.data)) for e in props],
                         [(0x100, 1), (0x40000100, 2), (0x80000100, 4), (0xc0000102, 2)])
        self.assertEqual([e.value for e in props[:3]], [224, 0x1234, 0xffffffff])
        self.assertEqual(props[0].offset, insertion)
        self.assertEqual(parsed.patterns()[1]["notes"], 2)

    def test_incomplete_extended_id_is_rejected_at_its_original_offset(self):
        p = build()
        p.events[0] = Event(199, b"26.1.0.5530\0")
        raw = bytearray(p.dump() + b"\xac\x00\x01")
        struct.pack_into("<I", raw, 18, len(raw) - 22)
        with self.assertRaisesRegex(FLPError, rf"incomplete extended event ID at byte {len(raw) - 3}"):
            Project.parse(raw)

    def test_channel_flags_before_any_channel_still_fail_sanity(self):
        p = build()
        p.events[0] = Event(199, b"24.2.99.4720\0")
        p.events[1:1] = [Event(0, b"\1")] * 4
        problems = Project.parse(p.dump()).sanity()
        self.assertTrue(any("before the first channel" in problem for problem in problems))

    def test_rejects_garbage(self):
        with self.assertRaises(FLPError):
            Project.parse(b"RIFF" + bytes(40))
        raw = build().dump()
        with self.assertRaises(FLPError):
            Project.parse(raw[:-5])


if __name__ == "__main__":
    unittest.main()
