from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from . import bench_exam as exam


def bundle(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


class ExamVerificationTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def test_partial_tree_is_not_success_and_control_file_is_required(self):
        archive = bundle({"W03/": b""})
        self.assertEqual(exam.verify_files(self.folder, "W03", "A", archive),
                         dict(preserved=True, artifact_ok=False))
        self.assertEqual(exam.verify_files(self.folder, "W03", "C", archive),
                         dict(preserved=False, artifact_ok=False))

    def test_copies_are_checked_by_content_and_unchanged_sources(self):
        originals = {f"Вход/{i}": b"x" * i for i in range(1, 7)}
        archive = bundle({"W04/" + name: body for name, body in originals.items()})
        for directory in ("Вход", "Топ-5"):
            (self.folder / directory).mkdir()
        for name, body in originals.items():
            (self.folder / name).write_bytes(body)
            if len(body) > 1:
                (self.folder / "Топ-5" / Path(name).name).write_bytes(body)
        self.assertTrue(exam.verify_files(self.folder, "W04", "A", archive)["artifact_ok"])
        (self.folder / "Топ-5" / "2").write_bytes(b"yy")
        self.assertFalse(exam.verify_files(self.folder, "W04", "A", archive)["artifact_ok"])
        (self.folder / "Вход" / "1").write_bytes(b"y")
        self.assertFalse(exam.verify_files(self.folder, "W04", "A", archive)["preserved"])

    def test_nested_dates_wrong_month_added_file_or_corrupt_result(self):
        included = {"sample.txt": b"Date 14.03.2026"}
        original = bundle({"inner.zip": bundle(dict(included, other=b"Date 14.02.2026")),
                           "march.txt": b"Date 14.03.2025"})
        archive = bundle({"W09/Вход.zip": original})
        (self.folder / "Вход.zip").write_bytes(original)
        for data, valid in ((bundle(included), True), (bundle(dict(included, extra=b"x")), False), (b"oops", False)):
            (self.folder / "Март.zip").write_bytes(data)
            self.assertEqual(exam.verify_files(self.folder, "W09", "A", archive)["artifact_ok"], valid)

    def test_modified_input_pack_rejected_before_unpack(self):
        (self.folder / "Tabrin-Benchmark.xlsx").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "Другая редакция"):
            exam.source_material(self.folder)
