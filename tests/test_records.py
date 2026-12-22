import tempfile
import unittest
from pathlib import Path

from helpers import record_text, write_record

from heapline_gate.records import COLUMNS, COLUMNS_V1, MAGIC_V1, read_record, read_records


class ReadRecordTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_valid(self):
        path = write_record(self.dir, "a.1.csv", peak=123456, live=42)
        record = read_record(path)
        self.assertEqual(record.peak_heap_bytes, 123456)
        self.assertEqual(record.live_heap_at_exit_bytes, 42)

    def test_resident_set_peak(self):
        self.assertEqual(read_record(write_record(self.dir, "a.1.csv", rss=77)).vmhwm_bytes, 77)

    def test_unavailable_resident_set_peak_is_none(self):
        for rss in ("-1", "", "n/a"):
            with self.subTest(rss=rss):
                self.assertIsNone(read_record(write_record(self.dir, "a.1.csv", rss=rss)).vmhwm_bytes)

    def test_refuses_other_version(self):
        path = write_record(self.dir, "a.1.csv", magic="# heapline 3")
        with self.assertRaisesRegex(ValueError, "unsupported format version"):
            read_record(path)

    def test_reads_version_1(self):
        values = ["0", "h", "1", "", "1.0", "5", "4", "2048", "0.5", "16", "1", "1"]
        path = write_record(self.dir, "a.1.csv", magic=MAGIC_V1, columns=COLUMNS_V1, values=values)
        record = read_record(path)
        self.assertEqual(record.peak_heap_bytes, 2048)
        self.assertEqual(record.live_heap_at_exit_bytes, 16)

    def test_reads_snapshot(self):
        values = ["0", "h", "1", "", "1.0", "5", "4", "2048", "0.5", "16", "1", "1", "0"]
        path = write_record(self.dir, "a.1.csv", values=values)
        record = read_record(path)
        self.assertFalse(record.complete)
        self.assertEqual(record.peak_heap_bytes, 2048)

    def test_complete_records(self):
        self.assertTrue(read_record(write_record(self.dir, "a.1.csv")).complete)
        values = ["0", "h", "1", "", "1.0", "5", "4", "2048", "0.5", "16", "1", "1"]
        path = write_record(self.dir, "b.1.csv", magic=MAGIC_V1, columns=COLUMNS_V1, values=values)
        self.assertTrue(read_record(path).complete)

    def test_ignores_lines_after_the_third(self):
        # A snapshot rewritten in place over a longer one, killed mid-write.
        path = self.dir / "a.1.csv"
        text = record_text(peak=4096, complete=False).encode("utf-8")
        for tail in (b"8888,0\n", b"node-a,1,,1.0\xff\xfe\x00", b"\n\n# heapline 1\nrank\n"):
            with self.subTest(tail=tail):
                path.write_bytes(text + tail)
                record = read_record(path)
                self.assertEqual(record.peak_heap_bytes, 4096)
                self.assertFalse(record.complete)

    def test_windows_line_ends(self):
        path = self.dir / "a.1.csv"
        path.write_bytes(record_text(peak=77).replace("\n", "\r\n").encode("utf-8"))
        self.assertEqual(read_record(path).peak_heap_bytes, 77)

    def test_refuses_bad_complete(self):
        values = ["0", "h", "1", "", "1.0", "5", "4", "2048", "0.5", "16", "1", "1", "yes"]
        path = write_record(self.dir, "a.1.csv", values=values)
        with self.assertRaisesRegex(ValueError, "neither 0 nor 1"):
            read_record(path)

    def test_refuses_foreign_csv(self):
        path = self.dir / "other.csv"
        path.write_text("a,b\n1,2\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not a heapline record"):
            read_record(path)

    def test_refuses_empty_file(self):
        path = self.dir / "empty.csv"
        path.write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            read_record(path)

    def test_refuses_added_column(self):
        path = write_record(self.dir, "a.1.csv", columns=COLUMNS + ["extra"])
        with self.assertRaisesRegex(ValueError, "unexpected columns"):
            read_record(path)

    def test_refuses_truncated_values(self):
        path = self.dir / "a.1.csv"
        text = record_text()
        path.write_text(text.rsplit("\n", 2)[0] + "\n0,node-a,1\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "fields"):
            read_record(path)

    def test_refuses_header_only(self):
        path = self.dir / "a.1.csv"
        path.write_text("\n".join(record_text().splitlines()[:2]) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            read_record(path)

    def test_refuses_non_integer_peak(self):
        values = ["0", "h", "1", "", "1.0", "5", "4", "lots", "0.5", "10", "1", "1", "1"]
        path = write_record(self.dir, "a.1.csv", values=values)
        with self.assertRaisesRegex(ValueError, "not an integer"):
            read_record(path)

    def test_refuses_negative_heap(self):
        for peak, live in ((-1, 10), (10, -1)):
            with self.subTest(peak=peak, live=live):
                path = write_record(self.dir, "a.1.csv", peak=peak, live=live)
                with self.assertRaisesRegex(ValueError, "negative"):
                    read_record(path)

    def test_directory_skips_bad_files_and_reports_them(self):
        write_record(self.dir, "good.1.csv")
        write_record(self.dir, "bad.2.csv", magic="# heapline 9")
        (self.dir / "notes.txt").write_text("ignored", encoding="utf-8")
        records, errors = read_records(self.dir)
        self.assertEqual([r.path.name for r in records], ["good.1.csv"])
        self.assertEqual(len(errors), 1)
        self.assertIn("bad.2.csv", errors[0])

    def test_missing_directory_gives_nothing(self):
        records, errors = read_records(self.dir / "absent")
        self.assertEqual((records, errors), ([], []))


if __name__ == "__main__":
    unittest.main()
