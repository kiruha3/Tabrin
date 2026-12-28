from contextlib import redirect_stdout
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from . import bench_exam, bench_exam_explorer as audit


def bundle(files):
    stream = BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
    return stream.getvalue()


def workbook():
    rows = ["<row/>"]
    for index, task in enumerate(bench_exam.TASKS, 2):
        limit = 180 if task == "W03" else 150
        rows.append(
            f'<row><c r="A{index}"><v>{task}</v></c><c r="C{index}"><v>{limit}</v></c>'
            f'<c r="D{index}"><v>Trusted goal {task}</v></c></row>'
        )
    return bundle({
        "xl/sharedStrings.xml": "<sst/>",
        "xl/worksheets/sheet2.xml": f"<worksheet><sheetData>{''.join(rows)}</sheetData></worksheet>",
    })


class ExplorerExamTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root / "outputs" / "trusted"
        self.out = self.root / "output" / "desktop" / "exam"
        self.series = self.out / "series-synthetic"
        self.source.mkdir(parents=True)
        self.series.mkdir(parents=True)
        self.book = workbook()
        self.inputs = bundle({f"W04/Вход/{index}.txt": bytes([index]) * index for index in range(1, 7)})
        data = {"Tabrin-Benchmark.xlsx": self.book, "Tabrin-inputs.zip": self.inputs}
        hashes = {name: sha256(value).hexdigest() for name, value in data.items()}
        for name, body in data.items():
            (self.source / name).write_bytes(body)
        self.enterContext(patch.multiple(bench_exam, ROOT=self.root, OUT=self.out, SOURCE=hashes))
        for version in audit.VERSIONS:
            (self.series / version).mkdir()
            (self.series / version / "Tabrin-Benchmark.xlsx").write_bytes(self.book)
        self.manifest = dict(sources=hashes, attempts=[])
        for task, variant, order in (
            ("W03", "A", audit.VERSIONS), ("W03", "C", audit.VERSIONS), ("W04", "A", audit.VERSIONS[::-1]),
        ):
            for version in order:
                attempt = audit.Attempt(task, variant, version, **bench_exam.goals(self.book)[task])
                folder = self.series / attempt.relative_folder
                folder.mkdir(parents=True)
                for name, body in bench_exam.inputs(self.inputs, task, variant).items():
                    path = folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(body)
                self.manifest["attempts"].append(dict(
                    task=task, variant=variant, version=version, goal=attempt.goal,
                    limit_seconds=attempt.limit_seconds, folder=attempt.relative_folder.as_posix(), status="not_run",
                ))
        self.save_manifest()

    def save_manifest(self):
        (self.series / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def pair(self, task="W03", variant="A"):
        return audit.load_pair(self.source, self.series, task, variant)[1]

    def test_book_and_manifest_confirm_pairs_with_alternating_order(self):
        w03, w04 = self.pair(), self.pair("W04")
        self.assertEqual([attempt.version for attempt in w03], ["baseline", "current"])
        self.assertEqual([attempt.version for attempt in w04], ["current", "baseline"])
        self.assertEqual((w03[0].goal, w04[0].limit_seconds), ("Trusted goal W03", 150))
        for attempt in w03 + w04:
            self.assertEqual(audit.check_initial(self.series, attempt, self.inputs),
                             self.series / attempt.relative_folder)

    def test_goal_folder_and_order_cannot_be_substituted(self):
        original = self.manifest["attempts"][0].copy()
        for key, value in (("goal", "private instruction"), ("folder", "../outside"), ("limit_seconds", 1)):
            with self.subTest(key=key):
                self.manifest["attempts"][0] = dict(original, **{key: value})
                self.save_manifest()
                with self.assertRaisesRegex(audit.CheckDenied, "invalid_attempt_manifest"):
                    self.pair()
        self.manifest["attempts"][0] = original
        self.manifest["attempts"][:2] = self.manifest["attempts"][:2][::-1]
        self.save_manifest()
        with self.assertRaisesRegex(audit.CheckDenied, "invalid_pair_order"):
            self.pair()

    def test_workbook_copy_and_initial_files_must_match(self):
        attempt = self.pair("W03", "C")[0]
        folder = self.series / attempt.relative_folder
        control, = folder.glob("*/*/*.txt")
        control.write_bytes(b"edited")
        with self.assertRaisesRegex(audit.CheckDenied, "initial_fixture_mismatch"):
            audit.check_initial(self.series, attempt, self.inputs)
        (self.series / attempt.version / "Tabrin-Benchmark.xlsx").write_bytes(b"other version")
        with self.assertRaisesRegex(audit.CheckDenied, "workbook_copy_mismatch"):
            self.pair("W03", "C")

    def test_hardlinked_file_is_denied_before_its_contents_are_used(self):
        attempt = self.pair("W04")[0]
        folder = self.series / attempt.relative_folder
        original = folder / "Вход/1.txt"
        alternate = self.root / "alias.txt"
        os.link(original, alternate)
        with self.assertRaisesRegex(audit.CheckDenied, "untrusted_file"):
            audit.check_initial(self.series, attempt, self.inputs)
        with self.assertRaisesRegex(audit.CheckDenied, "untrusted_file"):
            audit.verify_artifacts(self.series, attempt, self.inputs)

    def test_pinned_window_and_folder_are_checked_before_and_after(self):
        folder = self.series / self.pair()[0].relative_folder
        pin = audit.Pin(100, 200)
        state = audit.WindowState(200, 100, True, False, False)
        identity = Mock(side_effect=[state, state])
        location = Mock(side_effect=[folder.as_uri(), folder.as_uri()])
        audit.check_window(pin, folder, identity=identity, location=location)
        self.assertEqual([call.args for call in identity.call_args_list], [(100,), (100,)])
        self.assertEqual([call.args for call in location.call_args_list], [(100,), (100,)])
        for changed in (
            audit.WindowState(201, 100, True, False, False),
            audit.WindowState(200, 101, True, False, False),
            audit.WindowState(200, 100, False, False, False),
            audit.WindowState(200, 100, True, True, False),
            audit.WindowState(200, 100, True, False, True),
        ):
            with self.subTest(changed=changed), self.assertRaises(audit.CheckDenied):
                audit.check_window(pin, folder, identity=Mock(side_effect=[state, changed]),
                                   location=Mock(return_value=folder.as_uri()))

    def test_denied_identity_does_not_read_shell_location(self):
        location = Mock()
        folder = self.series / self.pair()[0].relative_folder
        with self.assertRaisesRegex(audit.CheckDenied, "window_identity_changed"):
            audit.check_window(audit.Pin(100, 200), folder,
                               identity=lambda _: audit.WindowState(200, 999, True, False, False),
                               location=location)
        location.assert_not_called()

    def test_subfolder_is_only_allowed_for_a_follow_up_and_cannot_leave_fixture(self):
        folder = self.series / self.pair("W04")[0].relative_folder
        child = folder / "Вход"
        pin = audit.Pin(101, 201)
        def identity(_):
            return audit.WindowState(201, 101, True, False, False)
        audit.check_window(pin, folder, identity=identity, location=lambda _: child.as_uri(), allow_subfolders=True)
        for outside in (child.as_uri(), folder.parent.as_uri(), folder.as_uri() + "-other"):
            with self.subTest(outside=outside), self.assertRaisesRegex(audit.CheckDenied, "window_outside_fixture"):
                audit.check_window(pin, folder, identity=identity, location=lambda _: outside)
        with self.assertRaisesRegex(audit.CheckDenied, "window_location_changed"):
            audit.check_window(pin, folder, identity=identity, allow_subfolders=True,
                               location=Mock(side_effect=[folder.as_uri(), child.as_uri()]))
        with self.assertRaisesRegex(audit.CheckDenied, "window_outside_fixture"):
            audit.check_window(pin, folder, identity=identity, allow_subfolders=True,
                               location=lambda _: folder.parent.as_uri())

    def test_shell_location_rejects_nonlocal_and_alias_paths(self):
        for url in ("file://other/E:/fixture", "file:///C:/fixture", "shell:Downloads", "file:///E:/f/%2e%2e",
                    "file:///E:/f/a%5cb", "file:///E:/f/a:stream", "file:///E:/f./child",
                    "file:///E:/f?data=personal", "file:///E:/f%00", "file:///E:/f\n/child"):
            with self.subTest(url=url), self.assertRaises(audit.CheckDenied):
                audit.explorer_path(url)
        self.assertEqual(audit.explorer_path("file:///e:/fixture/%D0%92%D1%85%D0%BE%D0%B4/"),
                         audit.PureWindowsPath("E:/fixture/Вход"))

    def test_w03_requires_complete_tree_and_unchanged_control_file(self):
        attempt = self.pair("W03", "C")[0]
        folder = self.series / attempt.relative_folder
        self.assertFalse(audit.verify_artifacts(self.series, attempt, self.inputs)["artifact_ok"])
        for region in ("Север", "Юг", "Центр"):
            for name in ("Договоры", "Акты", "Счета", "Отчёты"):
                (folder / region / name).mkdir(parents=True, exist_ok=True)
        self.assertEqual(audit.verify_artifacts(self.series, attempt, self.inputs),
                         dict(stable=True, preserved=True, artifact_ok=True))
        (folder / "Север/Акты/Маяк.txt").write_bytes(b"changed")
        self.assertEqual(audit.verify_artifacts(self.series, attempt, self.inputs),
                         dict(stable=True, preserved=False, artifact_ok=False))

    def test_w04_requires_exact_copies_and_rejects_change_during_verification(self):
        attempt = self.pair("W04")[0]
        folder = self.series / attempt.relative_folder
        copies = folder / "Топ-5"
        copies.mkdir()
        for index in range(2, 7):
            (copies / f"{index}.txt").write_bytes(bytes([index]) * index)
        self.assertTrue(audit.verify_artifacts(self.series, attempt, self.inputs)["artifact_ok"])
        verifier = bench_exam.verify_files
        def changing(*args):
            result = verifier(*args)
            (copies / "2.txt").write_bytes(b"bad")
            return result
        with patch.object(bench_exam, "verify_files", side_effect=changing):
            self.assertEqual(audit.verify_artifacts(self.series, attempt, self.inputs),
                             dict(stable=False, preserved=True, artifact_ok=False))
        self.assertFalse(audit.verify_artifacts(self.series, attempt, self.inputs)["artifact_ok"])

    def test_scoring_is_independent_and_redacts_report_content(self):
        attempt = self.pair()[0]
        success = dict(artifact_ok=True, preserved=True, stable=True)
        failure = dict(artifact_ok=False, preserved=True, stable=True)
        reply = dict(ok=True, calls=[{"prompt": "private-data"}], tokens=0, label="private-data")
        result = audit.score_result(attempt, failure, reply, 10, interrupted=False)
        self.assertTrue(result["false_success"])
        self.assertFalse(result["passed"])
        self.assertEqual((result["tokens"], result["calls"]), (0, 1))
        self.assertNotIn("private-data", json.dumps(result))
        self.assertTrue(audit.score_result(attempt, success, reply, attempt.limit_seconds, interrupted=False)["passed"])
        self.assertTrue(audit.score_result(attempt, success, reply, 181, interrupted=False)["over_limit"])
        self.assertFalse(audit.score_result(attempt, success, reply, 181, interrupted=False)["passed"])
        self.assertFalse(audit.score_result(attempt, success, reply, 0, interrupted=True)["passed"])
        self.assertFalse(audit.score_result(attempt, success, dict(reply, error_code="stopped"), 0,
                                            interrupted=False)["passed"])
        self.assertFalse(audit.score_result(attempt, success, dict(reply, clarify=True), 0,
                                            interrupted=False)["passed"])
        self.assertFalse(audit.score_result(attempt, dict(failure, stable=False), reply, 0,
                                            interrupted=False)["false_success"])

    def test_non_success_reports_with_ok_true_do_not_claim_success(self):
        attempt = self.pair()[0]
        artifact = dict(stable=True, preserved=True, artifact_ok=False)
        cases = (
            ({"review": {"token": "confirmation"}}, False),
            ({"review": {}}, False),
            ({"clarify": True}, False),
            ({"reply_to": "continuation"}, False),
            ({"error_code": "stopped"}, False),
            ({"cancelled": True}, False),
            ({"error": "execution failed"}, False),
            ({"error_code": "execution_error"}, False),
            ({}, True),
        )
        for fields, interrupted in cases:
            with self.subTest(fields=fields, interrupted=interrupted):
                result = audit.score_result(attempt, artifact, dict(fields, ok=True), 10,
                                            interrupted=interrupted)
                self.assertIs(result["claimed"], False)
                self.assertIs(result["false_success"], False)

    def test_archive_is_exclusive_and_contains_only_offline_evidence(self):
        attempt = self.pair()[0]
        artifact = dict(stable=True, preserved=True, artifact_ok=False, title="Personal", goal="Untrusted")
        digest = audit.archive_audit(self.series, attempt, artifact)
        target = self.series / "proof/W03/A/baseline/explorer-audit.json"
        data = target.read_bytes()
        self.assertEqual(digest, sha256(data).hexdigest())
        self.assertEqual(json.loads(data)["kind"], "offline_artifact_audit")
        self.assertNotIn(b"Personal", data)
        self.assertNotIn(b"Untrusted", data)
        with self.assertRaises(FileExistsError):
            audit.archive_audit(self.series, attempt, dict(artifact, artifact_ok=True))
        self.assertEqual(target.read_bytes(), data)

    def test_proof_directory_marked_as_link_is_rejected(self):
        attempt = self.pair()[0]
        proof = self.series / "proof"
        proof.mkdir()
        original = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda path: path == proof or original(path)):
            with self.assertRaisesRegex(audit.CheckDenied, "reparse_point"):
                audit.archive_audit(self.series, attempt, dict(artifact_ok=True))
        self.assertEqual(list(proof.iterdir()), [])

    def test_cli_offline_archive_keeps_failed_artifact_without_claiming_execution(self):
        common = [str(self.source), str(self.series), "--task", "W03", "--variant", "A", "--version", "baseline"]
        with patch.object(audit, "native_identity") as identity, redirect_stdout(StringIO()) as out:
            self.assertEqual(audit.main(["verify", *common, "--archive"]), 1)
        identity.assert_not_called()
        result = json.loads(out.getvalue())
        proof = self.series / "proof/W03/A/baseline/explorer-audit.json"
        self.assertEqual(sha256(proof.read_bytes()).hexdigest(), result["audit_sha256"])
        self.assertFalse(result["artifact_ok"])
        self.assertEqual(result["kind"], "offline_artifact_audit")
        self.assertNotIn("passed", result)

    def test_cli_preflight_never_reads_windows_and_admission_never_launches(self):
        common = [str(self.source), str(self.series), "--task", "W03", "--variant", "A"]
        with patch.object(audit, "native_identity") as identity, patch.object(audit, "shell_location") as location:
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(audit.main(["preflight", *common]), 0)
            identity.assert_not_called()
            location.assert_not_called()
            self.assertFalse(json.loads(out.getvalue())["live_run_supported"])
            location.return_value = (self.series / self.pair()[0].relative_folder).as_uri()
            identity.return_value = audit.WindowState(200, 100, True, False, False)
            with redirect_stdout(StringIO()) as out:
                self.assertEqual(audit.main(["admit", *common, "--version", "baseline",
                                             "--hwnd", "0x64", "--pid", "200"]), 0)
            result = json.loads(out.getvalue())
            self.assertTrue(result["window_checked"])
            self.assertFalse(result["live_run_supported"])
            self.assertNotIn("Trusted goal", out.getvalue())


if __name__ == "__main__":
    unittest.main()
